"""In-memory Escrow & Milestone Settlement Engine implementation (v1)."""

from __future__ import annotations

import copy
from collections.abc import Callable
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


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise ValidationError(f"{name} must be a non-empty string")
    return value


def _require_positive_int(value: Any, name: str) -> int:
    if not _is_strict_int(value) or value <= 0:
        raise ValidationError(f"{name} must be a strictly positive integer")
    return value


def _require_optional_idempotency_key(idempotency_key: str | None) -> str | None:
    if idempotency_key is None:
        return None
    return _require_non_empty_str(idempotency_key, "idempotency_key")


def _validate_outcome_and_bps(outcome: Any, seller_share_bps: Any) -> tuple[str, int | None]:
    if not isinstance(outcome, str) or outcome not in _VALID_OUTCOMES:
        raise ValidationError("outcome must be one of 'release', 'refund', or 'split'")
    if outcome == "split":
        if not _is_strict_int(seller_share_bps) or not (1 <= seller_share_bps <= 9999):
            raise ValidationError("seller_share_bps must be an integer in 1..9999 for split")
        return outcome, seller_share_bps
    if seller_share_bps is not None:
        raise ValidationError(f"seller_share_bps must be None for outcome '{outcome}'")
    return outcome, None


def _parse_milestones(milestones: Any) -> list[tuple[str, int]]:
    if not isinstance(milestones, list) or len(milestones) == 0:
        raise ValidationError("milestones must be a non-empty list")

    parsed: list[tuple[str, int]] = []
    for index, item in enumerate(milestones):
        if not isinstance(item, dict):
            raise ValidationError(f"milestones[{index}] must be a dict")
        if set(item.keys()) != {"milestone_id", "amount"}:
            raise ValidationError(
                f"milestones[{index}] must contain exactly 'milestone_id' and 'amount'"
            )
        milestone_id = _require_non_empty_str(item["milestone_id"], f"milestones[{index}].milestone_id")
        amount = _require_positive_int(item["amount"], f"milestones[{index}].amount")
        parsed.append((milestone_id, amount))

    seen: set[str] = set()
    for milestone_id, _ in parsed:
        if milestone_id in seen:
            raise ConflictError(f"Duplicate milestone_id '{milestone_id}'")
        seen.add(milestone_id)

    return parsed


class _Milestone:
    __slots__ = (
        "milestone_id",
        "amount",
        "status",
        "submitted_at",
        "review_deadline",
        "settled_at",
        "released_amount",
        "refunded_amount",
    )

    def __init__(self, milestone_id: str, amount: int) -> None:
        self.milestone_id = milestone_id
        self.amount = amount
        self.status = "PENDING"
        self.submitted_at: int | None = None
        self.review_deadline: int | None = None
        self.settled_at: int | None = None
        self.released_amount = 0
        self.refunded_amount = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "milestone_id": self.milestone_id,
            "amount": self.amount,
            "status": self.status,
            "submitted_at": self.submitted_at,
            "review_deadline": self.review_deadline,
            "settled_at": self.settled_at,
            "released_amount": self.released_amount,
            "refunded_amount": self.refunded_amount,
        }


class _Escrow:
    __slots__ = (
        "escrow_id",
        "buyer",
        "seller",
        "arbiter",
        "review_window_seconds",
        "total_amount",
        "created_at",
        "milestones",
        "status",
        "funded_amount",
        "released_total",
        "refunded_total",
        "held_balance",
        "funded_at",
        "completed_at",
        "cancelled_at",
        "active_dispute",
        "dispute_history",
        "idempotency_cache",
        "_milestone_index",
    )

    def __init__(
        self,
        escrow_id: str,
        buyer: str,
        seller: str,
        arbiter: str,
        review_window_seconds: int,
        total_amount: int,
        created_at: int,
        milestones: list[_Milestone],
    ) -> None:
        self.escrow_id = escrow_id
        self.buyer = buyer
        self.seller = seller
        self.arbiter = arbiter
        self.review_window_seconds = review_window_seconds
        self.total_amount = total_amount
        self.created_at = created_at
        self.milestones = milestones
        self.status = "CREATED"
        self.funded_amount = 0
        self.released_total = 0
        self.refunded_total = 0
        self.held_balance = 0
        self.funded_at: int | None = None
        self.completed_at: int | None = None
        self.cancelled_at: int | None = None
        self.active_dispute: dict[str, Any] | None = None
        self.dispute_history: list[dict[str, Any]] = []
        self.idempotency_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._milestone_index = {m.milestone_id: m for m in milestones}

    def get_milestone(self, milestone_id: str) -> _Milestone:
        milestone = self._milestone_index.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"Unknown milestone_id '{milestone_id}'")
        return milestone

    def snapshot(self) -> dict[str, Any]:
        return {
            "escrow_id": self.escrow_id,
            "status": self.status,
            "buyer": self.buyer,
            "seller": self.seller,
            "arbiter": self.arbiter,
            "review_window_seconds": self.review_window_seconds,
            "total_amount": self.total_amount,
            "funded_amount": self.funded_amount,
            "released_total": self.released_total,
            "refunded_total": self.refunded_total,
            "held_balance": self.held_balance,
            "created_at": self.created_at,
            "funded_at": self.funded_at,
            "completed_at": self.completed_at,
            "cancelled_at": self.cancelled_at,
            "milestones": [m.to_dict() for m in self.milestones],
            "active_dispute": None if self.active_dispute is None else dict(self.active_dispute),
            "dispute_history": [dict(entry) for entry in self.dispute_history],
        }


