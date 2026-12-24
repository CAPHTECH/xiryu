"""In-memory Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

_TERMINAL_MILESTONE_STATUSES = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
_ARBITER_CHANGE_ALLOWED_STATUSES = frozenset({"CREATED", "ACTIVE", "WARRANTY"})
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


class _EscrowRecord:
    __slots__ = ("data", "milestones_by_id", "idempotency_cache")

    def __init__(
        self,
        data: dict[str, Any],
        milestones_by_id: dict[str, dict[str, Any]],
    ) -> None:
        self.data = data
        self.milestones_by_id = milestones_by_id
        self.idempotency_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}


def _require_int(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError(f"{field} must be an integer")
    return value


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string")
    return value


def _require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} must be a non-empty string")
    return value


def _validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    return _require_non_empty_str(key, "idempotency_key")


def _all_milestones_terminal(escrow: _EscrowRecord) -> bool:
    return all(
        m["status"] in _TERMINAL_MILESTONE_STATUSES
        for m in escrow.data["milestones"]
    )


def _split_holdback(gross_amount: int, holdback_bps: int) -> tuple[int, int]:
    retained = (gross_amount * holdback_bps) // 10_000
    return gross_amount - retained, retained


def _update_holdback_balance(data: dict[str, Any]) -> None:
    data["holdback_balance"] = (
        data["holdback_retained"]
        - data["holdback_released"]
        - data["holdback_refunded"]
    )


def _apply_milestone_payout(
    escrow: _EscrowRecord,
    milestone: dict[str, Any],
    released_amt: int,
    refunded_amt: int,
    retained: int,
    now: int,
) -> None:
    milestone["released_amount"] = released_amt
    milestone["refunded_amount"] = refunded_amt
    milestone["holdback_retained"] = retained
    milestone["settled_at"] = now
    data = escrow.data
    data["released_total"] += released_amt
    data["refunded_total"] += refunded_amt
    data["holdback_retained"] += retained
    _update_holdback_balance(data)
    data["held_balance"] -= released_amt + refunded_amt


def _settle_after_milestones(escrow: _EscrowRecord, now: int) -> None:
    data = escrow.data
    if data["holdback_balance"] > 0:
        data["status"] = "WARRANTY"
        data["warranty_ends_at"] = now + data["warranty_window_seconds"]
    else:
        data["status"] = "COMPLETED"
        data["completed_at"] = now


def _release_all_holdback(escrow: _EscrowRecord, now: int) -> int:
    data = escrow.data
    hb = data["holdback_balance"]
    data["holdback_released"] += hb
    _update_holdback_balance(data)
    data["released_total"] += hb
    data["held_balance"] -= hb
    data["status"] = "COMPLETED"
    data["completed_at"] = now
    return hb


class EscrowEngine:
    """In-memory milestone escrow engine (v2) using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        self._clock = clock
        self._escrows: dict[str, _EscrowRecord] = {}

    def _get_escrow(self, escrow_id: str) -> _EscrowRecord:
        _require_non_empty_str(escrow_id, "escrow_id")
        escrow = self._escrows.get(escrow_id)
        if escrow is None:
            raise NotFoundError(f"escrow '{escrow_id}' not found")
        return escrow

    def _check_idempotency(
        self,
        escrow: _EscrowRecord,
        key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        if key is None:
            return None
        cached = escrow.idempotency_cache.get(key)
        if cached is None:
            return None
        stored_fp, stored_snapshot = cached
        if stored_fp != fingerprint:
            raise ConflictError(
                f"idempotency_key '{key}' was already used with different request parameters"
            )
        return copy.deepcopy(stored_snapshot)

    def _record_and_return(
        self,
        escrow: _EscrowRecord,
        key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any]:
        snapshot = copy.deepcopy(escrow.data)
        if key is not None:
            escrow.idempotency_cache[key] = (fingerprint, copy.deepcopy(snapshot))
        return snapshot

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
        now = self._clock()
        _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        _require_non_empty_str(buyer, "buyer")
        _require_non_empty_str(seller, "seller")
        _require_non_empty_str(arbiter, "arbiter")
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")

        window = _require_int(review_window_seconds, "review_window_seconds")
        if window <= 0:
            raise ValidationError("review_window_seconds must be strictly positive")

        hb_bps = _require_int(holdback_bps, "holdback_bps")
        if hb_bps < 0 or hb_bps > 5000:
            raise ValidationError("holdback_bps must be an integer in 0..5000")

        warranty_win = _require_int(warranty_window_seconds, "warranty_window_seconds")
        if hb_bps > 0 and warranty_win <= 0:
            raise ValidationError("warranty_window_seconds must be > 0 when holdback_bps > 0")
        if hb_bps == 0 and warranty_win != 0:
            raise ValidationError("warranty_window_seconds must be 0 when holdback_bps == 0")

        cooling_off = _require_int(arbiter_cooling_off_seconds, "arbiter_cooling_off_seconds")
        if cooling_off <= 0:
            raise ValidationError("arbiter_cooling_off_seconds must be strictly positive")

        if not isinstance(milestones, list) or len(milestones) == 0:
            raise ValidationError("milestones must be a non-empty list")

        parsed_milestones: list[tuple[str, int]] = []
        for idx, item in enumerate(milestones):
            if not isinstance(item, dict):
                raise ValidationError(f"milestones[{idx}] must be a dict")
            if set(item.keys()) != _MILESTONE_KEYS:
                raise ValidationError(
                    f"milestones[{idx}] must contain exactly 'milestone_id' and 'amount'"
                )
            m_id = _require_non_empty_str(item["milestone_id"], f"milestones[{idx}].milestone_id")
            amt = _require_int(item["amount"], f"milestones[{idx}].amount")
            if amt <= 0:
                raise ValidationError(f"milestones[{idx}].amount must be strictly positive")
            parsed_milestones.append((m_id, amt))

        seen_ids: set[str] = set()
        for m_id, _ in parsed_milestones:
            if m_id in seen_ids:
                raise ConflictError(f"duplicate milestone_id '{m_id}'")
            seen_ids.add(m_id)

        fingerprint = (
            "create_escrow",
            None,
            (
                escrow_id,
                buyer,
                seller,
                arbiter,
                tuple(parsed_milestones),
                window,
                hb_bps,
                warranty_win,
                cooling_off,
            ),
        )

        existing = self._escrows.get(escrow_id)
        if existing is not None:
            replay = self._check_idempotency(existing, key, fingerprint)
            if replay is not None:
                return replay
            raise ConflictError(f"escrow '{escrow_id}' already exists")

        milestone_records: list[dict[str, Any]] = []
        milestones_by_id: dict[str, dict[str, Any]] = {}
        total_amount = 0
        for m_id, amt in parsed_milestones:
            rec = {
                "milestone_id": m_id,
                "amount": amt,
                "status": "PENDING",
                "submitted_at": None,
                "review_deadline": None,
                "settled_at": None,
                "released_amount": 0,
                "refunded_amount": 0,
                "holdback_retained": 0,
            }
            milestone_records.append(rec)
            milestones_by_id[m_id] = rec
            total_amount += amt

        data: dict[str, Any] = {
            "escrow_id": escrow_id,
            "status": "CREATED",
            "buyer": buyer,
            "seller": seller,
            "arbiter": arbiter,
            "review_window_seconds": window,
            "holdback_bps": hb_bps,
            "warranty_window_seconds": warranty_win,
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
            "milestones": milestone_records,
            "active_dispute": None,
            "dispute_history": [],
            "pending_arbiter_change": None,
            "arbiter_history": [],
        }
        escrow = _EscrowRecord(data, milestones_by_id)
        self._escrows[escrow_id] = escrow
        return self._record_and_return(escrow, key, fingerprint)

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        amt = _require_int(amount, "amount")

        fingerprint = ("fund_escrow", actor, (amt,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["buyer"]:
            raise AuthorizationError("only buyer may fund escrow")
        if amt != escrow.data["total_amount"]:
            raise ValidationError("amount must equal total_amount")
        if escrow.data["status"] != "CREATED":
            raise InvalidStateError(f"cannot fund escrow in status '{escrow.data['status']}'")

        total = escrow.data["total_amount"]
        escrow.data["funded_amount"] = total
        escrow.data["held_balance"] = total
        escrow.data["funded_at"] = now
        escrow.data["status"] = "ACTIVE"
        return self._record_and_return(escrow, key, fingerprint)

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(milestone_id, "milestone_id")

        fingerprint = ("submit_milestone", actor, (milestone_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["seller"]:
            raise AuthorizationError("only seller may submit a milestone")
        _require_non_empty_str(milestone_id, "milestone_id")
        milestone = escrow.milestones_by_id.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"milestone '{milestone_id}' not found")
        if escrow.data["status"] != "ACTIVE":
            raise InvalidStateError(
                f"cannot submit milestone when escrow status is '{escrow.data['status']}'"
            )
        if milestone["status"] != "PENDING":
            raise InvalidStateError(
                f"cannot submit milestone in status '{milestone['status']}'"
            )

        milestone["status"] = "SUBMITTED"
        milestone["submitted_at"] = now
        milestone["review_deadline"] = now + escrow.data["review_window_seconds"]
        return self._record_and_return(escrow, key, fingerprint)

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(milestone_id, "milestone_id")

        fingerprint = ("approve_milestone", actor, (milestone_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["buyer"]:
            raise AuthorizationError("only buyer may approve a milestone")
        _require_non_empty_str(milestone_id, "milestone_id")
        milestone = escrow.milestones_by_id.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"milestone '{milestone_id}' not found")
        if escrow.data["status"] != "ACTIVE":
            raise InvalidStateError(
                f"cannot approve milestone when escrow status is '{escrow.data['status']}'"
            )
        if milestone["status"] != "SUBMITTED":
            raise InvalidStateError(
                f"cannot approve milestone in status '{milestone['status']}'"
            )

        net_amt, retained = _split_holdback(milestone["amount"], escrow.data["holdback_bps"])
        milestone["status"] = "RELEASED"
        _apply_milestone_payout(escrow, milestone, net_amt, 0, retained, now)
        if _all_milestones_terminal(escrow):
            _settle_after_milestones(escrow, now)
        return self._record_and_return(escrow, key, fingerprint)

    def raise_dispute(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(milestone_id, "milestone_id")
        _require_str(reason, "reason")

        fingerprint = ("raise_dispute", actor, (milestone_id, reason))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor not in (escrow.data["buyer"], escrow.data["seller"]):
            raise AuthorizationError("only buyer or seller may raise a dispute")
        _require_non_empty_str(milestone_id, "milestone_id")
        milestone = escrow.milestones_by_id.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"milestone '{milestone_id}' not found")
        _require_non_empty_str(reason, "reason")
        if escrow.data["status"] != "ACTIVE":
            raise InvalidStateError(
                f"cannot raise dispute when escrow status is '{escrow.data['status']}'"
            )
        if milestone["status"] != "SUBMITTED":
            raise InvalidStateError(
                f"cannot raise dispute on milestone in status '{milestone['status']}'"
            )
        if now >= milestone["review_deadline"]:
            raise InvalidStateError(
                f"review window has expired for milestone '{milestone_id}'"
            )

        escrow.data["status"] = "DISPUTED"
        escrow.data["active_dispute"] = {
            "kind": "milestone",
            "milestone_id": milestone_id,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_and_return(escrow, key, fingerprint)

    def raise_holdback_dispute(
        self,
        escrow_id: str,
        actor: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(reason, "reason")

        fingerprint = ("raise_holdback_dispute", actor, (reason,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor not in (escrow.data["buyer"], escrow.data["seller"]):
            raise AuthorizationError("only buyer or seller may raise a holdback dispute")
        _require_non_empty_str(reason, "reason")
        if escrow.data["status"] != "WARRANTY":
            raise InvalidStateError(
                f"cannot raise holdback dispute in status '{escrow.data['status']}'"
            )
        if now >= escrow.data["warranty_ends_at"]:
            raise InvalidStateError("warranty window has expired")

        escrow.data["status"] = "DISPUTED"
        escrow.data["active_dispute"] = {
            "kind": "holdback",
            "milestone_id": None,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_and_return(escrow, key, fingerprint)

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(outcome, "outcome")
        bps: int | None = None
        if seller_share_bps is not None:
            bps = _require_int(seller_share_bps, "seller_share_bps")

        fingerprint = ("resolve_dispute", actor, (outcome, bps))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["arbiter"]:
            raise AuthorizationError("only arbiter may resolve a dispute")
        if outcome not in _VALID_OUTCOMES:
            raise ValidationError("outcome must be 'release', 'refund', or 'split'")
        if outcome == "split":
            if bps is None or bps < 1 or bps > 9999:
                raise ValidationError("seller_share_bps must be an integer in 1..9999 for split")
        elif bps is not None:
            raise ValidationError(f"seller_share_bps must be None for outcome '{outcome}'")
        if escrow.data["status"] != "DISPUTED":
            raise InvalidStateError(
                f"cannot resolve dispute when escrow status is '{escrow.data['status']}'"
            )

        data = escrow.data
        active = data["active_dispute"]
        assert active is not None
        raised_at = active["raised_at"]
        kind = active["kind"]

        if kind == "holdback":
            hb = data["holdback_balance"]
            if outcome == "release":
                released_amt = hb
                refunded_amt = 0
            elif outcome == "refund":
                released_amt = 0
                refunded_amt = hb
            else:
                assert bps is not None
                released_amt = (hb * bps) // 10_000
                refunded_amt = hb - released_amt
            retained = 0
            data["holdback_released"] += released_amt
            data["holdback_refunded"] += refunded_amt
            _update_holdback_balance(data)
            data["released_total"] += released_amt
            data["refunded_total"] += refunded_amt
            data["held_balance"] -= hb
            data["active_dispute"] = None
            data["dispute_history"].append(
                {
                    "kind": "holdback",
                    "milestone_id": None,
                    "raised_by": active["raised_by"],
                    "reason": active["reason"],
                    "raised_at": raised_at,
                    "resolved_at": now,
                    "resolved_by": actor,
                    "outcome": outcome,
                    "seller_share_bps": bps,
                    "released_amount": released_amt,
                    "refunded_amount": refunded_amt,
                    "holdback_retained": retained,
                }
            )
            data["status"] = "COMPLETED"
            data["completed_at"] = now
            return self._record_and_return(escrow, key, fingerprint)

        disputed_id = active["milestone_id"]
        assert disputed_id is not None
        milestone = escrow.milestones_by_id[disputed_id]
        amt = milestone["amount"]

        if outcome == "release":
            seller_gross = amt
            buyer_refund = 0
            milestone["status"] = "RELEASED"
        elif outcome == "refund":
            seller_gross = 0
            buyer_refund = amt
            milestone["status"] = "REFUNDED"
        else:
            assert bps is not None
            seller_gross = (amt * bps) // 10_000
            buyer_refund = amt - seller_gross
            milestone["status"] = "SPLIT"

        released_amt, retained = _split_holdback(seller_gross, data["holdback_bps"])
        refunded_amt = buyer_refund
        _apply_milestone_payout(escrow, milestone, released_amt, refunded_amt, retained, now)
        data["active_dispute"] = None
        data["dispute_history"].append(
            {
                "kind": "milestone",
                "milestone_id": disputed_id,
                "raised_by": active["raised_by"],
                "reason": active["reason"],
                "raised_at": raised_at,
                "resolved_at": now,
                "resolved_by": actor,
                "outcome": outcome,
                "seller_share_bps": bps,
                "released_amount": released_amt,
                "refunded_amount": refunded_amt,
                "holdback_retained": retained,
            }
        )

        if _all_milestones_terminal(escrow):
            _settle_after_milestones(escrow, now)
        else:
            data["status"] = "ACTIVE"
            freeze_duration = now - raised_at
            for other in data["milestones"]:
                if (
                    other["milestone_id"] != disputed_id
                    and other["status"] == "SUBMITTED"
                    and other["review_deadline"] is not None
                    and other["review_deadline"] > raised_at
                ):
                    other["review_deadline"] += freeze_duration

        return self._record_and_return(escrow, key, fingerprint)

    def release_holdback(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")

        fingerprint = ("release_holdback", actor, ())
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["buyer"]:
            raise AuthorizationError("only buyer may release holdback")
        if escrow.data["status"] != "WARRANTY":
            raise InvalidStateError(
                f"cannot release holdback in status '{escrow.data['status']}'"
            )

        _release_all_holdback(escrow, now)
        return self._record_and_return(escrow, key, fingerprint)

    def cancel_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(milestone_id, "milestone_id")

        fingerprint = ("cancel_milestone", actor, (milestone_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["buyer"]:
            raise AuthorizationError("only buyer may cancel a milestone")
        _require_non_empty_str(milestone_id, "milestone_id")
        milestone = escrow.milestones_by_id.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"milestone '{milestone_id}' not found")
        if escrow.data["status"] != "ACTIVE":
            raise InvalidStateError(
                f"cannot cancel milestone when escrow status is '{escrow.data['status']}'"
            )
        if milestone["status"] != "PENDING":
            raise InvalidStateError(
                f"cannot cancel milestone in status '{milestone['status']}'"
            )

        amt = milestone["amount"]
        milestone["status"] = "CANCELLED"
        milestone["settled_at"] = now
        milestone["refunded_amount"] = amt
        escrow.data["refunded_total"] += amt
        escrow.data["held_balance"] -= amt

        if (
            all(m["status"] == "CANCELLED" for m in escrow.data["milestones"])
            and escrow.data["released_total"] == 0
            and escrow.data["holdback_balance"] == 0
        ):
            escrow.data["status"] = "CANCELLED"
            escrow.data["cancelled_at"] = now
        elif _all_milestones_terminal(escrow):
            _settle_after_milestones(escrow, now)

        return self._record_and_return(escrow, key, fingerprint)

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")

        fingerprint = ("cancel_escrow", actor, ())
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.data["buyer"]:
            raise AuthorizationError("only buyer may cancel escrow")

        status = escrow.data["status"]
        if status == "CREATED":
            for milestone in escrow.data["milestones"]:
                milestone["status"] = "CANCELLED"
            escrow.data["status"] = "CANCELLED"
            escrow.data["cancelled_at"] = now
            return self._record_and_return(escrow, key, fingerprint)

        if status == "ACTIVE":
            if any(m["status"] != "PENDING" for m in escrow.data["milestones"]):
                raise InvalidStateError(
                    "cannot cancel escrow once any milestone is submitted or settled"
                )
            held = escrow.data["held_balance"]
            for milestone in escrow.data["milestones"]:
                milestone["status"] = "CANCELLED"
                milestone["refunded_amount"] = milestone["amount"]
                milestone["settled_at"] = now
            escrow.data["refunded_total"] += held
            escrow.data["held_balance"] = 0
            escrow.data["status"] = "CANCELLED"
            escrow.data["cancelled_at"] = now
            return self._record_and_return(escrow, key, fingerprint)

        raise InvalidStateError(f"cannot cancel escrow in status '{status}'")

    def propose_arbiter(
        self,
        escrow_id: str,
        actor: str,
        new_arbiter: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")
        _require_str(new_arbiter, "new_arbiter")

        fingerprint = ("propose_arbiter", actor, (new_arbiter,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        data = escrow.data
        if actor not in (data["buyer"], data["seller"]):
            raise AuthorizationError("only buyer or seller may propose an arbiter")
        _require_non_empty_str(new_arbiter, "new_arbiter")
        if new_arbiter in (data["buyer"], data["seller"], data["arbiter"]):
            raise ValidationError(
                "new_arbiter must be distinct from buyer, seller, and current arbiter"
            )
        if data["status"] not in _ARBITER_CHANGE_ALLOWED_STATUSES:
            raise InvalidStateError(
                f"cannot propose arbiter in status '{data['status']}'"
            )
        if data["pending_arbiter_change"] is not None:
            raise ConflictError("an arbiter replacement proposal is already pending")

        data["pending_arbiter_change"] = {
            "new_arbiter": new_arbiter,
            "proposed_by": actor,
            "proposed_at": now,
            "effective_at": now + data["arbiter_cooling_off_seconds"],
        }
        return self._record_and_return(escrow, key, fingerprint)

    def cancel_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")

        fingerprint = ("cancel_arbiter_change", actor, ())
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        data = escrow.data
        if actor not in (data["buyer"], data["seller"]):
            raise AuthorizationError("only buyer or seller may cancel an arbiter change")
        if data["status"] not in _ARBITER_CHANGE_ALLOWED_STATUSES:
            raise InvalidStateError(
                f"cannot cancel arbiter change in status '{data['status']}'"
            )
        if data["pending_arbiter_change"] is None:
            raise InvalidStateError("no pending arbiter change proposal")

        data["pending_arbiter_change"] = None
        return self._record_and_return(escrow, key, fingerprint)

    def finalize_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _validate_idempotency_key(idempotency_key)
        _require_str(actor, "actor")

        fingerprint = ("finalize_arbiter_change", actor, ())
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        data = escrow.data
        if actor not in (data["buyer"], data["seller"]):
            raise AuthorizationError("only the counterparty buyer or seller may finalize")
        if data["status"] not in _ARBITER_CHANGE_ALLOWED_STATUSES:
            raise InvalidStateError(
                f"cannot finalize arbiter change in status '{data['status']}'"
            )
        pending = data["pending_arbiter_change"]
        if pending is None:
            raise InvalidStateError("no pending arbiter change proposal")
        if actor == pending["proposed_by"]:
            raise AuthorizationError("proposer may not finalize their own arbiter change")
        if now < pending["effective_at"]:
            raise InvalidStateError("arbiter cooling-off period has not elapsed")

        previous_arbiter = data["arbiter"]
        new_arbiter = pending["new_arbiter"]
        data["arbiter"] = new_arbiter
        data["pending_arbiter_change"] = None
        data["arbiter_history"].append(
            {
                "previous_arbiter": previous_arbiter,
                "new_arbiter": new_arbiter,
                "proposed_by": pending["proposed_by"],
                "finalized_by": actor,
                "proposed_at": pending["proposed_at"],
                "finalized_at": now,
            }
        )
        return self._record_and_return(escrow, key, fingerprint)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        now = self._clock()
        if escrow_id is not None:
            targets = [self._get_escrow(escrow_id)]
        else:
            targets = list(self._escrows.values())

        released: list[dict[str, Any]] = []
        holdback_releases: list[dict[str, Any]] = []
        for escrow in targets:
            data = escrow.data
            eid = data["escrow_id"]
            if data["status"] == "ACTIVE":
                for milestone in data["milestones"]:
                    if (
                        milestone["status"] == "SUBMITTED"
                        and milestone["review_deadline"] is not None
                        and now >= milestone["review_deadline"]
                    ):
                        net_amt, retained = _split_holdback(
                            milestone["amount"], data["holdback_bps"]
                        )
                        milestone["status"] = "RELEASED"
                        _apply_milestone_payout(escrow, milestone, net_amt, 0, retained, now)
                        released.append(
                            {
                                "escrow_id": eid,
                                "milestone_id": milestone["milestone_id"],
                                "amount": net_amt,
                                "holdback_retained": retained,
                            }
                        )
                if _all_milestones_terminal(escrow):
                    _settle_after_milestones(escrow, now)
            elif (
                data["status"] == "WARRANTY"
                and data["warranty_ends_at"] is not None
                and now >= data["warranty_ends_at"]
            ):
                hb = _release_all_holdback(escrow, now)
                holdback_releases.append({"escrow_id": eid, "amount": hb})

        return {
            "now": now,
            "released": released,
            "holdback_releases": holdback_releases,
        }

    def state(self, escrow_id: str) -> dict[str, Any]:
        escrow = self._get_escrow(escrow_id)
        return copy.deepcopy(escrow.data)
