"""Reference implementation for the Escrow & Milestone Settlement Engine (v2)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

TERMINAL_ESCROW_STATUSES = frozenset({"COMPLETED", "CANCELLED"})
TERMINAL_MILESTONE_STATUSES = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
VALID_OUTCOMES = frozenset({"release", "refund", "split"})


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


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string")
    return value


def _require_int(value: Any, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValidationError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValidationError(f"{name} must be <= {maximum}")
    return value


def _validate_idempotency_key(key: Any) -> str | None:
    if key is None:
        return None
    return _require_non_empty_str(key, "idempotency_key")


class EscrowEngine:
    """In-memory milestone escrow engine (v2) using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._escrows: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, dict[str, tuple[tuple[Any, ...], dict[str, Any]]]] = {}

    def _now(self) -> int:
        return _require_int(self._clock(), "clock()")

    def _get_escrow(self, escrow_id: str) -> dict[str, Any]:
        _require_non_empty_str(escrow_id, "escrow_id")
        escrow = self._escrows.get(escrow_id)
        if escrow is None:
            raise NotFoundError(f"escrow {escrow_id!r} not found")
        return escrow

    def _get_milestone(self, escrow: dict[str, Any], milestone_id: str) -> dict[str, Any]:
        _require_non_empty_str(milestone_id, "milestone_id")
        for ms in escrow["milestones"]:
            if ms["milestone_id"] == milestone_id:
                return ms
        raise NotFoundError(f"milestone {milestone_id!r} not found in escrow {escrow['escrow_id']!r}")

    def _check_idempotency(
        self, escrow_id: str, key: str | None, fingerprint: tuple[Any, ...]
    ) -> dict[str, Any] | None:
        if key is None:
            return None
        entry = self._idempotency.get(escrow_id, {}).get(key)
        if entry is None:
            return None
        saved_fp, saved_snapshot = entry
        if saved_fp != fingerprint:
            raise ConflictError(f"idempotency_key {key!r} reused with different request parameters")
        return copy.deepcopy(saved_snapshot)

    def _record_and_snapshot(
        self, escrow: dict[str, Any], key: str | None, fingerprint: tuple[Any, ...]
    ) -> dict[str, Any]:
        snapshot = copy.deepcopy(escrow)
        if key is not None:
            self._idempotency.setdefault(escrow["escrow_id"], {})[key] = (fingerprint, copy.deepcopy(snapshot))
        return snapshot

    def _require_not_terminal(self, escrow: dict[str, Any]) -> None:
        if escrow["status"] in TERMINAL_ESCROW_STATUSES:
            raise InvalidStateError(f"escrow is in terminal status {escrow['status']}")

    def _credit_seller_with_holdback(
        self, escrow: dict[str, Any], ms: dict[str, Any], gross_amount: int, now: int
    ) -> tuple[int, int]:
        retained = (gross_amount * escrow["holdback_bps"]) // 10_000
        net = gross_amount - retained
        ms["settled_at"] = now
        ms["released_amount"] = net
        ms["holdback_retained"] = retained
        escrow["released_total"] += net
        escrow["holdback_retained"] += retained
        escrow["holdback_balance"] += retained
        escrow["held_balance"] -= net
        return net, retained

    def _advance_post_milestone_state(self, escrow: dict[str, Any], now: int) -> None:
        if not all(ms["status"] in TERMINAL_MILESTONE_STATUSES for ms in escrow["milestones"]):
            return
        if escrow["holdback_balance"] > 0:
            escrow["status"] = "WARRANTY"
            escrow["warranty_ends_at"] = now + escrow["warranty_window_seconds"]
        elif all(ms["status"] == "CANCELLED" for ms in escrow["milestones"]) and escrow["released_total"] == 0:
            escrow["status"] = "CANCELLED"
            escrow["cancelled_at"] = now
        else:
            escrow["status"] = "COMPLETED"
            escrow["completed_at"] = now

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
        now = self._now()
        _require_non_empty_str(escrow_id, "escrow_id")
        _require_non_empty_str(buyer, "buyer")
        _require_non_empty_str(seller, "seller")
        _require_non_empty_str(arbiter, "arbiter")
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")
        _require_int(review_window_seconds, "review_window_seconds", minimum=1)
        _require_int(holdback_bps, "holdback_bps", minimum=0, maximum=5000)
        _require_int(warranty_window_seconds, "warranty_window_seconds", minimum=0)
        if holdback_bps > 0 and warranty_window_seconds == 0:
            raise ValidationError("warranty_window_seconds must be > 0 when holdback_bps > 0")
        if holdback_bps == 0 and warranty_window_seconds != 0:
            raise ValidationError("warranty_window_seconds must be 0 when holdback_bps == 0")
        _require_int(arbiter_cooling_off_seconds, "arbiter_cooling_off_seconds", minimum=1)
        key = _validate_idempotency_key(idempotency_key)
        if not isinstance(milestones, list) or not milestones:
            raise ValidationError("milestones must be a non-empty list")

        seen_ids: set[str] = set()
        normalized: list[tuple[str, int]] = []
        parsed_milestones: list[dict[str, Any]] = []
        total_amount = 0
        for item in milestones:
            if not isinstance(item, dict) or set(item.keys()) != {"milestone_id", "amount"}:
                raise ValidationError("each milestone must have exactly 'milestone_id' and 'amount'")
            mid = _require_non_empty_str(item["milestone_id"], "milestone_id")
            amt = _require_int(item["amount"], "amount", minimum=1)
            if mid in seen_ids:
                raise ConflictError(f"duplicate milestone_id {mid!r}")
            seen_ids.add(mid)
            normalized.append((mid, amt))
            total_amount += amt
            parsed_milestones.append(
                {
                    "milestone_id": mid,
                    "amount": amt,
                    "status": "PENDING",
                    "submitted_at": None,
                    "review_deadline": None,
                    "settled_at": None,
                    "released_amount": 0,
                    "refunded_amount": 0,
                    "holdback_retained": 0,
                }
            )

        fp = (
            "create_escrow",
            buyer,
            seller,
            arbiter,
            tuple(normalized),
            review_window_seconds,
            holdback_bps,
            warranty_window_seconds,
            arbiter_cooling_off_seconds,
        )
        if escrow_id in self._escrows:
            replay = self._check_idempotency(escrow_id, key, fp)
            if replay is not None:
                return replay
            raise ConflictError(f"escrow {escrow_id!r} already exists")

        escrow: dict[str, Any] = {
            "escrow_id": escrow_id,
            "status": "CREATED",
            "buyer": buyer,
            "seller": seller,
            "arbiter": arbiter,
            "review_window_seconds": review_window_seconds,
            "holdback_bps": holdback_bps,
            "warranty_window_seconds": warranty_window_seconds,
            "arbiter_cooling_off_seconds": arbiter_cooling_off_seconds,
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
            "milestones": parsed_milestones,
            "active_dispute": None,
            "dispute_history": [],
            "pending_arbiter_change": None,
            "arbiter_history": [],
        }
        self._escrows[escrow_id] = escrow
        self._idempotency[escrow_id] = {}
        return self._record_and_snapshot(escrow, key, fp)

    def fund_escrow(
        self, escrow_id: str, actor: str, amount: int, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_int(amount, "amount", minimum=1)
        key = _validate_idempotency_key(idempotency_key)
        fp = ("fund_escrow", actor, amount)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may fund escrow")
        self._require_not_terminal(escrow)
        if escrow["status"] != "CREATED":
            raise InvalidStateError(f"cannot fund escrow in status {escrow['status']}")
        if amount != escrow["total_amount"]:
            raise ValidationError("funding amount must equal total_amount")

        escrow["status"] = "ACTIVE"
        escrow["funded_amount"] = amount
        escrow["held_balance"] = amount
        escrow["funded_at"] = now
        return self._record_and_snapshot(escrow, key, fp)

    def submit_milestone(
        self, escrow_id: str, actor: str, milestone_id: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_non_empty_str(milestone_id, "milestone_id")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("submit_milestone", actor, milestone_id)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        ms = self._get_milestone(escrow, milestone_id)
        if actor != escrow["seller"]:
            raise AuthorizationError("only seller may submit milestone")
        self._require_not_terminal(escrow)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot submit milestone in escrow status {escrow['status']}")
        if ms["status"] != "PENDING":
            raise InvalidStateError(f"cannot submit milestone in status {ms['status']}")

        ms["status"] = "SUBMITTED"
        ms["submitted_at"] = now
        ms["review_deadline"] = now + escrow["review_window_seconds"]
        return self._record_and_snapshot(escrow, key, fp)

    def approve_milestone(
        self, escrow_id: str, actor: str, milestone_id: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_non_empty_str(milestone_id, "milestone_id")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("approve_milestone", actor, milestone_id)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        ms = self._get_milestone(escrow, milestone_id)
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may approve milestone")
        self._require_not_terminal(escrow)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot approve milestone in escrow status {escrow['status']}")
        if ms["status"] != "SUBMITTED":
            raise InvalidStateError(f"cannot approve milestone in status {ms['status']}")

        ms["status"] = "RELEASED"
        self._credit_seller_with_holdback(escrow, ms, ms["amount"], now)
        self._advance_post_milestone_state(escrow, now)
        return self._record_and_snapshot(escrow, key, fp)

    def raise_dispute(
        self, escrow_id: str, actor: str, milestone_id: str, reason: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_non_empty_str(milestone_id, "milestone_id")
        _require_non_empty_str(reason, "reason")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("raise_dispute", actor, milestone_id, reason)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        ms = self._get_milestone(escrow, milestone_id)
        if actor not in (escrow["buyer"], escrow["seller"]):
            raise AuthorizationError("only buyer or seller may raise a dispute")
        self._require_not_terminal(escrow)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot raise dispute in escrow status {escrow['status']}")
        if ms["status"] != "SUBMITTED":
            raise InvalidStateError(f"cannot raise dispute on milestone in status {ms['status']}")
        if now >= ms["review_deadline"]:
            raise InvalidStateError("review window has expired for this milestone")

        escrow["status"] = "DISPUTED"
        escrow["active_dispute"] = {
            "kind": "milestone",
            "milestone_id": milestone_id,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_and_snapshot(escrow, key, fp)

    def raise_holdback_dispute(
        self, escrow_id: str, actor: str, reason: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_non_empty_str(reason, "reason")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("raise_holdback_dispute", actor, reason)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor not in (escrow["buyer"], escrow["seller"]):
            raise AuthorizationError("only buyer or seller may raise a holdback dispute")
        self._require_not_terminal(escrow)
        if escrow["status"] != "WARRANTY":
            raise InvalidStateError(f"cannot raise holdback dispute in escrow status {escrow['status']}")
        if now >= escrow["warranty_ends_at"]:
            raise InvalidStateError("warranty window has expired")

        escrow["status"] = "DISPUTED"
        escrow["active_dispute"] = {
            "kind": "holdback",
            "milestone_id": None,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_and_snapshot(escrow, key, fp)

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        if outcome not in VALID_OUTCOMES:
            raise ValidationError("outcome must be 'release', 'refund', or 'split'")
        if outcome == "split":
            _require_int(seller_share_bps, "seller_share_bps", minimum=1, maximum=9999)
        elif seller_share_bps is not None:
            raise ValidationError("seller_share_bps must be None unless outcome is 'split'")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("resolve_dispute", actor, outcome, seller_share_bps)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor != escrow["arbiter"]:
            raise AuthorizationError("only arbiter may resolve dispute")
        self._require_not_terminal(escrow)
        if escrow["status"] != "DISPUTED" or escrow["active_dispute"] is None:
            raise InvalidStateError(f"cannot resolve dispute in escrow status {escrow['status']}")

        dispute = escrow["active_dispute"]
        if dispute["kind"] == "holdback":
            pool = escrow["holdback_balance"]
            if outcome == "release":
                released_amt, refunded_amt = pool, 0
            elif outcome == "refund":
                released_amt, refunded_amt = 0, pool
            else:
                assert seller_share_bps is not None
                released_amt = (pool * seller_share_bps) // 10_000
                refunded_amt = pool - released_amt
            escrow["holdback_released"] += released_amt
            escrow["holdback_refunded"] += refunded_amt
            escrow["holdback_balance"] = 0
            escrow["released_total"] += released_amt
            escrow["refunded_total"] += refunded_amt
            escrow["held_balance"] -= pool
            escrow["dispute_history"].append(
                {
                    **dispute,
                    "resolved_at": now,
                    "resolved_by": actor,
                    "outcome": outcome,
                    "seller_share_bps": seller_share_bps,
                    "released_amount": released_amt,
                    "refunded_amount": refunded_amt,
                    "holdback_retained": 0,
                }
            )
            escrow["active_dispute"] = None
            escrow["status"] = "COMPLETED"
            escrow["completed_at"] = now
            return self._record_and_snapshot(escrow, key, fp)

        ms = self._get_milestone(escrow, dispute["milestone_id"])
        amt = ms["amount"]
        if outcome == "release":
            seller_gross, refunded_amt, ms_status = amt, 0, "RELEASED"
        elif outcome == "refund":
            seller_gross, refunded_amt, ms_status = 0, amt, "REFUNDED"
        else:
            assert seller_share_bps is not None
            seller_gross = (amt * seller_share_bps) // 10_000
            refunded_amt = amt - seller_gross
            ms_status = "SPLIT"

        ms["status"] = ms_status
        ms["settled_at"] = now
        if seller_gross > 0:
            released_amt, retained = self._credit_seller_with_holdback(escrow, ms, seller_gross, now)
        else:
            released_amt, retained = 0, 0
            ms["released_amount"] = 0
            ms["holdback_retained"] = 0
        ms["refunded_amount"] = refunded_amt
        escrow["refunded_total"] += refunded_amt
        escrow["held_balance"] -= refunded_amt

        escrow["dispute_history"].append(
            {
                **dispute,
                "resolved_at": now,
                "resolved_by": actor,
                "outcome": outcome,
                "seller_share_bps": seller_share_bps,
                "released_amount": released_amt,
                "refunded_amount": refunded_amt,
                "holdback_retained": retained,
            }
        )
        escrow["active_dispute"] = None

        if all(m["status"] in TERMINAL_MILESTONE_STATUSES for m in escrow["milestones"]):
            self._advance_post_milestone_state(escrow, now)
        else:
            frozen_duration = now - dispute["raised_at"]
            for other in escrow["milestones"]:
                if other["status"] == "SUBMITTED" and other["review_deadline"] > dispute["raised_at"]:
                    other["review_deadline"] += frozen_duration
            escrow["status"] = "ACTIVE"
        return self._record_and_snapshot(escrow, key, fp)

    def release_holdback(
        self, escrow_id: str, actor: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("release_holdback", actor)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may release holdback")
        self._require_not_terminal(escrow)
        if escrow["status"] != "WARRANTY":
            raise InvalidStateError(f"cannot release holdback in escrow status {escrow['status']}")

        amt = escrow["holdback_balance"]
        escrow["holdback_released"] += amt
        escrow["holdback_balance"] = 0
        escrow["released_total"] += amt
        escrow["held_balance"] -= amt
        escrow["status"] = "COMPLETED"
        escrow["completed_at"] = now
        return self._record_and_snapshot(escrow, key, fp)

    def cancel_milestone(
        self, escrow_id: str, actor: str, milestone_id: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_non_empty_str(milestone_id, "milestone_id")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("cancel_milestone", actor, milestone_id)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        ms = self._get_milestone(escrow, milestone_id)
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may cancel milestone")
        self._require_not_terminal(escrow)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot cancel milestone in escrow status {escrow['status']}")
        if ms["status"] != "PENDING":
            raise InvalidStateError(f"cannot cancel milestone in status {ms['status']}")

        amt = ms["amount"]
        ms["status"] = "CANCELLED"
        ms["settled_at"] = now
        ms["refunded_amount"] = amt
        escrow["refunded_total"] += amt
        escrow["held_balance"] -= amt
        self._advance_post_milestone_state(escrow, now)
        return self._record_and_snapshot(escrow, key, fp)

    def cancel_escrow(
        self, escrow_id: str, actor: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("cancel_escrow", actor)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may cancel escrow")
        self._require_not_terminal(escrow)
        if escrow["status"] not in ("CREATED", "ACTIVE"):
            raise InvalidStateError(f"cannot cancel escrow in status {escrow['status']}")
        if any(ms["status"] not in ("PENDING", "CANCELLED") for ms in escrow["milestones"]):
            raise InvalidStateError("cannot cancel escrow once any milestone is submitted or settled")

        was_funded = escrow["status"] == "ACTIVE"
        for ms in escrow["milestones"]:
            if ms["status"] == "PENDING":
                ms["status"] = "CANCELLED"
                ms["settled_at"] = now
                if was_funded:
                    ms["refunded_amount"] = ms["amount"]
        if was_funded:
            escrow["refunded_total"] += escrow["held_balance"]
            escrow["held_balance"] = 0
        escrow["status"] = "CANCELLED"
        escrow["cancelled_at"] = now
        return self._record_and_snapshot(escrow, key, fp)

    def propose_arbiter(
        self, escrow_id: str, actor: str, new_arbiter: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        _require_non_empty_str(new_arbiter, "new_arbiter")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("propose_arbiter", actor, new_arbiter)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor not in (escrow["buyer"], escrow["seller"]):
            raise AuthorizationError("only buyer or seller may propose an arbiter")
        if new_arbiter in (escrow["buyer"], escrow["seller"], escrow["arbiter"]):
            raise ValidationError("new_arbiter must differ from buyer, seller, and current arbiter")
        self._require_not_terminal(escrow)
        if escrow["status"] == "DISPUTED":
            raise InvalidStateError("cannot propose arbiter while escrow is DISPUTED")
        if escrow["pending_arbiter_change"] is not None:
            raise ConflictError("an arbiter replacement proposal is already pending")

        escrow["pending_arbiter_change"] = {
            "new_arbiter": new_arbiter,
            "proposed_by": actor,
            "proposed_at": now,
            "effective_at": now + escrow["arbiter_cooling_off_seconds"],
        }
        return self._record_and_snapshot(escrow, key, fp)

    def cancel_arbiter_change(
        self, escrow_id: str, actor: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("cancel_arbiter_change", actor)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor not in (escrow["buyer"], escrow["seller"]):
            raise AuthorizationError("only buyer or seller may cancel an arbiter change")
        self._require_not_terminal(escrow)
        if escrow["status"] == "DISPUTED":
            raise InvalidStateError("cannot cancel arbiter change while escrow is DISPUTED")
        if escrow["pending_arbiter_change"] is None:
            raise InvalidStateError("no arbiter change proposal is pending")

        escrow["pending_arbiter_change"] = None
        return self._record_and_snapshot(escrow, key, fp)

    def finalize_arbiter_change(
        self, escrow_id: str, actor: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now = self._now()
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(actor, "actor")
        key = _validate_idempotency_key(idempotency_key)
        fp = ("finalize_arbiter_change", actor)
        replay = self._check_idempotency(escrow_id, key, fp)
        if replay is not None:
            return replay
        if actor not in (escrow["buyer"], escrow["seller"]):
            raise AuthorizationError("only buyer or seller may finalize an arbiter change")
        self._require_not_terminal(escrow)
        if escrow["status"] == "DISPUTED":
            raise InvalidStateError("cannot finalize arbiter change while escrow is DISPUTED")
        pending = escrow["pending_arbiter_change"]
        if pending is None:
            raise InvalidStateError("no arbiter change proposal is pending")
        if actor == pending["proposed_by"]:
            raise AuthorizationError("counterparty must finalize arbiter change")
        if now < pending["effective_at"]:
            raise InvalidStateError("arbiter cooling-off period has not elapsed")

        previous = escrow["arbiter"]
        escrow["arbiter"] = pending["new_arbiter"]
        escrow["arbiter_history"].append(
            {
                "previous_arbiter": previous,
                "new_arbiter": pending["new_arbiter"],
                "proposed_by": pending["proposed_by"],
                "finalized_by": actor,
                "proposed_at": pending["proposed_at"],
                "finalized_at": now,
            }
        )
        escrow["pending_arbiter_change"] = None
        return self._record_and_snapshot(escrow, key, fp)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        now = self._now()
        targets = [self._get_escrow(escrow_id)] if escrow_id is not None else list(self._escrows.values())
        released: list[dict[str, Any]] = []
        holdback_releases: list[dict[str, Any]] = []
        for escrow in targets:
            if escrow["status"] == "ACTIVE":
                for ms in escrow["milestones"]:
                    if ms["status"] == "SUBMITTED" and now >= ms["review_deadline"]:
                        ms["status"] = "RELEASED"
                        net, retained = self._credit_seller_with_holdback(escrow, ms, ms["amount"], now)
                        released.append(
                            {
                                "escrow_id": escrow["escrow_id"],
                                "milestone_id": ms["milestone_id"],
                                "amount": net,
                                "holdback_retained": retained,
                            }
                        )
                self._advance_post_milestone_state(escrow, now)
            elif escrow["status"] == "WARRANTY" and now >= escrow["warranty_ends_at"]:
                amt = escrow["holdback_balance"]
                escrow["holdback_released"] += amt
                escrow["holdback_balance"] = 0
                escrow["released_total"] += amt
                escrow["held_balance"] -= amt
                escrow["status"] = "COMPLETED"
                escrow["completed_at"] = now
                holdback_releases.append({"escrow_id": escrow["escrow_id"], "amount": amt})
        return {"now": now, "released": released, "holdback_releases": holdback_releases}

    def state(self, escrow_id: str) -> dict[str, Any]:
        return copy.deepcopy(self._get_escrow(escrow_id))