class EscrowEngine:
    """In-memory milestone escrow engine using integer cents and an injected clock."""

    def __init__(self, clock: Callable[[], int]) -> None:
        """Initialize the engine with a monotonic integer-second clock callable."""
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._escrows: dict[str, _Escrow] = {}

    def _get_escrow(self, escrow_id: Any) -> _Escrow:
        validated_id = _require_non_empty_str(escrow_id, "escrow_id")
        escrow = self._escrows.get(validated_id)
        if escrow is None:
            raise NotFoundError(f"Unknown escrow_id '{validated_id}'")
        return escrow

    def _check_idempotency(
        self,
        escrow: _Escrow,
        idempotency_key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        if idempotency_key is None:
            return None
        cached = escrow.idempotency_cache.get(idempotency_key)
        if cached is None:
            return None
        cached_fingerprint, cached_snapshot = cached
        if cached_fingerprint != fingerprint:
            raise ConflictError(
                f"idempotency_key '{idempotency_key}' was already used with a different request"
            )
        return copy.deepcopy(cached_snapshot)

    def _record_and_return(
        self,
        escrow: _Escrow,
        idempotency_key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any]:
        self._assert_invariants(escrow)
        snapshot = escrow.snapshot()
        if idempotency_key is not None:
            escrow.idempotency_cache[idempotency_key] = (fingerprint, copy.deepcopy(snapshot))
        return snapshot

    @staticmethod
    def _assert_invariants(escrow: _Escrow) -> None:
        if escrow.released_total + escrow.refunded_total + escrow.held_balance != escrow.funded_amount:
            raise ValidationError("Fund conservation invariant violated")
        if escrow.funded_amount not in (0, escrow.total_amount):
            raise ValidationError("Funded amount invariant violated")
        if escrow.status in _TERMINAL_ESCROW_STATUSES and escrow.held_balance != 0:
            raise ValidationError("Terminal escrow must have zero held_balance")
        if sum(m.released_amount for m in escrow.milestones) != escrow.released_total:
            raise ValidationError("Milestone released sum invariant violated")
        if sum(m.refunded_amount for m in escrow.milestones) != escrow.refunded_total:
            raise ValidationError("Milestone refunded sum invariant violated")

    @staticmethod
    def _maybe_complete(escrow: _Escrow, now: int) -> None:
        if all(m.status in _TERMINAL_MILESTONE_STATUSES for m in escrow.milestones):
            escrow.status = "COMPLETED"
            escrow.completed_at = now
        else:
            escrow.status = "ACTIVE"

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
        now = self._clock()
        escrow_id = _require_non_empty_str(escrow_id, "escrow_id")
        key = _require_optional_idempotency_key(idempotency_key)
        buyer = _require_non_empty_str(buyer, "buyer")
        seller = _require_non_empty_str(seller, "seller")
        arbiter = _require_non_empty_str(arbiter, "arbiter")
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")
        review_window_seconds = _require_positive_int(review_window_seconds, "review_window_seconds")
        parsed_milestones = _parse_milestones(milestones)

        fingerprint: tuple[Any, ...] = (
            "create_escrow",
            None,
            escrow_id,
            buyer,
            seller,
            arbiter,
            tuple(parsed_milestones),
            review_window_seconds,
        )

        existing = self._escrows.get(escrow_id)
        if existing is not None:
            replay = self._check_idempotency(existing, key, fingerprint)
            if replay is not None:
                return replay
            raise ConflictError(f"Escrow '{escrow_id}' already exists")

        milestone_objs = [_Milestone(milestone_id=mid, amount=amt) for mid, amt in parsed_milestones]
        total_amount = sum(amt for _, amt in parsed_milestones)
        escrow = _Escrow(
            escrow_id=escrow_id,
            buyer=buyer,
            seller=seller,
            arbiter=arbiter,
            review_window_seconds=review_window_seconds,
            total_amount=total_amount,
            created_at=now,
            milestones=milestone_objs,
        )
        self._assert_invariants(escrow)
        snapshot = escrow.snapshot()
        if key is not None:
            escrow.idempotency_cache[key] = (fingerprint, copy.deepcopy(snapshot))
        self._escrows[escrow_id] = escrow
        return snapshot

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Fund a CREATED escrow as buyer with exact total_amount; return snapshot dict."""
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _require_optional_idempotency_key(idempotency_key)
        actor = _require_non_empty_str(actor, "actor")
        amount = _require_positive_int(amount, "amount")

        fingerprint = ("fund_escrow", actor, escrow.escrow_id, amount)
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.buyer:
            raise AuthorizationError("Only buyer may fund the escrow")
        if amount != escrow.total_amount:
            raise ValidationError("Funding amount must equal escrow total_amount")
        if escrow.status != "CREATED":
            raise InvalidStateError(f"Cannot fund escrow in status '{escrow.status}'")

        escrow.funded_amount = escrow.total_amount
        escrow.held_balance = escrow.total_amount
        escrow.funded_at = now
        escrow.status = "ACTIVE"
        return self._record_and_return(escrow, key, fingerprint)

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PENDING milestone as seller on an ACTIVE escrow; return snapshot dict."""
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _require_optional_idempotency_key(idempotency_key)
        actor = _require_non_empty_str(actor, "actor")
        milestone_id = _require_non_empty_str(milestone_id, "milestone_id")

        fingerprint = ("submit_milestone", actor, escrow.escrow_id, milestone_id)
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.seller:
            raise AuthorizationError("Only seller may submit milestones")
        milestone = escrow.get_milestone(milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot submit milestone in escrow status '{escrow.status}'")
        if milestone.status != "PENDING":
            raise InvalidStateError(f"Cannot submit milestone in status '{milestone.status}'")

        milestone.status = "SUBMITTED"
        milestone.submitted_at = now
        milestone.review_deadline = now + escrow.review_window_seconds
        return self._record_and_return(escrow, key, fingerprint)

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Approve a SUBMITTED milestone as buyer, releasing its funds; return snapshot dict."""
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _require_optional_idempotency_key(idempotency_key)
        actor = _require_non_empty_str(actor, "actor")
        milestone_id = _require_non_empty_str(milestone_id, "milestone_id")

        fingerprint = ("approve_milestone", actor, escrow.escrow_id, milestone_id)
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.buyer:
            raise AuthorizationError("Only buyer may approve milestones")
        milestone = escrow.get_milestone(milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot approve milestone in escrow status '{escrow.status}'")
        if milestone.status != "SUBMITTED":
            raise InvalidStateError(f"Cannot approve milestone in status '{milestone.status}'")

        milestone.status = "RELEASED"
        milestone.released_amount = milestone.amount
        milestone.settled_at = now
        escrow.released_total += milestone.amount
        escrow.held_balance -= milestone.amount
        self._maybe_complete(escrow, now)
        return self._record_and_return(escrow, key, fingerprint)

    def raise_dispute(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute on a SUBMITTED milestone as buyer or seller; return snapshot dict."""
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _require_optional_idempotency_key(idempotency_key)
        actor = _require_non_empty_str(actor, "actor")
        milestone_id = _require_non_empty_str(milestone_id, "milestone_id")
        reason = _require_non_empty_str(reason, "reason")

        fingerprint = ("raise_dispute", actor, escrow.escrow_id, milestone_id, reason)
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor not in (escrow.buyer, escrow.seller):
            raise AuthorizationError("Only buyer or seller may raise a dispute")
        milestone = escrow.get_milestone(milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot raise dispute in escrow status '{escrow.status}'")
        if milestone.status != "SUBMITTED":
            raise InvalidStateError(f"Cannot raise dispute on milestone in status '{milestone.status}'")
        if milestone.review_deadline is not None and now >= milestone.review_deadline:
            raise InvalidStateError("Review window has expired for this milestone")

        escrow.status = "DISPUTED"
        escrow.active_dispute = {
            "milestone_id": milestone.milestone_id,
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
        """Resolve the active dispute as arbiter and return the updated snapshot dict."""
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _require_optional_idempotency_key(idempotency_key)
        actor = _require_non_empty_str(actor, "actor")
        outcome, bps = _validate_outcome_and_bps(outcome, seller_share_bps)

        fingerprint = ("resolve_dispute", actor, escrow.escrow_id, outcome, bps)
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.arbiter:
            raise AuthorizationError("Only arbiter may resolve a dispute")
        if escrow.status != "DISPUTED" or escrow.active_dispute is None:
            raise InvalidStateError(f"Cannot resolve dispute in escrow status '{escrow.status}'")

        dispute = escrow.active_dispute
        milestone = escrow.get_milestone(dispute["milestone_id"])
        amount = milestone.amount

        if outcome == "release":
            milestone.status = "RELEASED"
            released_amount = amount
            refunded_amount = 0
        elif outcome == "refund":
            milestone.status = "REFUNDED"
            released_amount = 0
            refunded_amount = amount
        else:
            assert bps is not None
            milestone.status = "SPLIT"
            released_amount = (amount * bps) // 10000
            refunded_amount = amount - released_amount

        milestone.released_amount = released_amount
        milestone.refunded_amount = refunded_amount
        milestone.settled_at = now
        escrow.released_total += released_amount
        escrow.refunded_total += refunded_amount
        escrow.held_balance -= amount

        raised_at = dispute["raised_at"]
        pause_duration = now - raised_at
        for other in escrow.milestones:
            if (
                other.milestone_id != milestone.milestone_id
                and other.status == "SUBMITTED"
                and other.review_deadline is not None
                and other.review_deadline > raised_at
            ):
                other.review_deadline += pause_duration

        escrow.dispute_history.append(
            {
                "milestone_id": dispute["milestone_id"],
                "raised_by": dispute["raised_by"],
                "reason": dispute["reason"],
                "raised_at": raised_at,
                "resolved_at": now,
                "resolved_by": actor,
                "outcome": outcome,
                "seller_share_bps": bps,
                "released_amount": released_amount,
                "refunded_amount": refunded_amount,
            }
        )
        escrow.active_dispute = None
        self._maybe_complete(escrow, now)
        return self._record_and_return(escrow, key, fingerprint)

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        now = self._clock()
        escrow = self._get_escrow(escrow_id)
        key = _require_optional_idempotency_key(idempotency_key)
        actor = _require_non_empty_str(actor, "actor")

        fingerprint = ("cancel_escrow", actor, escrow.escrow_id)
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        if actor != escrow.buyer:
            raise AuthorizationError("Only buyer may cancel the escrow")
        if escrow.status not in ("CREATED", "ACTIVE"):
            raise InvalidStateError(f"Cannot cancel escrow in status '{escrow.status}'")
        if escrow.status == "ACTIVE" and any(m.status != "PENDING" for m in escrow.milestones):
            raise InvalidStateError("Cannot cancel ACTIVE escrow once any milestone has left PENDING")

        if escrow.status == "CREATED":
            for milestone in escrow.milestones:
                milestone.status = "CANCELLED"
        else:
            escrow.refunded_total += escrow.held_balance
            escrow.held_balance = 0
            for milestone in escrow.milestones:
                milestone.status = "CANCELLED"
                milestone.refunded_amount = milestone.amount
                milestone.settled_at = now

        escrow.status = "CANCELLED"
        escrow.cancelled_at = now
        return self._record_and_return(escrow, key, fingerprint)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due review-window auto-releases for one or all escrows."""
        now = self._clock()
        if escrow_id is not None:
            targets = [self._get_escrow(escrow_id)]
        else:
            targets = list(self._escrows.values())

        released: list[dict[str, Any]] = []
        for escrow in targets:
            if escrow.status != "ACTIVE":
                continue
            changed = False
            for milestone in escrow.milestones:
                if (
                    milestone.status == "SUBMITTED"
                    and milestone.review_deadline is not None
                    and now >= milestone.review_deadline
                ):
                    milestone.status = "RELEASED"
                    milestone.settled_at = now
                    milestone.released_amount = milestone.amount
                    escrow.released_total += milestone.amount
                    escrow.held_balance -= milestone.amount
                    released.append(
                        {
                            "escrow_id": escrow.escrow_id,
                            "milestone_id": milestone.milestone_id,
                            "amount": milestone.amount,
                        }
                    )
                    changed = True
            if changed:
                self._maybe_complete(escrow, now)
                self._assert_invariants(escrow)

        return {"now": now, "released": released}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        escrow = self._get_escrow(escrow_id)
        return escrow.snapshot()
