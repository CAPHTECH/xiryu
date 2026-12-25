"""In-memory Escrow & Milestone Settlement Engine (v2)."""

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
_ARBITER_CHANGE_ALLOWED_STATUSES = frozenset({"CREATED", "ACTIVE", "WARRANTY"})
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
    holdback_retained: int = 0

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
            "holdback_retained": self.holdback_retained,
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
    holdback_bps: int
    warranty_window_seconds: int
    arbiter_cooling_off_seconds: int
    total_amount: int
    created_at: int
    milestones: list[_Milestone]
    status: str = "CREATED"
    funded_amount: int = 0
    released_total: int = 0
    refunded_total: int = 0
    held_balance: int = 0
    holdback_retained: int = 0
    holdback_released: int = 0
    holdback_refunded: int = 0
    holdback_balance: int = 0
    funded_at: int | None = None
    warranty_ends_at: int | None = None
    completed_at: int | None = None
    cancelled_at: int | None = None
    active_dispute: dict[str, Any] | None = None
    dispute_history: list[dict[str, Any]] = field(default_factory=list)
    pending_arbiter_change: dict[str, Any] | None = None
    arbiter_history: list[dict[str, Any]] = field(default_factory=list)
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
            "holdback_bps": self.holdback_bps,
            "warranty_window_seconds": self.warranty_window_seconds,
            "arbiter_cooling_off_seconds": self.arbiter_cooling_off_seconds,
            "total_amount": self.total_amount,
            "funded_amount": self.funded_amount,
            "released_total": self.released_total,
            "refunded_total": self.refunded_total,
            "held_balance": self.held_balance,
            "holdback_retained": self.holdback_retained,
            "holdback_released": self.holdback_released,
            "holdback_refunded": self.holdback_refunded,
            "holdback_balance": self.holdback_balance,
            "created_at": self.created_at,
            "funded_at": self.funded_at,
            "warranty_ends_at": self.warranty_ends_at,
            "completed_at": self.completed_at,
            "cancelled_at": self.cancelled_at,
            "milestones": [m.to_dict() for m in self.milestones],
            "active_dispute": (
                None if self.active_dispute is None else dict(self.active_dispute)
            ),
            "dispute_history": [dict(entry) for entry in self.dispute_history],
            "pending_arbiter_change": (
                None
                if self.pending_arbiter_change is None
                else dict(self.pending_arbiter_change)
            ),
            "arbiter_history": [dict(entry) for entry in self.arbiter_history],
        }


