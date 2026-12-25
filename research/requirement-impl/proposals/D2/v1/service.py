"""In-memory Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

_TERMINAL_MILESTONE_STATUSES = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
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
    """In-memory milestone escrow engine using integer cents and an injected clock."""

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

    def create_escrow(
        self,
        escrow_id: str,
        buyer: str,
        seller: str,
        arbiter: str,
        milestones: list[dict[str, Any]],
        review_window_seconds: int,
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
            "total_amount": total_amount,
            "funded_amount": 0,
            "released_total": 0,
            "refunded_total": 0,
            "held_balance": 0,
            "created_at": now,
            "funded_at": None,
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
                }
                for ms_id, amt in parsed_milestones
            ],
            "active_dispute": None,
            "dispute_history": [],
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
        """Approve a SUBMITTED milestone as buyer, releasing its funds; return snapshot dict."""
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

        amt = ms["amount"]
        ms["status"] = "RELEASED"
        ms["settled_at"] = now
        ms["released_amount"] = amt
        state["released_total"] += amt
        state["held_balance"] -= amt
        if self._all_milestones_terminal(state):
            state["status"] = "COMPLETED"
            state["completed_at"] = now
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
            "milestone_id": ms_id,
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
        """Resolve the active dispute as arbiter and return snapshot dict."""
        now = self._read_clock()
        key = _validate_idempotency_key(idempotency_key)
        record = self._get_escrow(escrow_id)
        actor_id = _require_str(actor, "actor")
        if not isinstance(outcome, str) or outcome not in _VALID_OUTCOMES:
            raise ValidationError("outcome must be one of 'release', 'refund', or 'split'")

        bps: int | None
        if outcome == "split":
            bps = _require_int(seller_share_bps, "seller_share_bps")
            if not (1 <= bps <= 9999):
                raise ValidationError("seller_share_bps must be in 1..9999 inclusive for 'split'")
        else:
            if seller_share_bps is not None:
                raise ValidationError(f"seller_share_bps must be None for outcome '{outcome}'")
            bps = None

        fingerprint: tuple[Any, ...] = ("resolve_dispute", actor_id, outcome, bps)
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
        ms = self._get_milestone(state, dispute["milestone_id"])
        amt = ms["amount"]

        if outcome == "release":
            ms_status = "RELEASED"
            released_amt = amt
            refunded_amt = 0
        elif outcome == "refund":
            ms_status = "REFUNDED"
            released_amt = 0
            refunded_amt = amt
        else:
            assert bps is not None
            ms_status = "SPLIT"
            released_amt = (amt * bps) // 10000
            refunded_amt = amt - released_amt

        ms["status"] = ms_status
        ms["settled_at"] = now
        ms["released_amount"] = released_amt
        ms["refunded_amount"] = refunded_amt
        state["released_total"] += released_amt
        state["refunded_total"] += refunded_amt
        state["held_balance"] -= amt
        state["active_dispute"] = None
        state["dispute_history"].append(
            {
                "milestone_id": dispute["milestone_id"],
                "raised_by": dispute["raised_by"],
                "reason": dispute["reason"],
                "raised_at": raised_at,
                "resolved_at": now,
                "resolved_by": actor_id,
                "outcome": outcome,
                "seller_share_bps": bps,
                "released_amount": released_amt,
                "refunded_amount": refunded_amt,
            }
        )

        if self._all_milestones_terminal(state):
            state["status"] = "COMPLETED"
            state["completed_at"] = now
        else:
            state["status"] = "ACTIVE"
            freeze_duration = now - raised_at
            for other in state["milestones"]:
                if other["status"] == "SUBMITTED" and other["review_deadline"] > raised_at:
                    other["review_deadline"] += freeze_duration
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

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due review-window auto-releases for one or all escrows."""
        now = self._read_clock()
        if escrow_id is not None:
            targets = [self._get_escrow(escrow_id)]
        else:
            targets = list(self._escrows.values())

        released: list[dict[str, Any]] = []
        for record in targets:
            state = record.state
            if state["status"] != "ACTIVE":
                continue
            for ms in state["milestones"]:
                if ms["status"] == "SUBMITTED" and now >= ms["review_deadline"]:
                    amt = ms["amount"]
                    ms["status"] = "RELEASED"
                    ms["settled_at"] = now
                    ms["released_amount"] = amt
                    state["released_total"] += amt
                    state["held_balance"] -= amt
                    released.append(
                        {
                            "escrow_id": state["escrow_id"],
                            "milestone_id": ms["milestone_id"],
                            "amount": amt,
                        }
                    )
            if self._all_milestones_terminal(state):
                state["status"] = "COMPLETED"
                state["completed_at"] = now

        return {"now": now, "released": released}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for escrow_id."""
        return copy.deepcopy(self._get_escrow(escrow_id).state)
