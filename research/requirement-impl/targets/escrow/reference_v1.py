"""Reference implementation for the Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

TERMINAL_ESCROW = frozenset({"COMPLETED", "CANCELLED"})
TERMINAL_MS = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
OUTCOMES = frozenset({"release", "refund", "split"})


class EscrowError(Exception): """Base exception for all escrow engine errors."""
class ValidationError(EscrowError): """Invalid input type, value, amount, or invariant violation."""
class AuthorizationError(EscrowError): """Actor is not permitted to perform the requested operation."""
class NotFoundError(EscrowError): """Referenced escrow or milestone does not exist."""
class ConflictError(EscrowError): """Identifier collision or conflicting request state."""
class InvalidStateError(EscrowError): """Operation is not allowed in the current state."""


def _req_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string")
    return value


def _req_int(value: Any, name: str, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValidationError(f"{name} out of range")
    return value


def _opt_key(key: Any) -> str | None:
    return None if key is None else _req_str(key, "idempotency_key")


class EscrowEngine:
    """In-memory milestone escrow engine using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._escrows: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, dict[str, tuple[tuple[Any, ...], dict[str, Any]]]] = {}

    def _now(self) -> int:
        return _req_int(self._clock(), "clock()")

    def _escrow(self, escrow_id: str) -> dict[str, Any]:
        _req_str(escrow_id, "escrow_id")
        if (escrow := self._escrows.get(escrow_id)) is None:
            raise NotFoundError(f"escrow {escrow_id!r} not found")
        return escrow

    def _milestone(self, escrow: dict[str, Any], milestone_id: str) -> dict[str, Any]:
        _req_str(milestone_id, "milestone_id")
        for ms in escrow["milestones"]:
            if ms["milestone_id"] == milestone_id:
                return ms
        raise NotFoundError(f"milestone {milestone_id!r} not found")

    def _check_idem(self, escrow_id: str, key: str | None, fp: tuple[Any, ...]) -> dict[str, Any] | None:
        if key is None or (entry := self._idempotency.get(escrow_id, {}).get(key)) is None:
            return None
        if entry[0] != fp:
            raise ConflictError(f"idempotency_key {key!r} reused with different parameters")
        return copy.deepcopy(entry[1])

    def _commit(self, escrow: dict[str, Any], key: str | None, fp: tuple[Any, ...]) -> dict[str, Any]:
        snap = copy.deepcopy(escrow)
        if key is not None:
            self._idempotency.setdefault(escrow["escrow_id"], {})[key] = (fp, copy.deepcopy(snap))
        return snap

    def _ensure_open(self, escrow: dict[str, Any], required: str) -> None:
        if escrow["status"] in TERMINAL_ESCROW:
            raise InvalidStateError(f"escrow is terminal: {escrow['status']}")
        if escrow["status"] != required:
            raise InvalidStateError(f"expected escrow status {required}, got {escrow['status']}")

    def _maybe_complete(self, escrow: dict[str, Any], now: int) -> None:
        if all(ms["status"] in TERMINAL_MS for ms in escrow["milestones"]):
            escrow.update(status="COMPLETED", completed_at=now)

    def _release_ms(self, escrow: dict[str, Any], ms: dict[str, Any], now: int) -> int:
        amt = ms["amount"]
        ms.update(status="RELEASED", settled_at=now, released_amount=amt)
        escrow["released_total"] += amt
        escrow["held_balance"] -= amt
        return amt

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
        now = self._now()
        for val, label in ((escrow_id, "escrow_id"), (buyer, "buyer"), (seller, "seller"), (arbiter, "arbiter")):
            _req_str(val, label)
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")
        _req_int(review_window_seconds, "review_window_seconds", lo=1)
        key = _opt_key(idempotency_key)
        if not isinstance(milestones, list) or not milestones:
            raise ValidationError("milestones must be a non-empty list")

        seen: set[str] = set()
        norm: list[tuple[str, int]] = []
        items: list[dict[str, Any]] = []
        total = 0
        for raw in milestones:
            if not isinstance(raw, dict) or set(raw) != {"milestone_id", "amount"}:
                raise ValidationError("milestone must have exactly milestone_id and amount")
            mid, amt = _req_str(raw["milestone_id"], "milestone_id"), _req_int(raw["amount"], "amount", lo=1)
            if mid in seen:
                raise ConflictError(f"duplicate milestone_id {mid!r}")
            seen.add(mid)
            norm.append((mid, amt))
            total += amt
            items.append({
                "milestone_id": mid, "amount": amt, "status": "PENDING", "submitted_at": None,
                "review_deadline": None, "settled_at": None, "released_amount": 0, "refunded_amount": 0,
            })

        fp = ("create_escrow", buyer, seller, arbiter, tuple(norm), review_window_seconds)
        if escrow_id in self._escrows:
            if (replay := self._check_idem(escrow_id, key, fp)) is not None:
                return replay
            raise ConflictError(f"escrow {escrow_id!r} already exists")

        escrow: dict[str, Any] = {
            "escrow_id": escrow_id, "status": "CREATED", "buyer": buyer, "seller": seller, "arbiter": arbiter,
            "review_window_seconds": review_window_seconds, "total_amount": total, "funded_amount": 0,
            "released_total": 0, "refunded_total": 0, "held_balance": 0, "created_at": now,
            "funded_at": None, "completed_at": None, "cancelled_at": None, "milestones": items,
            "active_dispute": None, "dispute_history": [],
        }
        self._escrows[escrow_id] = escrow
        self._idempotency[escrow_id] = {}
        return self._commit(escrow, key, fp)

    def fund_escrow(
        self, escrow_id: str, actor: str, amount: int, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now, escrow = self._now(), self._escrow(escrow_id)
        _req_str(actor, "actor")
        _req_int(amount, "amount", lo=1)
        key, fp = _opt_key(idempotency_key), ("fund_escrow", actor, amount)
        if (replay := self._check_idem(escrow_id, key, fp)) is not None:
            return replay
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may fund escrow")
        self._ensure_open(escrow, "CREATED")
        if amount != escrow["total_amount"]:
            raise ValidationError("funding amount must equal total_amount")
        escrow.update(status="ACTIVE", funded_amount=amount, held_balance=amount, funded_at=now)
        return self._commit(escrow, key, fp)

    def submit_milestone(
        self, escrow_id: str, actor: str, milestone_id: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now, escrow = self._now(), self._escrow(escrow_id)
        _req_str(actor, "actor")
        _req_str(milestone_id, "milestone_id")
        key, fp = _opt_key(idempotency_key), ("submit_milestone", actor, milestone_id)
        if (replay := self._check_idem(escrow_id, key, fp)) is not None:
            return replay
        ms = self._milestone(escrow, milestone_id)
        if actor != escrow["seller"]:
            raise AuthorizationError("only seller may submit milestone")
        self._ensure_open(escrow, "ACTIVE")
        if ms["status"] != "PENDING":
            raise InvalidStateError(f"cannot submit milestone in status {ms['status']}")
        ms.update(status="SUBMITTED", submitted_at=now, review_deadline=now + escrow["review_window_seconds"])
        return self._commit(escrow, key, fp)

    def approve_milestone(
        self, escrow_id: str, actor: str, milestone_id: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now, escrow = self._now(), self._escrow(escrow_id)
        _req_str(actor, "actor")
        _req_str(milestone_id, "milestone_id")
        key, fp = _opt_key(idempotency_key), ("approve_milestone", actor, milestone_id)
        if (replay := self._check_idem(escrow_id, key, fp)) is not None:
            return replay
        ms = self._milestone(escrow, milestone_id)
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may approve milestone")
        self._ensure_open(escrow, "ACTIVE")
        if ms["status"] != "SUBMITTED":
            raise InvalidStateError(f"cannot approve milestone in status {ms['status']}")
        self._release_ms(escrow, ms, now)
        self._maybe_complete(escrow, now)
        return self._commit(escrow, key, fp)

    def raise_dispute(
        self, escrow_id: str, actor: str, milestone_id: str, reason: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        now, escrow = self._now(), self._escrow(escrow_id)
        _req_str(actor, "actor")
        _req_str(milestone_id, "milestone_id")
        _req_str(reason, "reason")
        key, fp = _opt_key(idempotency_key), ("raise_dispute", actor, milestone_id, reason)
        if (replay := self._check_idem(escrow_id, key, fp)) is not None:
            return replay
        ms = self._milestone(escrow, milestone_id)
        if actor not in (escrow["buyer"], escrow["seller"]):
            raise AuthorizationError("only buyer or seller may raise a dispute")
        self._ensure_open(escrow, "ACTIVE")
        if ms["status"] != "SUBMITTED":
            raise InvalidStateError(f"cannot dispute milestone in status {ms['status']}")
        if now >= ms["review_deadline"]:
            raise InvalidStateError("review window has expired for this milestone")
        escrow["status"] = "DISPUTED"
        escrow["active_dispute"] = {"milestone_id": milestone_id, "raised_by": actor, "reason": reason, "raised_at": now}
        return self._commit(escrow, key, fp)

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now, escrow = self._now(), self._escrow(escrow_id)
        _req_str(actor, "actor")
        if outcome not in OUTCOMES:
            raise ValidationError("outcome must be 'release', 'refund', or 'split'")
        if outcome == "split":
            _req_int(seller_share_bps, "seller_share_bps", lo=1, hi=9999)
        elif seller_share_bps is not None:
            raise ValidationError("seller_share_bps must be None unless outcome is 'split'")
        key, fp = _opt_key(idempotency_key), ("resolve_dispute", actor, outcome, seller_share_bps)
        if (replay := self._check_idem(escrow_id, key, fp)) is not None:
            return replay
        if actor != escrow["arbiter"]:
            raise AuthorizationError("only arbiter may resolve dispute")
        self._ensure_open(escrow, "DISPUTED")

        dispute = escrow["active_dispute"]
        ms = self._milestone(escrow, dispute["milestone_id"])
        amt = ms["amount"]
        if outcome == "release":
            rel, ref, status = amt, 0, "RELEASED"
        elif outcome == "refund":
            rel, ref, status = 0, amt, "REFUNDED"
        else:
            assert seller_share_bps is not None
            rel = (amt * seller_share_bps) // 10_000
            ref, status = amt - rel, "SPLIT"

        ms.update(status=status, settled_at=now, released_amount=rel, refunded_amount=ref)
        escrow["released_total"] += rel
        escrow["refunded_total"] += ref
        escrow["held_balance"] -= amt
        escrow["dispute_history"].append({
            **dispute, "resolved_at": now, "resolved_by": actor, "outcome": outcome,
            "seller_share_bps": seller_share_bps, "released_amount": rel, "refunded_amount": ref,
        })
        escrow["active_dispute"] = None
        if all(m["status"] in TERMINAL_MS for m in escrow["milestones"]):
            escrow.update(status="COMPLETED", completed_at=now)
        else:
            frozen = now - dispute["raised_at"]
            for other in escrow["milestones"]:
                if other["status"] == "SUBMITTED" and other["review_deadline"] > dispute["raised_at"]:
                    other["review_deadline"] += frozen
            escrow["status"] = "ACTIVE"
        return self._commit(escrow, key, fp)

    def cancel_escrow(self, escrow_id: str, actor: str, idempotency_key: str | None = None) -> dict[str, Any]:
        now, escrow = self._now(), self._escrow(escrow_id)
        _req_str(actor, "actor")
        key, fp = _opt_key(idempotency_key), ("cancel_escrow", actor)
        if (replay := self._check_idem(escrow_id, key, fp)) is not None:
            return replay
        if actor != escrow["buyer"]:
            raise AuthorizationError("only buyer may cancel escrow")
        if escrow["status"] not in ("CREATED", "ACTIVE"):
            raise InvalidStateError(f"cannot cancel escrow in status {escrow['status']}")
        if any(ms["status"] != "PENDING" for ms in escrow["milestones"]):
            raise InvalidStateError("cannot cancel escrow once any milestone is submitted or settled")
        was_funded = escrow["status"] == "ACTIVE"
        for ms in escrow["milestones"]:
            ms.update(status="CANCELLED", settled_at=now, refunded_amount=ms["amount"] if was_funded else 0)
        if was_funded:
            escrow["refunded_total"] += escrow["held_balance"]
            escrow["held_balance"] = 0
        escrow.update(status="CANCELLED", cancelled_at=now)
        return self._commit(escrow, key, fp)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        now = self._now()
        targets = [self._escrow(escrow_id)] if escrow_id is not None else list(self._escrows.values())
        released: list[dict[str, Any]] = []
        for escrow in targets:
            if escrow["status"] != "ACTIVE":
                continue
            for ms in escrow["milestones"]:
                if ms["status"] == "SUBMITTED" and now >= ms["review_deadline"]:
                    amt = self._release_ms(escrow, ms, now)
                    released.append({"escrow_id": escrow["escrow_id"], "milestone_id": ms["milestone_id"], "amount": amt})
            self._maybe_complete(escrow, now)
        return {"now": now, "released": released}

    def state(self, escrow_id: str) -> dict[str, Any]:
        return copy.deepcopy(self._escrow(escrow_id))
