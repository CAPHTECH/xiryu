"""Escrow & Milestone Settlement Engine implementation (v1)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

TERMINAL_ESCROW_STATUSES = frozenset({"COMPLETED", "CANCELLED"})
TERMINAL_MILESTONE_STATUSES = frozenset({"RELEASED", "REFUNDED", "SPLIT", "CANCELLED"})
VALID_DISPUTE_OUTCOMES = frozenset({"release", "refund", "split"})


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


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or value == "" or value.strip() == "":
        raise ValidationError(f"{name} must be a non-empty, non-whitespace string.")
    return value


def _require_positive_int(value: Any, name: str) -> int:
    if not _is_strict_int(value) or value <= 0:
        raise ValidationError(f"{name} must be a strictly positive integer.")
    return value


def _validate_idempotency_key(idempotency_key: str | None) -> str | None:
    if idempotency_key is None:
        return None
    return _require_non_empty_str(idempotency_key, "idempotency_key")


def _validate_milestones(milestones: Any) -> list[tuple[str, int]]:
    if not isinstance(milestones, list) or len(milestones) == 0:
        raise ValidationError("milestones must be a non-empty list.")

    parsed: list[tuple[str, int]] = []
    for idx, item in enumerate(milestones):
        if not isinstance(item, dict):
            raise ValidationError(f"milestones[{idx}] must be a dict.")
        if set(item.keys()) != {"milestone_id", "amount"}:
            raise ValidationError(
                f"milestones[{idx}] must contain exactly 'milestone_id' and 'amount'."
            )
        milestone_id = _require_non_empty_str(
            item["milestone_id"], f"milestones[{idx}].milestone_id"
        )
        amount = _require_positive_int(item["amount"], f"milestones[{idx}].amount")
        parsed.append((milestone_id, amount))

    seen: set[str] = set()
    for milestone_id, _ in parsed:
        if milestone_id in seen:
            raise ConflictError(f"Duplicate milestone_id: {milestone_id!r}.")
        seen.add(milestone_id)

    return parsed


def _assert_invariants(escrow: dict[str, Any]) -> None:
    released = escrow["released_total"]
    refunded = escrow["refunded_total"]
    held = escrow["held_balance"]
    funded = escrow["funded_amount"]
    if released + refunded + held != funded:
        raise ValidationError(
            "Fund conservation invariant violated: "
            f"{released} + {refunded} + {held} != {funded}."
        )
    if escrow["status"] in TERMINAL_ESCROW_STATUSES and held != 0:
        raise ValidationError(
            f"Terminal escrow {escrow['escrow_id']!r} must have held_balance == 0, got {held}."
        )


def _find_milestone(escrow: dict[str, Any], milestone_id: str) -> dict[str, Any]:
    for milestone in escrow["milestones"]:
        if milestone["milestone_id"] == milestone_id:
            return milestone
    raise NotFoundError(
        f"Milestone {milestone_id!r} not found in escrow {escrow['escrow_id']!r}."
    )


def _maybe_complete_escrow(escrow: dict[str, Any], now: int) -> None:
    if all(m["status"] in TERMINAL_MILESTONE_STATUSES for m in escrow["milestones"]):
        escrow["status"] = "COMPLETED"
        escrow["completed_at"] = now


def _actor_token(actor: Any) -> tuple[type[Any], Any]:
    return (type(actor), actor)


class EscrowEngine:
    """In-memory milestone escrow engine using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        """Initialize the engine with a monotonic integer-second clock callable."""
        self._clock = clock
        self._last_now: int | None = None
        self._escrows: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, dict[str, tuple[tuple[Any, ...], dict[str, Any]]]] = {}

    def _read_clock(self) -> int:
        now = self._clock()
        if not _is_strict_int(now):
            raise ValidationError("clock() must return an integer timestamp.")
        if self._last_now is not None and now < self._last_now:
            raise ValidationError(
                f"clock() moved backwards from {self._last_now} to {now}."
            )
        self._last_now = now
        return now

    def _get_escrow(self, escrow_id: str) -> dict[str, Any]:
        escrow = self._escrows.get(escrow_id)
        if escrow is None:
            raise NotFoundError(f"Escrow {escrow_id!r} not found.")
        return escrow

    def _check_idempotency(
        self,
        escrow_id: str,
        idempotency_key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        if idempotency_key is None:
            return None
        entries = self._idempotency.get(escrow_id)
        if entries is None or idempotency_key not in entries:
            return None
        stored_fingerprint, stored_snapshot = entries[idempotency_key]
        if stored_fingerprint != fingerprint:
            raise ConflictError(
                f"Idempotency key {idempotency_key!r} reused on escrow "
                f"{escrow_id!r} with a different request."
            )
        return copy.deepcopy(stored_snapshot)

    def _record_and_snapshot(
        self,
        escrow: dict[str, Any],
        idempotency_key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any]:
        _assert_invariants(escrow)
        snapshot = copy.deepcopy(escrow)
        if idempotency_key is not None:
            self._idempotency.setdefault(escrow["escrow_id"], {})[idempotency_key] = (
                fingerprint,
                copy.deepcopy(snapshot),
            )
        return snapshot

    @staticmethod
    def _require_actor(actor: Any, allowed: tuple[str, ...]) -> None:
        if not isinstance(actor, str) or actor not in allowed:
            raise AuthorizationError(f"Actor {actor!r} is not authorized for this operation.")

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
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        buyer = _require_non_empty_str(buyer, "buyer")
        seller = _require_non_empty_str(seller, "seller")
        arbiter = _require_non_empty_str(arbiter, "arbiter")
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct strings.")
        review_window_seconds = _require_positive_int(
            review_window_seconds, "review_window_seconds"
        )
        parsed_milestones = _validate_milestones(milestones)

        fingerprint = (
            "create_escrow",
            None,
            escrow_id,
            buyer,
            seller,
            arbiter,
            tuple(parsed_milestones),
            review_window_seconds,
        )

        if escrow_id in self._escrows:
            replayed = self._check_idempotency(escrow_id, key, fingerprint)
            if replayed is not None:
                return replayed
            raise ConflictError(f"Escrow {escrow_id!r} already exists.")

        milestone_records = [
            {
                "milestone_id": milestone_id,
                "amount": amount,
                "status": "PENDING",
                "submitted_at": None,
                "review_deadline": None,
                "settled_at": None,
                "released_amount": 0,
                "refunded_amount": 0,
            }
            for milestone_id, amount in parsed_milestones
        ]
        total_amount = sum(amount for _, amount in parsed_milestones)

        escrow: dict[str, Any] = {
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
            "milestones": milestone_records,
            "active_dispute": None,
            "dispute_history": [],
        }

        self._escrows[escrow_id] = escrow
        self._idempotency[escrow_id] = {}
        return self._record_and_snapshot(escrow, key, fingerprint)

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Fund a CREATED escrow as buyer with exact total_amount; return snapshot dict."""
        now = self._read_clock()
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        amount = _require_positive_int(amount, "amount")

        escrow = self._get_escrow(escrow_id)
        fingerprint = ("fund_escrow", _actor_token(actor), escrow_id, amount)
        replayed = self._check_idempotency(escrow_id, key, fingerprint)
        if replayed is not None:
            return replayed

        self._require_actor(actor, (escrow["buyer"],))
        if amount != escrow["total_amount"]:
            raise ValidationError(
                f"Funding amount {amount} must equal total_amount {escrow['total_amount']}."
            )
        if escrow["status"] != "CREATED":
            raise InvalidStateError(
                f"Cannot fund escrow {escrow_id!r} in status {escrow['status']!r}."
            )

        escrow["funded_amount"] = escrow["total_amount"]
        escrow["held_balance"] = escrow["total_amount"]
        escrow["funded_at"] = now
        escrow["status"] = "ACTIVE"
        return self._record_and_snapshot(escrow, key, fingerprint)

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PENDING milestone as seller on an ACTIVE escrow; return snapshot dict."""
        now = self._read_clock()
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        milestone_id = _require_non_empty_str(milestone_id, "milestone_id")

        escrow = self._get_escrow(escrow_id)
        fingerprint = ("submit_milestone", _actor_token(actor), escrow_id, milestone_id)
        replayed = self._check_idempotency(escrow_id, key, fingerprint)
        if replayed is not None:
            return replayed

        self._require_actor(actor, (escrow["seller"],))
        milestone = _find_milestone(escrow, milestone_id)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(
                f"Cannot submit milestone on escrow {escrow_id!r} in status {escrow['status']!r}."
            )
        if milestone["status"] != "PENDING":
            raise InvalidStateError(
                f"Cannot submit milestone {milestone_id!r} in status {milestone['status']!r}."
            )

        milestone["status"] = "SUBMITTED"
        milestone["submitted_at"] = now
        milestone["review_deadline"] = now + escrow["review_window_seconds"]
        return self._record_and_snapshot(escrow, key, fingerprint)

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Approve a SUBMITTED milestone as buyer, releasing its funds; return snapshot dict."""
        now = self._read_clock()
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        milestone_id = _require_non_empty_str(milestone_id, "milestone_id")

        escrow = self._get_escrow(escrow_id)
        fingerprint = ("approve_milestone", _actor_token(actor), escrow_id, milestone_id)
        replayed = self._check_idempotency(escrow_id, key, fingerprint)
        if replayed is not None:
            return replayed

        self._require_actor(actor, (escrow["buyer"],))
        milestone = _find_milestone(escrow, milestone_id)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(
                f"Cannot approve milestone on escrow {escrow_id!r} in status {escrow['status']!r}."
            )
        if milestone["status"] != "SUBMITTED":
            raise InvalidStateError(
                f"Cannot approve milestone {milestone_id!r} in status {milestone['status']!r}."
            )

        amount = milestone["amount"]
        milestone["status"] = "RELEASED"
        milestone["released_amount"] = amount
        milestone["settled_at"] = now
        escrow["released_total"] += amount
        escrow["held_balance"] -= amount
        _maybe_complete_escrow(escrow, now)
        return self._record_and_snapshot(escrow, key, fingerprint)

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
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        milestone_id = _require_non_empty_str(milestone_id, "milestone_id")
        reason = _require_non_empty_str(reason, "reason")

        escrow = self._get_escrow(escrow_id)
        fingerprint = ("raise_dispute", _actor_token(actor), escrow_id, milestone_id, reason)
        replayed = self._check_idempotency(escrow_id, key, fingerprint)
        if replayed is not None:
            return replayed

        self._require_actor(actor, (escrow["buyer"], escrow["seller"]))
        milestone = _find_milestone(escrow, milestone_id)
        if escrow["status"] != "ACTIVE":
            raise InvalidStateError(
                f"Cannot raise dispute on escrow {escrow_id!r} in status {escrow['status']!r}."
            )
        if milestone["status"] != "SUBMITTED":
            raise InvalidStateError(
                f"Cannot raise dispute on milestone {milestone_id!r} in status {milestone['status']!r}."
            )
        if now >= milestone["review_deadline"]:
            raise InvalidStateError(
                f"Review window expired for milestone {milestone_id!r} at {milestone['review_deadline']}."
            )

        escrow["status"] = "DISPUTED"
        escrow["active_dispute"] = {
            "milestone_id": milestone_id,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_and_snapshot(escrow, key, fingerprint)

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the active dispute as arbiter."""
        now = self._read_clock()
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)
        if not isinstance(outcome, str) or outcome not in VALID_DISPUTE_OUTCOMES:
            raise ValidationError(
                f"outcome must be one of {sorted(VALID_DISPUTE_OUTCOMES)}."
            )
        if outcome == "split":
            if not _is_strict_int(seller_share_bps) or not (1 <= seller_share_bps <= 9999):
                raise ValidationError(
                    "seller_share_bps must be an integer in 1..9999 for outcome='split'."
                )
        else:
            if seller_share_bps is not None:
                raise ValidationError(
                    f"seller_share_bps must be None for outcome={outcome!r}."
                )

        escrow = self._get_escrow(escrow_id)
        fingerprint = (
            "resolve_dispute",
            _actor_token(actor),
            escrow_id,
            outcome,
            seller_share_bps,
        )
        replayed = self._check_idempotency(escrow_id, key, fingerprint)
        if replayed is not None:
            return replayed

        self._require_actor(actor, (escrow["arbiter"],))
        if escrow["status"] != "DISPUTED" or escrow["active_dispute"] is None:
            raise InvalidStateError(
                f"Cannot resolve dispute on escrow {escrow_id!r} in status {escrow['status']!r}."
            )

        dispute = escrow["active_dispute"]
        disputed_milestone_id = dispute["milestone_id"]
        raised_at = dispute["raised_at"]
        milestone = _find_milestone(escrow, disputed_milestone_id)
        amount = milestone["amount"]

        if outcome == "release":
            released_amount = amount
            refunded_amount = 0
            milestone["status"] = "RELEASED"
        elif outcome == "refund":
            released_amount = 0
            refunded_amount = amount
            milestone["status"] = "REFUNDED"
        else:
            released_amount = (amount * seller_share_bps) // 10000
            refunded_amount = amount - released_amount
            milestone["status"] = "SPLIT"

        milestone["released_amount"] = released_amount
        milestone["refunded_amount"] = refunded_amount
        milestone["settled_at"] = now

        escrow["released_total"] += released_amount
        escrow["refunded_total"] += refunded_amount
        escrow["held_balance"] -= amount

        escrow["active_dispute"] = None
        escrow["dispute_history"].append(
            {
                "milestone_id": disputed_milestone_id,
                "raised_by": dispute["raised_by"],
                "reason": dispute["reason"],
                "raised_at": raised_at,
                "resolved_at": now,
                "resolved_by": actor,
                "outcome": outcome,
                "seller_share_bps": seller_share_bps,
                "released_amount": released_amount,
                "refunded_amount": refunded_amount,
            }
        )

        freeze_duration = now - raised_at
        for other in escrow["milestones"]:
            if (
                other["milestone_id"] != disputed_milestone_id
                and other["status"] == "SUBMITTED"
                and other["review_deadline"] > raised_at
            ):
                other["review_deadline"] += freeze_duration

        if all(m["status"] in TERMINAL_MILESTONE_STATUSES for m in escrow["milestones"]):
            escrow["status"] = "COMPLETED"
            escrow["completed_at"] = now
        else:
            escrow["status"] = "ACTIVE"

        return self._record_and_snapshot(escrow, key, fingerprint)

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        now = self._read_clock()
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _validate_idempotency_key(idempotency_key)

        escrow = self._get_escrow(escrow_id)
        fingerprint = ("cancel_escrow", _actor_token(actor), escrow_id)
        replayed = self._check_idempotency(escrow_id, key, fingerprint)
        if replayed is not None:
            return replayed

        self._require_actor(actor, (escrow["buyer"],))
        if escrow["status"] == "CREATED":
            escrow["status"] = "CANCELLED"
            escrow["cancelled_at"] = now
            for milestone in escrow["milestones"]:
                milestone["status"] = "CANCELLED"
            return self._record_and_snapshot(escrow, key, fingerprint)

        if escrow["status"] == "ACTIVE":
            if any(m["status"] != "PENDING" for m in escrow["milestones"]):
                raise InvalidStateError(
                    f"Cannot cancel ACTIVE escrow {escrow_id!r} once any milestone "
                    "is SUBMITTED or terminal."
                )
            escrow["status"] = "CANCELLED"
            escrow["cancelled_at"] = now
            escrow["refunded_total"] += escrow["held_balance"]
            escrow["held_balance"] = 0
            for milestone in escrow["milestones"]:
                milestone["status"] = "CANCELLED"
                milestone["refunded_amount"] = milestone["amount"]
                milestone["settled_at"] = now
            return self._record_and_snapshot(escrow, key, fingerprint)

        raise InvalidStateError(
            f"Cannot cancel escrow {escrow_id!r} in status {escrow['status']!r}."
        )

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due review-window auto-releases for one or all escrows."""
        now = self._read_clock()
        if escrow_id is None:
            targets = list(self._escrows.values())
        else:
            escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
            targets = [self._get_escrow(escrow_id)]

        released: list[dict[str, Any]] = []
        for escrow in targets:
            if escrow["status"] != "ACTIVE":
                continue
            changed = False
            for milestone in escrow["milestones"]:
                if (
                    milestone["status"] == "SUBMITTED"
                    and now >= milestone["review_deadline"]
                ):
                    amount = milestone["amount"]
                    milestone["status"] = "RELEASED"
                    milestone["settled_at"] = now
                    milestone["released_amount"] = amount
                    escrow["released_total"] += amount
                    escrow["held_balance"] -= amount
                    released.append(
                        {
                            "escrow_id": escrow["escrow_id"],
                            "milestone_id": milestone["milestone_id"],
                            "amount": amount,
                        }
                    )
                    changed = True
            if changed:
                _maybe_complete_escrow(escrow, now)
                _assert_invariants(escrow)

        return {"now": now, "released": released}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        return copy.deepcopy(self._get_escrow(escrow_id))
