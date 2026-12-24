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


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer (bool and float are rejected)")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty, non-whitespace string")
    return value


def _validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    return _require_non_empty_str(key, "idempotency_key")


@dataclass
class _Milestone:
    milestone_id: str
    amount: int
    status: str = "PENDING"
    submitted_at: int | None = None
    review_deadline: int | None = None
    settled_at: int | None = None
    released_amount: int = 0
    refunded_amount: int = 0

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


@dataclass(frozen=True)
class _IdempotencyEntry:
    fingerprint: tuple[Any, ...]
    snapshot: dict[str, Any]


@dataclass
class _Escrow:
    escrow_id: str
    buyer: str
    seller: str
    arbiter: str
    review_window_seconds: int
    total_amount: int
    created_at: int
    milestones: list[_Milestone]
    status: str = "CREATED"
    funded_amount: int = 0
    released_total: int = 0
    refunded_total: int = 0
    held_balance: int = 0
    funded_at: int | None = None
    completed_at: int | None = None
    cancelled_at: int | None = None
    active_dispute: dict[str, Any] | None = None
    dispute_history: list[dict[str, Any]] = field(default_factory=list)
    idempotency: dict[str, _IdempotencyEntry] = field(default_factory=dict)
    milestone_index: dict[str, _Milestone] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.milestone_index = {m.milestone_id: m for m in self.milestones}

    def all_milestones_terminal(self) -> bool:
        return all(m.status in _TERMINAL_MILESTONE_STATUSES for m in self.milestones)

    def to_dict(self) -> dict[str, Any]:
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
            "active_dispute": (
                None if self.active_dispute is None else dict(self.active_dispute)
            ),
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

    def _get_escrow(self, escrow_id: str) -> _Escrow:
        if not isinstance(escrow_id, str):
            raise NotFoundError(f"Unknown escrow_id: {escrow_id!r}")
        escrow = self._escrows.get(escrow_id)
        if escrow is None:
            raise NotFoundError(f"Unknown escrow_id: {escrow_id!r}")
        return escrow

    def _get_milestone(self, escrow: _Escrow, milestone_id: str) -> _Milestone:
        if not isinstance(milestone_id, str):
            raise NotFoundError(f"Unknown milestone_id: {milestone_id!r}")
        milestone = escrow.milestone_index.get(milestone_id)
        if milestone is None:
            raise NotFoundError(f"Unknown milestone_id: {milestone_id!r}")
        return milestone

    def _check_idempotency(
        self,
        escrow: _Escrow,
        key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        if key is None:
            return None
        entry = escrow.idempotency.get(key)
        if entry is None:
            return None
        if entry.fingerprint != fingerprint:
            raise ConflictError(
                f"Idempotency key {key!r} was already used on escrow "
                f"{escrow.escrow_id!r} with a different request"
            )
        return copy.deepcopy(entry.snapshot)

    def _record_and_snapshot(
        self,
        escrow: _Escrow,
        key: str | None,
        fingerprint: tuple[Any, ...],
    ) -> dict[str, Any]:
        snapshot = escrow.to_dict()
        if key is not None:
            escrow.idempotency[key] = _IdempotencyEntry(
                fingerprint=fingerprint,
                snapshot=copy.deepcopy(snapshot),
            )
        return snapshot

    def _require_actor(self, actor: str, allowed: tuple[str, ...]) -> None:
        if not isinstance(actor, str) or actor not in allowed:
            raise AuthorizationError(f"Actor {actor!r} is not authorized for this operation")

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
        key = _validate_idempotency_key(idempotency_key)
        _require_non_empty_str(escrow_id, "escrow_id")
        _require_non_empty_str(buyer, "buyer")
        _require_non_empty_str(seller, "seller")
        _require_non_empty_str(arbiter, "arbiter")
        if len({buyer, seller, arbiter}) != 3:
            raise ValidationError("buyer, seller, and arbiter must be distinct")

        _require_int(review_window_seconds, "review_window_seconds")
        if review_window_seconds <= 0:
            raise ValidationError("review_window_seconds must be strictly positive")

        if not isinstance(milestones, list) or len(milestones) == 0:
            raise ValidationError("milestones must be a non-empty list")

        parsed_milestones: list[tuple[str, int]] = []
        for idx, item in enumerate(milestones):
            if not isinstance(item, dict):
                raise ValidationError(f"milestones[{idx}] must be a dict")
            if set(item.keys()) != {"milestone_id", "amount"}:
                raise ValidationError(
                    f"milestones[{idx}] must contain exactly 'milestone_id' and 'amount'"
                )
            m_id = _require_non_empty_str(item["milestone_id"], f"milestones[{idx}].milestone_id")
            m_amount = _require_int(item["amount"], f"milestones[{idx}].amount")
            if m_amount <= 0:
                raise ValidationError(f"milestones[{idx}].amount must be strictly positive")
            parsed_milestones.append((m_id, m_amount))

        seen_ids: set[str] = set()
        for m_id, _ in parsed_milestones:
            if m_id in seen_ids:
                raise ConflictError(f"Duplicate milestone_id: {m_id!r}")
            seen_ids.add(m_id)

        fingerprint: tuple[Any, ...] = (
            "create_escrow",
            None,
            (escrow_id, buyer, seller, arbiter, tuple(parsed_milestones), review_window_seconds),
        )

        existing = self._escrows.get(escrow_id)
        if existing is not None:
            replay = self._check_idempotency(existing, key, fingerprint)
            if replay is not None:
                return replay
            raise ConflictError(f"Escrow {escrow_id!r} already exists")

        now = self._clock()
        milestone_objs = [_Milestone(milestone_id=m_id, amount=m_amount) for m_id, m_amount in parsed_milestones]
        total_amount = sum(m_amount for _, m_amount in parsed_milestones)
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
        self._escrows[escrow_id] = escrow
        return self._record_and_snapshot(escrow, key, fingerprint)

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Fund a CREATED escrow as buyer with exact total_amount; return snapshot dict."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        _require_int(amount, "amount")
        fingerprint: tuple[Any, ...] = ("fund_escrow", actor, (escrow_id, amount))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer,))
        if amount != escrow.total_amount:
            raise ValidationError(
                f"Funding amount {amount} must equal total_amount {escrow.total_amount}"
            )
        if escrow.status != "CREATED":
            raise InvalidStateError(f"Cannot fund escrow in status {escrow.status}")

        now = self._clock()
        escrow.funded_amount = escrow.total_amount
        escrow.held_balance = escrow.total_amount
        escrow.funded_at = now
        escrow.status = "ACTIVE"
        return self._record_and_snapshot(escrow, key, fingerprint)

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PENDING milestone as seller on an ACTIVE escrow; return snapshot dict."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("submit_milestone", actor, (escrow_id, milestone_id))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.seller,))
        milestone = self._get_milestone(escrow, milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot submit milestone in escrow status {escrow.status}")
        if milestone.status != "PENDING":
            raise InvalidStateError(f"Cannot submit milestone in status {milestone.status}")

        now = self._clock()
        milestone.status = "SUBMITTED"
        milestone.submitted_at = now
        milestone.review_deadline = now + escrow.review_window_seconds
        return self._record_and_snapshot(escrow, key, fingerprint)

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Approve a SUBMITTED milestone as buyer, releasing its funds; return snapshot dict."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("approve_milestone", actor, (escrow_id, milestone_id))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer,))
        milestone = self._get_milestone(escrow, milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot approve milestone in escrow status {escrow.status}")
        if milestone.status != "SUBMITTED":
            raise InvalidStateError(f"Cannot approve milestone in status {milestone.status}")

        now = self._clock()
        milestone.status = "RELEASED"
        milestone.settled_at = now
        milestone.released_amount = milestone.amount
        escrow.released_total += milestone.amount
        escrow.held_balance -= milestone.amount
        if escrow.all_milestones_terminal():
            escrow.status = "COMPLETED"
            escrow.completed_at = now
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
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(reason, "reason")
        fingerprint: tuple[Any, ...] = ("raise_dispute", actor, (escrow_id, milestone_id, reason))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer, escrow.seller))
        milestone = self._get_milestone(escrow, milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot raise dispute in escrow status {escrow.status}")
        if milestone.status != "SUBMITTED":
            raise InvalidStateError(f"Cannot raise dispute on milestone in status {milestone.status}")

        now = self._clock()
        if milestone.review_deadline is not None and now >= milestone.review_deadline:
            raise InvalidStateError(
                f"Review window for milestone {milestone_id!r} has expired"
            )

        escrow.status = "DISPUTED"
        escrow.active_dispute = {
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
        """Resolve the active dispute as arbiter and return the updated snapshot dict."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        if not isinstance(outcome, str) or outcome not in _VALID_OUTCOMES:
            raise ValidationError("outcome must be one of 'release', 'refund', or 'split'")
        if outcome in ("release", "refund"):
            if seller_share_bps is not None:
                raise ValidationError(f"seller_share_bps must be None for outcome {outcome!r}")
        else:
            _require_int(seller_share_bps, "seller_share_bps")
            if not (1 <= seller_share_bps <= 9999):
                raise ValidationError("seller_share_bps must be in 1..9999 for outcome 'split'")

        fingerprint: tuple[Any, ...] = (
            "resolve_dispute",
            actor,
            (escrow_id, outcome, seller_share_bps),
        )
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.arbiter,))
        if escrow.status != "DISPUTED" or escrow.active_dispute is None:
            raise InvalidStateError(f"Cannot resolve dispute in escrow status {escrow.status}")

        dispute = escrow.active_dispute
        milestone = escrow.milestone_index[dispute["milestone_id"]]
        now = self._clock()
        raised_at = dispute["raised_at"]

        if outcome == "release":
            released_amount = milestone.amount
            refunded_amount = 0
            milestone.status = "RELEASED"
        elif outcome == "refund":
            released_amount = 0
            refunded_amount = milestone.amount
            milestone.status = "REFUNDED"
        else:
            assert seller_share_bps is not None
            released_amount = (milestone.amount * seller_share_bps) // 10000
            refunded_amount = milestone.amount - released_amount
            milestone.status = "SPLIT"

        milestone.settled_at = now
        milestone.released_amount = released_amount
        milestone.refunded_amount = refunded_amount
        escrow.released_total += released_amount
        escrow.refunded_total += refunded_amount
        escrow.held_balance -= milestone.amount

        escrow.dispute_history.append(
            {
                "milestone_id": dispute["milestone_id"],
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
        escrow.active_dispute = None

        if escrow.all_milestones_terminal():
            escrow.status = "COMPLETED"
            escrow.completed_at = now
        else:
            escrow.status = "ACTIVE"
            pause_seconds = now - raised_at
            for other in escrow.milestones:
                if (
                    other.milestone_id != milestone.milestone_id
                    and other.status == "SUBMITTED"
                    and other.review_deadline is not None
                    and other.review_deadline > raised_at
                ):
                    other.review_deadline += pause_seconds

        return self._record_and_snapshot(escrow, key, fingerprint)

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("cancel_escrow", actor, (escrow_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer,))
        if escrow.status == "CREATED":
            now = self._clock()
            escrow.status = "CANCELLED"
            escrow.cancelled_at = now
            for milestone in escrow.milestones:
                milestone.status = "CANCELLED"
            return self._record_and_snapshot(escrow, key, fingerprint)

        if escrow.status == "ACTIVE":
            if any(m.status != "PENDING" for m in escrow.milestones):
                raise InvalidStateError(
                    "Cannot cancel ACTIVE escrow once any milestone is no longer PENDING"
                )
            now = self._clock()
            escrow.status = "CANCELLED"
            escrow.cancelled_at = now
            for milestone in escrow.milestones:
                milestone.status = "CANCELLED"
                milestone.refunded_amount = milestone.amount
                milestone.settled_at = now
            escrow.refunded_total += escrow.held_balance
            escrow.held_balance = 0
            return self._record_and_snapshot(escrow, key, fingerprint)

        raise InvalidStateError(f"Cannot cancel escrow in status {escrow.status}")

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due review-window auto-releases for one or all escrows."""
        if escrow_id is not None:
            targets = [self._get_escrow(escrow_id)]
        else:
            targets = list(self._escrows.values())

        now = self._clock()
        released: list[dict[str, Any]] = []
        for escrow in targets:
            if escrow.status != "ACTIVE":
                continue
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
            if escrow.all_milestones_terminal():
                escrow.status = "COMPLETED"
                escrow.completed_at = now

        return {"now": now, "released": released}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        return self._get_escrow(escrow_id).to_dict()
