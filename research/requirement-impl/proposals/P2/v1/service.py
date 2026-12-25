"""In-memory Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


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


_TERMINAL_ESCROW_STATUSES = frozenset({"COMPLETED", "CANCELLED"})
_TERMINAL_MILESTONE_STATUSES = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
_VALID_OUTCOMES = frozenset({"release", "refund", "split"})
_MILESTONE_KEYS = frozenset({"milestone_id", "amount"})
_BPS_DENOMINATOR = 10000


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty, non-whitespace string")
    return value


def _require_optional_key(idempotency_key: str | None) -> str | None:
    if idempotency_key is None:
        return None
    return _require_non_empty_str(idempotency_key, "idempotency_key")


def _require_positive_int(value: Any, name: str) -> int:
    if not _is_strict_int(value) or value <= 0:
        raise ValidationError(f"{name} must be a strictly positive integer")
    return value


def _require_strict_int(value: Any, name: str) -> int:
    if not _is_strict_int(value):
        raise ValidationError(f"{name} must be an integer")
    return value


def _require_actor_str(actor: Any) -> str:
    if not isinstance(actor, str):
        raise ValidationError("actor must be a string")
    return actor


def _validate_outcome_and_bps(outcome: Any, seller_share_bps: Any) -> tuple[str, int | None]:
    if not isinstance(outcome, str) or outcome not in _VALID_OUTCOMES:
        raise ValidationError("outcome must be 'release', 'refund', or 'split'")
    if outcome == "split":
        if not _is_strict_int(seller_share_bps) or not (1 <= seller_share_bps <= 9999):
            raise ValidationError("seller_share_bps must be an integer in 1..9999 for split")
        return outcome, seller_share_bps
    if seller_share_bps is not None:
        raise ValidationError("seller_share_bps must be None unless outcome is 'split'")
    return outcome, None


def _validate_milestones(milestones: Any) -> list[tuple[str, int]]:
    if not isinstance(milestones, list) or not milestones:
        raise ValidationError("milestones must be a non-empty list")

    validated: list[tuple[str, int]] = []
    for item in milestones:
        if not isinstance(item, dict) or set(item.keys()) != _MILESTONE_KEYS:
            raise ValidationError("each milestone must be a dict with exact keys 'milestone_id' and 'amount'")
        milestone_id = _require_non_empty_str(item["milestone_id"], "milestone_id")
        amount = _require_positive_int(item["amount"], "amount")
        validated.append((milestone_id, amount))

    seen: set[str] = set()
    for milestone_id, _ in validated:
        if milestone_id in seen:
            raise ConflictError(f"duplicate milestone_id: {milestone_id!r}")
        seen.add(milestone_id)

    return validated


@dataclass
class _EscrowRecord:
    snapshot: dict[str, Any]
    milestone_index: dict[str, dict[str, Any]]
    idempotency_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = field(default_factory=dict)


class EscrowEngine:
    """In-memory milestone escrow engine using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        """Initialize the engine with a monotonic integer-second clock callable."""
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._last_now: int | None = None
        self._escrows: dict[str, _EscrowRecord] = {}

    def _read_clock(self) -> int:
        now = self._clock()
        if not _is_strict_int(now):
            raise ValidationError("clock must return an integer timestamp")
        if self._last_now is not None and now < self._last_now:
            raise ValidationError("clock must be monotonic (non-decreasing)")
        return now

    def _commit_clock(self, now: int) -> None:
        self._last_now = now

    def _get_record(self, escrow_id: Any) -> _EscrowRecord:
        _require_non_empty_str(escrow_id, "escrow_id")
        record = self._escrows.get(escrow_id)
        if record is None:
            raise NotFoundError(f"unknown escrow_id: {escrow_id!r}")
        return record

    def _check_idempotency(
        self,
        record: _EscrowRecord,
        idempotency_key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        if idempotency_key is None:
            return None
        cached = record.idempotency_cache.get(idempotency_key)
        if cached is None:
            return None
        cached_fp, cached_snapshot = cached
        if cached_fp != fingerprint:
            raise ConflictError(f"idempotency_key {idempotency_key!r} reused with conflicting request")
        return copy.deepcopy(cached_snapshot)

    def _record_result(
        self,
        record: _EscrowRecord,
        now: int,
        idempotency_key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any]:
        self._assert_invariants(record.snapshot)
        self._commit_clock(now)
        result = copy.deepcopy(record.snapshot)
        if idempotency_key is not None:
            record.idempotency_cache[idempotency_key] = (fingerprint, copy.deepcopy(result))
        return result

    @staticmethod
    def _assert_invariants(snapshot: dict[str, Any]) -> None:
        released = snapshot["released_total"]
        refunded = snapshot["refunded_total"]
        held = snapshot["held_balance"]
        funded = snapshot["funded_amount"]
        if released + refunded + held != funded:
            raise ValidationError("fund conservation invariant violated")
        if snapshot["status"] in _TERMINAL_ESCROW_STATUSES and held != 0:
            raise ValidationError("terminal escrow must have zero held_balance")

    @staticmethod
    def _maybe_complete(snapshot: dict[str, Any], now: int) -> None:
        if all(m["status"] in _TERMINAL_MILESTONE_STATUSES for m in snapshot["milestones"]):
            snapshot["status"] = "COMPLETED"
            snapshot["completed_at"] = now

    @staticmethod
    def _get_milestone(record: _EscrowRecord, milestone_id: str) -> dict[str, Any]:
        milestone = record.milestone_index.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"unknown milestone_id: {milestone_id!r}")
        return milestone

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
        _require_non_empty_str(escrow_id, "escrow_id")
        _require_non_empty_str(buyer, "buyer")
        _require_non_empty_str(seller, "seller")
        _require_non_empty_str(arbiter, "arbiter")
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")
        _require_positive_int(review_window_seconds, "review_window_seconds")
        validated_milestones = _validate_milestones(milestones)
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = (
            "create_escrow",
            buyer,
            seller,
            arbiter,
            tuple(validated_milestones),
            review_window_seconds,
        )

        existing = self._escrows.get(escrow_id)
        if existing is not None:
            replayed = self._check_idempotency(existing, key, fingerprint)
            if replayed is not None:
                return replayed
            raise ConflictError(f"escrow_id already exists: {escrow_id!r}")

        milestone_dicts: list[dict[str, Any]] = []
        milestone_index: dict[str, dict[str, Any]] = {}
        total_amount = 0
        for milestone_id, amount in validated_milestones:
            entry: dict[str, Any] = {
                "milestone_id": milestone_id,
                "amount": amount,
                "status": "PENDING",
                "submitted_at": None,
                "review_deadline": None,
                "settled_at": None,
                "released_amount": 0,
                "refunded_amount": 0,
            }
            milestone_dicts.append(entry)
            milestone_index[milestone_id] = entry
            total_amount += amount

        snapshot: dict[str, Any] = {
            "escrow_id": escrow_id,
            "status": "CREATED",
            "buyer": buyer,
            "seller": seller,
            "arbiter": arbiter,
            "review_window_seconds": review_window_seconds,
            "total_amount": total_amount,
            "funded_amount": 0,
            "released_total": 0,
            "refunded_total": 0,
            "held_balance": 0,
            "created_at": now,
            "funded_at": None,
            "completed_at": None,
            "cancelled_at": None,
            "milestones": milestone_dicts,
            "active_dispute": None,
            "dispute_history": [],
        }

        record = _EscrowRecord(snapshot=snapshot, milestone_index=milestone_index)
        result = self._record_result(record, now, key, fingerprint)
        self._escrows[escrow_id] = record
        return result

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Fund a CREATED escrow as buyer with exact total_amount; return snapshot dict."""
        now = self._read_clock()
        record = self._get_record(escrow_id)
        _require_actor_str(actor)
        _require_strict_int(amount, "amount")
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = ("fund_escrow", actor, amount)
        replayed = self._check_idempotency(record, key, fingerprint)
        if replayed is not None:
            return replayed

        snapshot = record.snapshot
        if actor != snapshot["buyer"]:
            raise AuthorizationError("only buyer may fund the escrow")
        if amount != snapshot["total_amount"]:
            raise ValidationError("funding amount must equal total_amount")
        if snapshot["status"] != "CREATED":
            raise InvalidStateError(f"cannot fund escrow in status {snapshot['status']!r}")

        snapshot["funded_amount"] = snapshot["total_amount"]
        snapshot["held_balance"] = snapshot["total_amount"]
        snapshot["funded_at"] = now
        snapshot["status"] = "ACTIVE"
        return self._record_result(record, now, key, fingerprint)

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PENDING milestone as seller on an ACTIVE escrow; return snapshot dict."""
        now = self._read_clock()
        record = self._get_record(escrow_id)
        _require_actor_str(actor)
        _require_non_empty_str(milestone_id, "milestone_id")
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = ("submit_milestone", actor, milestone_id)
        replayed = self._check_idempotency(record, key, fingerprint)
        if replayed is not None:
            return replayed

        snapshot = record.snapshot
        if actor != snapshot["seller"]:
            raise AuthorizationError("only seller may submit a milestone")
        milestone = self._get_milestone(record, milestone_id)
        if snapshot["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot submit milestone in escrow status {snapshot['status']!r}")
        if milestone["status"] != "PENDING":
            raise InvalidStateError(f"cannot submit milestone in status {milestone['status']!r}")

        milestone["status"] = "SUBMITTED"
        milestone["submitted_at"] = now
        milestone["review_deadline"] = now + snapshot["review_window_seconds"]
        return self._record_result(record, now, key, fingerprint)

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Approve a SUBMITTED milestone as buyer, releasing its funds; return snapshot dict."""
        now = self._read_clock()
        record = self._get_record(escrow_id)
        _require_actor_str(actor)
        _require_non_empty_str(milestone_id, "milestone_id")
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = ("approve_milestone", actor, milestone_id)
        replayed = self._check_idempotency(record, key, fingerprint)
        if replayed is not None:
            return replayed

        snapshot = record.snapshot
        if actor != snapshot["buyer"]:
            raise AuthorizationError("only buyer may approve a milestone")
        milestone = self._get_milestone(record, milestone_id)
        if snapshot["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot approve milestone in escrow status {snapshot['status']!r}")
        if milestone["status"] != "SUBMITTED":
            raise InvalidStateError(f"cannot approve milestone in status {milestone['status']!r}")

        amount = milestone["amount"]
        milestone["status"] = "RELEASED"
        milestone["released_amount"] = amount
        milestone["settled_at"] = now
        snapshot["released_total"] += amount
        snapshot["held_balance"] -= amount
        self._maybe_complete(snapshot, now)
        return self._record_result(record, now, key, fingerprint)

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
        record = self._get_record(escrow_id)
        _require_actor_str(actor)
        _require_non_empty_str(milestone_id, "milestone_id")
        _require_non_empty_str(reason, "reason")
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = ("raise_dispute", actor, milestone_id, reason)
        replayed = self._check_idempotency(record, key, fingerprint)
        if replayed is not None:
            return replayed

        snapshot = record.snapshot
        if actor not in (snapshot["buyer"], snapshot["seller"]):
            raise AuthorizationError("only buyer or seller may raise a dispute")
        milestone = self._get_milestone(record, milestone_id)
        if snapshot["status"] != "ACTIVE":
            raise InvalidStateError(f"cannot raise dispute in escrow status {snapshot['status']!r}")
        if milestone["status"] != "SUBMITTED":
            raise InvalidStateError(f"cannot raise dispute on milestone in status {milestone['status']!r}")
        if now >= milestone["review_deadline"]:
            raise InvalidStateError("cannot raise dispute once review_deadline has been reached")

        snapshot["status"] = "DISPUTED"
        snapshot["active_dispute"] = {
            "milestone_id": milestone_id,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_result(record, now, key, fingerprint)

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the active dispute as arbiter and return the updated snapshot dict."""
        now = self._read_clock()
        record = self._get_record(escrow_id)
        _require_actor_str(actor)
        outcome_val, bps_val = _validate_outcome_and_bps(outcome, seller_share_bps)
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = ("resolve_dispute", actor, outcome_val, bps_val)
        replayed = self._check_idempotency(record, key, fingerprint)
        if replayed is not None:
            return replayed

        snapshot = record.snapshot
        if actor != snapshot["arbiter"]:
            raise AuthorizationError("only arbiter may resolve a dispute")
        if snapshot["status"] != "DISPUTED" or snapshot["active_dispute"] is None:
            raise InvalidStateError(f"cannot resolve dispute in escrow status {snapshot['status']!r}")

        dispute = snapshot["active_dispute"]
        milestone = record.milestone_index[dispute["milestone_id"]]
        amount = milestone["amount"]

        if outcome_val == "release":
            milestone["status"] = "RELEASED"
            released_amount = amount
            refunded_amount = 0
        elif outcome_val == "refund":
            milestone["status"] = "REFUNDED"
            released_amount = 0
            refunded_amount = amount
        else:
            assert bps_val is not None
            milestone["status"] = "SPLIT"
            released_amount = (amount * bps_val) // _BPS_DENOMINATOR
            refunded_amount = amount - released_amount

        milestone["settled_at"] = now
        milestone["released_amount"] = released_amount
        milestone["refunded_amount"] = refunded_amount

        snapshot["released_total"] += released_amount
        snapshot["refunded_total"] += refunded_amount
        snapshot["held_balance"] -= amount
        snapshot["active_dispute"] = None

        raised_at = dispute["raised_at"]
        snapshot["dispute_history"].append(
            {
                "milestone_id": dispute["milestone_id"],
                "raised_by": dispute["raised_by"],
                "reason": dispute["reason"],
                "raised_at": raised_at,
                "resolved_at": now,
                "resolved_by": actor,
                "outcome": outcome_val,
                "seller_share_bps": bps_val,
                "released_amount": released_amount,
                "refunded_amount": refunded_amount,
            }
        )

        if all(m["status"] in _TERMINAL_MILESTONE_STATUSES for m in snapshot["milestones"]):
            snapshot["status"] = "COMPLETED"
            snapshot["completed_at"] = now
        else:
            pause_duration = now - raised_at
            snapshot["status"] = "ACTIVE"
            for other in snapshot["milestones"]:
                if (
                    other["status"] == "SUBMITTED"
                    and other["review_deadline"] is not None
                    and other["review_deadline"] > raised_at
                ):
                    other["review_deadline"] += pause_duration

        return self._record_result(record, now, key, fingerprint)

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        now = self._read_clock()
        record = self._get_record(escrow_id)
        _require_actor_str(actor)
        key = _require_optional_key(idempotency_key)

        fingerprint: tuple[Any, ...] = ("cancel_escrow", actor)
        replayed = self._check_idempotency(record, key, fingerprint)
        if replayed is not None:
            return replayed

        snapshot = record.snapshot
        if actor != snapshot["buyer"]:
            raise AuthorizationError("only buyer may cancel the escrow")

        status = snapshot["status"]
        if status == "CREATED":
            for milestone in snapshot["milestones"]:
                milestone["status"] = "CANCELLED"
        elif status == "ACTIVE":
            if any(m["status"] != "PENDING" for m in snapshot["milestones"]):
                raise InvalidStateError(
                    "cannot cancel ACTIVE escrow unless all milestones are still PENDING"
                )
            for milestone in snapshot["milestones"]:
                milestone["status"] = "CANCELLED"
                milestone["refunded_amount"] = milestone["amount"]
                milestone["settled_at"] = now
            snapshot["refunded_total"] += snapshot["held_balance"]
            snapshot["held_balance"] = 0
        else:
            raise InvalidStateError(f"cannot cancel escrow in status {status!r}")

        snapshot["status"] = "CANCELLED"
        snapshot["cancelled_at"] = now
        return self._record_result(record, now, key, fingerprint)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due review-window auto-releases for one or all escrows."""
        now = self._read_clock()
        if escrow_id is not None:
            records = [self._get_record(escrow_id)]
        else:
            records = list(self._escrows.values())

        released: list[dict[str, Any]] = []
        for record in records:
            snapshot = record.snapshot
            if snapshot["status"] != "ACTIVE":
                continue
            changed = False
            for milestone in snapshot["milestones"]:
                if (
                    milestone["status"] == "SUBMITTED"
                    and milestone["review_deadline"] is not None
                    and now >= milestone["review_deadline"]
                ):
                    amount = milestone["amount"]
                    milestone["status"] = "RELEASED"
                    milestone["released_amount"] = amount
                    milestone["settled_at"] = now
                    snapshot["released_total"] += amount
                    snapshot["held_balance"] -= amount
                    released.append(
                        {
                            "escrow_id": snapshot["escrow_id"],
                            "milestone_id": milestone["milestone_id"],
                            "amount": amount,
                        }
                    )
                    changed = True
            if changed:
                self._maybe_complete(snapshot, now)
                self._assert_invariants(snapshot)

        self._commit_clock(now)
        return {"now": now, "released": released}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        record = self._get_record(escrow_id)
        return copy.deepcopy(record.snapshot)
