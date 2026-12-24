"""In-memory Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

_TERMINAL_MILESTONE_STATUSES = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
_ARBITER_CHANGE_STATUSES = frozenset({"CREATED", "ACTIVE", "WARRANTY"})
_VALID_OUTCOMES = frozenset({"release", "refund", "split"})
_MILESTONE_KEYS = frozenset({"milestone_id", "amount"})


class EscrowError(Exception):
    """Base exception for all escrow engine errors."""


class ValidationError(EscrowError):
    """Invalid input type, value, amount, or invariant violation."""


class AuthorizationError(EscrowError):
    """Actor is not permitted to perform the requested operation."""


class NotFoundError(EscrowError):
    """Referenced escrow or milestone does not exist."""


class ConflictError(EscrowError):
    """Identifier collision or conflicting request state."""


class InvalidStateError(EscrowError):
    """Operation is not allowed in the current escrow or milestone state."""


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer (bool and float are rejected)")
    return value


def _require_pos_int(value: Any, name: str) -> int:
    int_val = _require_int(value, name)
    if int_val <= 0:
        raise ValidationError(f"{name} must be strictly positive")
    return int_val


def _require_non_blank_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise ValidationError(f"{name} must be a non-empty, non-whitespace string")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    return value


def _validate_idempotency_key(key: Any) -> str | None:
    if key is None:
        return None
    return _require_non_blank_str(key, "idempotency_key")


class _EscrowRecord:
    __slots__ = ("state", "idem_cache")

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.idem_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}


class EscrowEngine:
    """In-memory milestone escrow engine (v2) using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._escrows: dict[str, _EscrowRecord] = {}

    def _read_clock(self) -> int:
        return _require_int(self._clock(), "clock()")

    def _get_escrow(self, escrow_id: Any) -> _EscrowRecord:
        eid = _require_non_blank_str(escrow_id, "escrow_id")
        record = self._escrows.get(eid)
        if record is None:
            raise NotFoundError(f"Escrow '{eid}' not found")
        return record

    def _get_milestone(self, state: dict[str, Any], milestone_id: str) -> dict[str, Any]:
        for ms in state["milestones"]:
            if ms["milestone_id"] == milestone_id:
                return ms
        raise NotFoundError(f"Milestone '{milestone_id}' not found in escrow '{state['escrow_id']}'")

    def _check_idem(
        self,
        record: _EscrowRecord,
        key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        if key is None or key not in record.idem_cache:
            return None
        cached_fp, cached_snapshot = record.idem_cache[key]
        if cached_fp != fingerprint:
            raise ConflictError(f"Idempotency key '{key}' reused with conflicting request parameters")
        return copy.deepcopy(cached_snapshot)

    def _finish_mutation(
        self,
        record: _EscrowRecord,
        key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any]:
        snapshot = copy.deepcopy(record.state)
        if key is not None:
            record.idem_cache[key] = (fingerprint, copy.deepcopy(snapshot))
        return snapshot

    @staticmethod
    def _all_milestones_terminal(state: dict[str, Any]) -> bool:
        return all(ms["status"] in _TERMINAL_MILESTONE_STATUSES for ms in state["milestones"])

    @staticmethod
    def _compute_holdback(seller_gross: int, holdback_bps: int) -> tuple[int, int]:
        retained = (seller_gross * holdback_bps) // 10000
        return seller_gross - retained, retained

    def _transition_after_settlement(self, state: dict[str, Any], now: int) -> None:
        if not self._all_milestones_terminal(state):
            return
        if state["holdback_balance"] > 0:
            state["status"] = "WARRANTY"
            state["warranty_ends_at"] = now + state["warranty_window_seconds"]
        else:
            state["status"] = "COMPLETED"
            state["completed_at"] = now

    @staticmethod
    def _validate_outcome_and_bps(outcome: Any, seller_share_bps: Any) -> tuple[str, int | None]:
        if not isinstance(outcome, str) or outcome not in _VALID_OUTCOMES:
            raise ValidationError("outcome must be one of 'release', 'refund', or 'split'")
        if outcome == "split":
            bps = _require_int(seller_share_bps, "seller_share_bps")
            if not (1 <= bps <= 9999):
                raise ValidationError("seller_share_bps must be in 1..9999 inclusive for 'split'")
            return outcome, bps
        if seller_share_bps is not None:
            raise ValidationError(f"seller_share_bps must be None for outcome '{outcome}'")
        return outcome, None

    def create_escrow(
        self,
        escrow_id: str,
        buyer: str,
        seller: str,
        arbiter: str,
        milestones: list[dict[str, Any]],
        review_window_seconds: int,
        holdback_bps: int = 0,
        warranty_window_seconds: int = 0,
        arbiter_cooling_off_seconds: int = 3600,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a new escrow in CREATED status and return its snapshot dict."""
        now = self._read_clock()
        eid = _require_non_blank_str(escrow_id, "escrow_id")
        buyer_id = _require_non_blank_str(buyer, "buyer")
        seller_id = _require_non_blank_str(seller, "seller")
        arbiter_id = _require_non_blank_str(arbiter, "arbiter")
        if len({buyer_id, seller_id, arbiter_id}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")
        window = _require_pos_int(review_window_seconds, "review_window_seconds")
        hb_bps = _require_int(holdback_bps, "holdback_bps")
        if not (0 <= hb_bps <= 5000):
            raise ValidationError("holdback_bps must be in 0..5000 inclusive")
        warranty_window = _require_int(warranty_window_seconds, "warranty_window_seconds")
        if hb_bps > 0 and warranty_window <= 0:
            raise ValidationError("warranty_window_seconds must be > 0 when holdback_bps > 0")
        if hb_bps == 0 and warranty_window != 0:
            raise ValidationError("warranty_window_seconds must be 0 when holdback_bps == 0")
        cooling_off = _require_pos_int(arbiter_cooling_off_seconds, "arbiter_cooling_off_seconds")
        key = _validate_idempotency_key(idempotency_key)

        if not isinstance(milestones, list) or len(milestones) == 0:
            raise ValidationError("milestones must be a non-empty list")

        parsed_milestones: list[tuple[str, int]] = []
        for idx, item in enumerate(milestones):
            if not isinstance(item, dict) or set(item.keys()) != _MILESTONE_KEYS:
                raise ValidationError(
                    f"milestones[{idx}] must be a dict with exact keys 'milestone_id' and 'amount'"
                )
            ms_id = _require_non_blank_str(item["milestone_id"], f"milestones[{idx}].milestone_id")
            amt = _require_pos_int(item["amount"], f"milestones[{idx}].amount")
            parsed_milestones.append((ms_id, amt))

        seen_ids: set[str] = set()
        for ms_id, _ in parsed_milestones:
            if ms_id in seen_ids:
                raise ConflictError(f"Duplicate milestone_id '{ms_id}'")
            seen_ids.add(ms_id)

        fingerprint: tuple[Any, ...] = (
            "create_escrow",
            eid,
            buyer_id,
            seller_id,
            arbiter_id,
            tuple(parsed_milestones),
            window,
            hb_bps,
            warranty_window,
            cooling_off,
        )

        existing = self._escrows.get(eid)
        if existing is not None:
            replayed = self._check_idem(existing, key, fingerprint)
            if replayed is not None:
                return replayed
            raise ConflictError(f"Escrow '{eid}' already exists")

        total_amount = sum(amt for _, amt in parsed_milestones)
        state: dict[str, Any] = {
            "escrow_id": eid,
            "status": "CREATED",
            "buyer": buyer_id,
            "seller": seller_id,
            "arbiter": arbiter_id,
            "review_window_seconds": window,
            "holdback_bps": hb_bps,
            "warranty_window_seconds": warranty_window,
            "arbiter_cooling_off_seconds": cooling_off,
            "total_amount": total_amount,
            "funded_amount": 0,
            "released_total": 0,
            "refunded_total": 0,
            "held_balance": 0,
            "holdback_retained": 0,
            "holdback_released": 0,
            "holdback_refunded": 0,
            "holdback_balance": 0,
            "created_at": now,
            "funded_at": None,
            "warranty_ends_at": None,
            "completed_at": None,
            "cancelled_at": None,
            "milestones": [
                {
                    "milestone_id": ms_id,
                    "amount": amt,
                    "status": "PENDING",
                    "submitted_at": None,
                    "review_deadline": None,
                    "settled_at": None,
                    "released_amount": 0,
                    "refunded_amount": 0,
                    "holdback_retained": 0,
                }
                for ms_id, amt in parsed_milestones
            ],
            "active_dispute": None,
            "dispute_history": [],
            "pending_arbiter_change": None,
            "arbiter_history": [],
        }
        record = _EscrowRecord(state=state)
        self._escrows[eid] = record
        return self._finish_mutation(record, key, fingerprint)

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Fund a CREATED escrow as buyer with exact total_amount; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        amt = _require_pos_int(amount, "amount")

        fingerprint: tuple[Any, ...] = ("fund_escrow", actor_id, amt)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["buyer"]:
            raise AuthorizationError("Only buyer may fund the escrow")
        if state["status"] != "CREATED":
            raise InvalidStateError(f"Cannot fund escrow in status '{state['status']}'")
        if amt != state["total_amount"]:
            raise ValidationError(
                f"Funding amount {amt} must equal escrow total_amount {state['total_amount']}"
            )

        state["funded_amount"] = amt
        state["held_balance"] = amt
        state["funded_at"] = now
        state["status"] = "ACTIVE"
        return self._finish_mutation(record, key, fingerprint)

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PENDING milestone as seller on an ACTIVE escrow; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        ms_id = _require_non_blank_str(milestone_id, "milestone_id")

        fingerprint: tuple[Any, ...] = ("submit_milestone", actor_id, ms_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["seller"]:
            raise AuthorizationError("Only seller may submit milestones")
        ms = self._get_milestone(state, ms_id)
        if state["status"] != "ACTIVE":
            raise InvalidStateError(f"Cannot submit milestone when escrow is '{state['status']}'")
        if ms["status"] != "PENDING":
            raise InvalidStateError(f"Cannot submit milestone in status '{ms['status']}'")

        ms["status"] = "SUBMITTED"
        ms["submitted_at"] = now
        ms["review_deadline"] = now + state["review_window_seconds"]
        return self._finish_mutation(record, key, fingerprint)

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Approve a SUBMITTED milestone as buyer, applying holdback retention; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        ms_id = _require_non_blank_str(milestone_id, "milestone_id")

        fingerprint: tuple[Any, ...] = ("approve_milestone", actor_id, ms_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["buyer"]:
            raise AuthorizationError("Only buyer may approve milestones")
        ms = self._get_milestone(state, ms_id)
        if state["status"] != "ACTIVE":
            raise InvalidStateError(f"Cannot approve milestone when escrow is '{state['status']}'")
        if ms["status"] != "SUBMITTED":
            raise InvalidStateError(f"Cannot approve milestone in status '{ms['status']}'")

        net_release, retained = self._compute_holdback(ms["amount"], state["holdback_bps"])
        ms["status"] = "RELEASED"
        ms["settled_at"] = now
        ms["released_amount"] = net_release
        ms["holdback_retained"] = retained
        state["released_total"] += net_release
        state["holdback_retained"] += retained
        state["holdback_balance"] += retained
        state["held_balance"] -= net_release
        self._transition_after_settlement(state, now)
        return self._finish_mutation(record, key, fingerprint)

    def raise_dispute(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute on a SUBMITTED milestone as buyer or seller; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        ms_id = _require_non_blank_str(milestone_id, "milestone_id")
        reason_str = _require_non_blank_str(reason, "reason")

        fingerprint: tuple[Any, ...] = ("raise_dispute", actor_id, ms_id, reason_str)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id not in (state["buyer"], state["seller"]):
            raise AuthorizationError("Only buyer or seller may raise a dispute")
        ms = self._get_milestone(state, ms_id)
        if state["status"] != "ACTIVE":
            raise InvalidStateError(f"Cannot raise dispute when escrow is '{state['status']}'")
        if ms["status"] != "SUBMITTED":
            raise InvalidStateError(f"Cannot raise dispute on milestone in status '{ms['status']}'")
        if now >= ms["review_deadline"]:
            raise InvalidStateError(
                f"Cannot raise dispute on milestone '{ms_id}' after review_deadline {ms['review_deadline']}"
            )

        state["status"] = "DISPUTED"
        state["active_dispute"] = {
            "kind": "milestone",
            "milestone_id": ms_id,
            "raised_by": actor_id,
            "reason": reason_str,
            "raised_at": now,
        }
        return self._finish_mutation(record, key, fingerprint)

    def raise_holdback_dispute(
        self,
        escrow_id: str,
        actor: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute against retained holdback during WARRANTY; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        reason_str = _require_non_blank_str(reason, "reason")

        fingerprint: tuple[Any, ...] = ("raise_holdback_dispute", actor_id, reason_str)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id not in (state["buyer"], state["seller"]):
            raise AuthorizationError("Only buyer or seller may raise a holdback dispute")
        if state["status"] != "WARRANTY":
            raise InvalidStateError(f"Cannot raise holdback dispute when escrow is '{state['status']}'")
        if now >= state["warranty_ends_at"]:
            raise InvalidStateError(
                f"Cannot raise holdback dispute at or after warranty_ends_at {state['warranty_ends_at']}"
            )

        state["status"] = "DISPUTED"
        state["active_dispute"] = {
            "kind": "holdback",
            "milestone_id": None,
            "raised_by": actor_id,
            "reason": reason_str,
            "raised_at": now,
        }
        return self._finish_mutation(record, key, fingerprint)

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the active milestone or holdback dispute as arbiter; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        outcome_val, bps = self._validate_outcome_and_bps(outcome, seller_share_bps)

        fingerprint: tuple[Any, ...] = ("resolve_dispute", actor_id, outcome_val, bps)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["arbiter"]:
            raise AuthorizationError("Only arbiter may resolve disputes")
        if state["status"] != "DISPUTED" or state["active_dispute"] is None:
            raise InvalidStateError(f"Cannot resolve dispute when escrow is '{state['status']}'")

        dispute = state["active_dispute"]
        raised_at = dispute["raised_at"]
        kind = dispute["kind"]

        if kind == "holdback":
            hb = state["holdback_balance"]
            if outcome_val == "release":
                released_amt, refunded_amt = hb, 0
            elif outcome_val == "refund":
                released_amt, refunded_amt = 0, hb
            else:
                assert bps is not None
                released_amt = (hb * bps) // 10000
                refunded_amt = hb - released_amt
            retained = 0
            state["holdback_released"] += released_amt
            state["holdback_refunded"] += refunded_amt
            state["holdback_balance"] -= hb
            state["released_total"] += released_amt
            state["refunded_total"] += refunded_amt
            state["held_balance"] -= hb
            state["active_dispute"] = None
            state["dispute_history"].append(
                {
                    "kind": "holdback",
                    "milestone_id": None,
                    "raised_by": dispute["raised_by"],
                    "reason": dispute["reason"],
                    "raised_at": raised_at,
                    "resolved_at": now,
                    "resolved_by": actor_id,
                    "outcome": outcome_val,
                    "seller_share_bps": bps,
                    "released_amount": released_amt,
                    "refunded_amount": refunded_amt,
                    "holdback_retained": retained,
                }
            )
            state["status"] = "COMPLETED"
            state["completed_at"] = now
            return self._finish_mutation(record, key, fingerprint)

        ms = self._get_milestone(state, dispute["milestone_id"])
        amt = ms["amount"]
        if outcome_val == "release":
            ms_status = "RELEASED"
            seller_gross, refunded_amt = amt, 0
        elif outcome_val == "refund":
            ms_status = "REFUNDED"
            seller_gross, refunded_amt = 0, amt
        else:
            assert bps is not None
            ms_status = "SPLIT"
            seller_gross = (amt * bps) // 10000
            refunded_amt = amt - seller_gross

        released_amt, retained = self._compute_holdback(seller_gross, state["holdback_bps"])
        ms["status"] = ms_status
        ms["settled_at"] = now
        ms["released_amount"] = released_amt
        ms["refunded_amount"] = refunded_amt
        ms["holdback_retained"] = retained
        state["released_total"] += released_amt
        state["refunded_total"] += refunded_amt
        state["holdback_retained"] += retained
        state["holdback_balance"] += retained
        state["held_balance"] -= released_amt + refunded_amt
        state["active_dispute"] = None
        state["dispute_history"].append(
            {
                "kind": "milestone",
                "milestone_id": dispute["milestone_id"],
                "raised_by": dispute["raised_by"],
                "reason": dispute["reason"],
                "raised_at": raised_at,
                "resolved_at": now,
                "resolved_by": actor_id,
                "outcome": outcome_val,
                "seller_share_bps": bps,
                "released_amount": released_amt,
                "refunded_amount": refunded_amt,
                "holdback_retained": retained,
            }
        )

        if self._all_milestones_terminal(state):
            self._transition_after_settlement(state, now)
        else:
            state["status"] = "ACTIVE"
            freeze_duration = now - raised_at
            for other in state["milestones"]:
                if other["status"] == "SUBMITTED" and other["review_deadline"] > raised_at:
                    other["review_deadline"] += freeze_duration
        return self._finish_mutation(record, key, fingerprint)

    def release_holdback(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Release all remaining retained holdback early as buyer during WARRANTY; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")

        fingerprint: tuple[Any, ...] = ("release_holdback", actor_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["buyer"]:
            raise AuthorizationError("Only buyer may release holdback")
        if state["status"] != "WARRANTY":
            raise InvalidStateError(f"Cannot release holdback when escrow is '{state['status']}'")

        hb = state["holdback_balance"]
        state["holdback_released"] += hb
        state["released_total"] += hb
        state["holdback_balance"] = 0
        state["held_balance"] -= hb
        state["completed_at"] = now
        state["status"] = "COMPLETED"
        return self._finish_mutation(record, key, fingerprint)

    def cancel_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a single PENDING milestone as buyer on an ACTIVE escrow; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        ms_id = _require_non_blank_str(milestone_id, "milestone_id")

        fingerprint: tuple[Any, ...] = ("cancel_milestone", actor_id, ms_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["buyer"]:
            raise AuthorizationError("Only buyer may cancel a milestone")
        ms = self._get_milestone(state, ms_id)
        if state["status"] != "ACTIVE":
            raise InvalidStateError(f"Cannot cancel milestone when escrow is '{state['status']}'")
        if ms["status"] != "PENDING":
            raise InvalidStateError(f"Cannot cancel milestone in status '{ms['status']}'")

        amt = ms["amount"]
        ms["status"] = "CANCELLED"
        ms["settled_at"] = now
        ms["refunded_amount"] = amt
        state["refunded_total"] += amt
        state["held_balance"] -= amt

        if (
            all(item["status"] == "CANCELLED" for item in state["milestones"])
            and state["released_total"] == 0
            and state["holdback_balance"] == 0
        ):
            state["status"] = "CANCELLED"
            state["cancelled_at"] = now
        else:
            self._transition_after_settlement(state, now)
        return self._finish_mutation(record, key, fingerprint)

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")

        fingerprint: tuple[Any, ...] = ("cancel_escrow", actor_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id != state["buyer"]:
            raise AuthorizationError("Only buyer may cancel the escrow")

        status = state["status"]
        if status == "CREATED":
            for ms in state["milestones"]:
                ms["status"] = "CANCELLED"
            state["status"] = "CANCELLED"
            state["cancelled_at"] = now
        elif status == "ACTIVE":
            if not all(ms["status"] == "PENDING" for ms in state["milestones"]):
                raise InvalidStateError(
                    "Cannot cancel ACTIVE escrow unless all milestones are PENDING"
                )
            for ms in state["milestones"]:
                ms["status"] = "CANCELLED"
                ms["refunded_amount"] = ms["amount"]
                ms["settled_at"] = now
            state["refunded_total"] += state["held_balance"]
            state["held_balance"] = 0
            state["status"] = "CANCELLED"
            state["cancelled_at"] = now
        else:
            raise InvalidStateError(f"Cannot cancel escrow in status '{status}'")

        return self._finish_mutation(record, key, fingerprint)

    def propose_arbiter(
        self,
        escrow_id: str,
        actor: str,
        new_arbiter: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Propose a replacement arbiter, starting the cooling-off period; return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        new_arb = _require_non_blank_str(new_arbiter, "new_arbiter")

        fingerprint: tuple[Any, ...] = ("propose_arbiter", actor_id, new_arb)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id not in (state["buyer"], state["seller"]):
            raise AuthorizationError("Only buyer or seller may propose an arbiter replacement")
        if new_arb in (state["buyer"], state["seller"], state["arbiter"]):
            raise ValidationError("new_arbiter must be distinct from buyer, seller, and current arbiter")
        if state["status"] not in _ARBITER_CHANGE_STATUSES:
            raise InvalidStateError(f"Cannot propose arbiter when escrow is '{state['status']}'")
        if state["pending_arbiter_change"] is not None:
            raise ConflictError("An arbiter replacement proposal is already pending")

        state["pending_arbiter_change"] = {
            "new_arbiter": new_arb,
            "proposed_by": actor_id,
            "proposed_at": now,
            "effective_at": now + state["arbiter_cooling_off_seconds"],
        }
        return self._finish_mutation(record, key, fingerprint)

    def cancel_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Withdraw or reject the pending arbiter replacement proposal; return snapshot dict."""
        self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")

        fingerprint: tuple[Any, ...] = ("cancel_arbiter_change", actor_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id not in (state["buyer"], state["seller"]):
            raise AuthorizationError("Only buyer or seller may cancel an arbiter replacement proposal")
        if state["status"] not in _ARBITER_CHANGE_STATUSES:
            raise InvalidStateError(
                f"Cannot cancel arbiter change when escrow is '{state['status']}'"
            )
        if state["pending_arbiter_change"] is None:
            raise InvalidStateError("No pending arbiter replacement proposal to cancel")

        state["pending_arbiter_change"] = None
        return self._finish_mutation(record, key, fingerprint)

    def finalize_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Apply the pending arbiter replacement once its cooling-off period has elapsed."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")

        fingerprint: tuple[Any, ...] = ("finalize_arbiter_change", actor_id)
        replayed = self._check_idem(record, key, fingerprint)
        if replayed is not None:
            return replayed

        state = record.state
        if actor_id not in (state["buyer"], state["seller"]):
            raise AuthorizationError("Only buyer or seller may finalize an arbiter replacement")
        if state["status"] not in _ARBITER_CHANGE_STATUSES:
            raise InvalidStateError(
                f"Cannot finalize arbiter change when escrow is '{state['status']}'"
            )
        pending = state["pending_arbiter_change"]
        if pending is None:
            raise InvalidStateError("No pending arbiter replacement proposal to finalize")

        expected_actor = state["seller"] if pending["proposed_by"] == state["buyer"] else state["buyer"]
        if actor_id != expected_actor:
            raise AuthorizationError(
                "Only the counterparty who did not propose the arbiter change may finalize it"
            )
        if now < pending["effective_at"]:
            raise InvalidStateError(
                f"Cannot finalize arbiter change before effective_at {pending['effective_at']}"
            )

        previous_arbiter = state["arbiter"]
        new_arbiter = pending["new_arbiter"]
        state["arbiter"] = new_arbiter
        state["pending_arbiter_change"] = None
        state["arbiter_history"].append(
            {
                "previous_arbiter": previous_arbiter,
                "new_arbiter": new_arbiter,
                "proposed_by": pending["proposed_by"],
                "finalized_by": actor_id,
                "proposed_at": pending["proposed_at"],
                "finalized_at": now,
            }
        )
        return self._finish_mutation(record, key, fingerprint)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due milestone review-window and warranty holdback auto-releases."""
        now = self._read_clock()
        if escrow_id is not None:
            targets = [self._get_escrow(escrow_id)]
        else:
            targets = list(self._escrows.values())

        released: list[dict[str, Any]] = []
        holdback_releases: list[dict[str, Any]] = []
        for record in targets:
            state = record.state
            status = state["status"]
            if status == "ACTIVE":
                for ms in state["milestones"]:
                    if ms["status"] == "SUBMITTED" and now >= ms["review_deadline"]:
                        net_release, retained = self._compute_holdback(
                            ms["amount"], state["holdback_bps"]
                        )
                        ms["status"] = "RELEASED"
                        ms["settled_at"] = now
                        ms["released_amount"] = net_release
                        ms["holdback_retained"] = retained
                        state["released_total"] += net_release
                        state["holdback_retained"] += retained
                        state["holdback_balance"] += retained
                        state["held_balance"] -= net_release
                        released.append(
                            {
                                "escrow_id": state["escrow_id"],
                                "milestone_id": ms["milestone_id"],
                                "amount": net_release,
                                "holdback_retained": retained,
                            }
                        )
                self._transition_after_settlement(state, now)
            elif status == "WARRANTY":
                if now >= state["warranty_ends_at"]:
                    hb = state["holdback_balance"]
                    state["holdback_released"] += hb
                    state["released_total"] += hb
                    state["holdback_balance"] = 0
                    state["held_balance"] -= hb
                    state["completed_at"] = now
                    state["status"] = "COMPLETED"
                    holdback_releases.append(
                        {"escrow_id": state["escrow_id"], "amount": hb}
                    )

        return {"now": now, "released": released, "holdback_releases": holdback_releases}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for escrow_id."""
        return copy.deepcopy(self._get_escrow(escrow_id).state)