class EscrowEngine:
    """In-memory milestone escrow engine (v2) using integer cents and an injected clock."""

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

    def _apply_milestone_release(
        self,
        escrow: _Escrow,
        milestone: _Milestone,
        now: int,
    ) -> tuple[int, int]:
        retained = (milestone.amount * escrow.holdback_bps) // 10_000
        net = milestone.amount - retained
        milestone.status = "RELEASED"
        milestone.settled_at = now
        milestone.released_amount = net
        milestone.holdback_retained = retained
        escrow.released_total += net
        escrow.holdback_retained += retained
        escrow.holdback_balance += retained
        escrow.held_balance -= net
        return net, retained

    def _finalize_if_all_settled(
        self,
        escrow: _Escrow,
        now: int,
        *,
        from_cancel_milestone: bool = False,
    ) -> None:
        if not escrow.all_milestones_terminal():
            return
        if (
            from_cancel_milestone
            and all(m.status == "CANCELLED" for m in escrow.milestones)
            and escrow.released_total == 0
            and escrow.holdback_balance == 0
        ):
            escrow.status = "CANCELLED"
            escrow.cancelled_at = now
        elif escrow.holdback_balance > 0:
            escrow.status = "WARRANTY"
            escrow.warranty_ends_at = now + escrow.warranty_window_seconds
        else:
            escrow.status = "COMPLETED"
            escrow.completed_at = now

    def _release_full_holdback(self, escrow: _Escrow, now: int) -> int:
        amount = escrow.holdback_balance
        escrow.holdback_released += amount
        escrow.released_total += amount
        escrow.held_balance -= amount
        escrow.holdback_balance = 0
        escrow.completed_at = now
        escrow.status = "COMPLETED"
        return amount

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

        _require_int(holdback_bps, "holdback_bps")
        if not (0 <= holdback_bps <= 5000):
            raise ValidationError("holdback_bps must be in 0..5000")

        _require_int(warranty_window_seconds, "warranty_window_seconds")
        if holdback_bps > 0 and warranty_window_seconds <= 0:
            raise ValidationError("warranty_window_seconds must be > 0 when holdback_bps > 0")
        if holdback_bps == 0 and warranty_window_seconds != 0:
            raise ValidationError("warranty_window_seconds must be 0 when holdback_bps == 0")

        _require_int(arbiter_cooling_off_seconds, "arbiter_cooling_off_seconds")
        if arbiter_cooling_off_seconds <= 0:
            raise ValidationError("arbiter_cooling_off_seconds must be strictly positive")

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
            (
                escrow_id,
                buyer,
                seller,
                arbiter,
                tuple(parsed_milestones),
                review_window_seconds,
                holdback_bps,
                warranty_window_seconds,
                arbiter_cooling_off_seconds,
            ),
        )

        existing = self._escrows.get(escrow_id)
        if existing is not None:
            replay = self._check_idempotency(existing, key, fingerprint)
            if replay is not None:
                return replay
            raise ConflictError(f"Escrow {escrow_id!r} already exists")

        now = self._clock()
        milestone_objs = [
            _Milestone(milestone_id=m_id, amount=m_amount) for m_id, m_amount in parsed_milestones
        ]
        total_amount = sum(m_amount for _, m_amount in parsed_milestones)
        escrow = _Escrow(
            escrow_id=escrow_id,
            buyer=buyer,
            seller=seller,
            arbiter=arbiter,
            review_window_seconds=review_window_seconds,
            holdback_bps=holdback_bps,
            warranty_window_seconds=warranty_window_seconds,
            arbiter_cooling_off_seconds=arbiter_cooling_off_seconds,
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
        """Approve a SUBMITTED milestone as buyer, applying holdback retention."""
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
        self._apply_milestone_release(escrow, milestone, now)
        self._finalize_if_all_settled(escrow, now)
        return self._record_and_snapshot(escrow, key, fingerprint)

    def raise_dispute(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute on a SUBMITTED milestone as buyer or seller."""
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
            raise InvalidStateError(f"Review window for milestone {milestone_id!r} has expired")

        escrow.status = "DISPUTED"
        escrow.active_dispute = {
            "kind": "milestone",
            "milestone_id": milestone_id,
            "raised_by": actor,
            "reason": reason,
            "raised_at": now,
        }
        return self._record_and_snapshot(escrow, key, fingerprint)

    def raise_holdback_dispute(
        self,
        escrow_id: str,
        actor: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute against retained holdback during WARRANTY."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(reason, "reason")
        fingerprint: tuple[Any, ...] = ("raise_holdback_dispute", actor, (escrow_id, reason))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer, escrow.seller))
        if escrow.status != "WARRANTY":
            raise InvalidStateError(f"Cannot raise holdback dispute in escrow status {escrow.status}")

        now = self._clock()
        if escrow.warranty_ends_at is not None and now >= escrow.warranty_ends_at:
            raise InvalidStateError("Warranty window has expired")

        escrow.status = "DISPUTED"
        escrow.active_dispute = {
            "kind": "holdback",
            "milestone_id": None,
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
        """Resolve the active milestone or holdback dispute as arbiter."""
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
        now = self._clock()
        raised_at = dispute["raised_at"]
        kind = dispute["kind"]

        if kind == "holdback":
            hb = escrow.holdback_balance
            if outcome == "release":
                released_amount = hb
                refunded_amount = 0
            elif outcome == "refund":
                released_amount = 0
                refunded_amount = hb
            else:
                assert seller_share_bps is not None
                released_amount = (hb * seller_share_bps) // 10_000
                refunded_amount = hb - released_amount
            retained = 0

            escrow.holdback_released += released_amount
            escrow.holdback_refunded += refunded_amount
            escrow.holdback_balance -= hb
            escrow.released_total += released_amount
            escrow.refunded_total += refunded_amount
            escrow.held_balance -= hb

            escrow.dispute_history.append(
                {
                    "kind": "holdback",
                    "milestone_id": None,
                    "raised_by": dispute["raised_by"],
                    "reason": dispute["reason"],
                    "raised_at": raised_at,
                    "resolved_at": now,
                    "resolved_by": actor,
                    "outcome": outcome,
                    "seller_share_bps": seller_share_bps,
                    "released_amount": released_amount,
                    "refunded_amount": refunded_amount,
                    "holdback_retained": retained,
                }
            )
            escrow.active_dispute = None
            escrow.status = "COMPLETED"
            escrow.completed_at = now
            return self._record_and_snapshot(escrow, key, fingerprint)

        milestone = escrow.milestone_index[dispute["milestone_id"]]
        if outcome == "release":
            seller_gross = milestone.amount
            refunded_amount = 0
            milestone.status = "RELEASED"
        elif outcome == "refund":
            seller_gross = 0
            refunded_amount = milestone.amount
            milestone.status = "REFUNDED"
        else:
            assert seller_share_bps is not None
            seller_gross = (milestone.amount * seller_share_bps) // 10_000
            refunded_amount = milestone.amount - seller_gross
            milestone.status = "SPLIT"

        retained = (seller_gross * escrow.holdback_bps) // 10_000
        released_amount = seller_gross - retained

        milestone.settled_at = now
        milestone.released_amount = released_amount
        milestone.refunded_amount = refunded_amount
        milestone.holdback_retained = retained
        escrow.released_total += released_amount
        escrow.refunded_total += refunded_amount
        escrow.holdback_retained += retained
        escrow.holdback_balance += retained
        escrow.held_balance -= released_amount + refunded_amount

        escrow.dispute_history.append(
            {
                "kind": "milestone",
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
                "holdback_retained": retained,
            }
        )
        escrow.active_dispute = None

        if escrow.all_milestones_terminal():
            self._finalize_if_all_settled(escrow, now)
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

    def release_holdback(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Release all remaining retained holdback early as buyer during WARRANTY."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("release_holdback", actor, (escrow_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer,))
        if escrow.status != "WARRANTY":
            raise InvalidStateError(f"Cannot release holdback in escrow status {escrow.status}")

        now = self._clock()
        self._release_full_holdback(escrow, now)
        return self._record_and_snapshot(escrow, key, fingerprint)

    def cancel_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a single PENDING milestone as buyer on an ACTIVE escrow."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("cancel_milestone", actor, (escrow_id, milestone_id))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer,))
        milestone = self._get_milestone(escrow, milestone_id)
        if escrow.status != "ACTIVE":
            raise InvalidStateError(f"Cannot cancel milestone in escrow status {escrow.status}")
        if milestone.status != "PENDING":
            raise InvalidStateError(f"Cannot cancel milestone in status {milestone.status}")

        now = self._clock()
        milestone.status = "CANCELLED"
        milestone.settled_at = now
        milestone.refunded_amount = milestone.amount
        escrow.refunded_total += milestone.amount
        escrow.held_balance -= milestone.amount
        self._finalize_if_all_settled(escrow, now, from_cancel_milestone=True)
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

    def propose_arbiter(
        self,
        escrow_id: str,
        actor: str,
        new_arbiter: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Propose a replacement arbiter, starting the cooling-off period."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        _require_non_empty_str(new_arbiter, "new_arbiter")
        fingerprint: tuple[Any, ...] = ("propose_arbiter", actor, (escrow_id, new_arbiter))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer, escrow.seller))
        if new_arbiter in (escrow.buyer, escrow.seller, escrow.arbiter):
            raise ValidationError("new_arbiter must be distinct from buyer, seller, and arbiter")
        if escrow.status not in _ARBITER_CHANGE_ALLOWED_STATUSES:
            raise InvalidStateError(f"Cannot propose arbiter in escrow status {escrow.status}")
        if escrow.pending_arbiter_change is not None:
            raise ConflictError("An arbiter replacement proposal is already pending")

        now = self._clock()
        escrow.pending_arbiter_change = {
            "new_arbiter": new_arbiter,
            "proposed_by": actor,
            "proposed_at": now,
            "effective_at": now + escrow.arbiter_cooling_off_seconds,
        }
        return self._record_and_snapshot(escrow, key, fingerprint)

    def cancel_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Withdraw or reject the pending arbiter replacement proposal."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("cancel_arbiter_change", actor, (escrow_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer, escrow.seller))
        if escrow.status not in _ARBITER_CHANGE_ALLOWED_STATUSES:
            raise InvalidStateError(
                f"Cannot cancel arbiter change in escrow status {escrow.status}"
            )
        if escrow.pending_arbiter_change is None:
            raise InvalidStateError("No arbiter replacement proposal is pending")

        self._clock()
        escrow.pending_arbiter_change = None
        return self._record_and_snapshot(escrow, key, fingerprint)

    def finalize_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Apply the pending arbiter replacement once its cooling-off period has elapsed."""
        key = _validate_idempotency_key(idempotency_key)
        escrow = self._get_escrow(escrow_id)
        fingerprint: tuple[Any, ...] = ("finalize_arbiter_change", actor, (escrow_id,))
        replay = self._check_idempotency(escrow, key, fingerprint)
        if replay is not None:
            return replay

        self._require_actor(actor, (escrow.buyer, escrow.seller))
        if escrow.status not in _ARBITER_CHANGE_ALLOWED_STATUSES:
            raise InvalidStateError(
                f"Cannot finalize arbiter change in escrow status {escrow.status}"
            )
        pending = escrow.pending_arbiter_change
        if pending is None:
            raise InvalidStateError("No arbiter replacement proposal is pending")

        expected_finalizer = (
            escrow.seller if pending["proposed_by"] == escrow.buyer else escrow.buyer
        )
        if actor != expected_finalizer:
            raise AuthorizationError(
                "Counterparty confirmation is required to finalize arbiter change"
            )

        now = self._clock()
        if now < pending["effective_at"]:
            raise InvalidStateError("Arbiter cooling-off period has not elapsed")

        previous_arbiter = escrow.arbiter
        escrow.arbiter = pending["new_arbiter"]
        escrow.pending_arbiter_change = None
        escrow.arbiter_history.append(
            {
                "previous_arbiter": previous_arbiter,
                "new_arbiter": escrow.arbiter,
                "proposed_by": pending["proposed_by"],
                "finalized_by": actor,
                "proposed_at": pending["proposed_at"],
                "finalized_at": now,
            }
        )
        return self._record_and_snapshot(escrow, key, fingerprint)

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due milestone review-window and warranty holdback auto-releases."""
        if escrow_id is not None:
            targets = [self._get_escrow(escrow_id)]
        else:
            targets = list(self._escrows.values())

        now = self._clock()
        released: list[dict[str, Any]] = []
        holdback_releases: list[dict[str, Any]] = []
        for escrow in targets:
            if escrow.status == "ACTIVE":
                for milestone in escrow.milestones:
                    if (
                        milestone.status == "SUBMITTED"
                        and milestone.review_deadline is not None
                        and now >= milestone.review_deadline
                    ):
                        net, retained = self._apply_milestone_release(escrow, milestone, now)
                        released.append(
                            {
                                "escrow_id": escrow.escrow_id,
                                "milestone_id": milestone.milestone_id,
                                "amount": net,
                                "holdback_retained": retained,
                            }
                        )
                self._finalize_if_all_settled(escrow, now)
            elif escrow.status == "WARRANTY":
                if escrow.warranty_ends_at is not None and now >= escrow.warranty_ends_at:
                    amount = self._release_full_holdback(escrow, now)
                    holdback_releases.append(
                        {"escrow_id": escrow.escrow_id, "amount": amount}
                    )

        return {"now": now, "released": released, "holdback_releases": holdback_releases}

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        return self._get_escrow(escrow_id).to_dict()
