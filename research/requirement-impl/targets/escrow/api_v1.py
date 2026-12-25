"""Public API contract for the Escrow & Milestone Settlement Engine (v1)."""

from __future__ import annotations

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


class EscrowEngine:
    """In-memory milestone escrow engine using integer cents and an injected clock.

    Snapshot dict returned by ``state()`` and mutating methods:
        {
            "escrow_id": str,
            "status": str,  # "CREATED" | "ACTIVE" | "DISPUTED" | "COMPLETED" | "CANCELLED"
            "buyer": str,
            "seller": str,
            "arbiter": str,
            "review_window_seconds": int,
            "total_amount": int,
            "funded_amount": int,
            "released_total": int,
            "refunded_total": int,
            "held_balance": int,
            "created_at": int,
            "funded_at": int | None,
            "completed_at": int | None,
            "cancelled_at": int | None,
            "milestones": [
                {
                    "milestone_id": str,
                    "amount": int,
                    "status": str,  # "PENDING" | "SUBMITTED" | "RELEASED" | "REFUNDED" | "SPLIT" | "CANCELLED"
                    "submitted_at": int | None,
                    "review_deadline": int | None,
                    "settled_at": int | None,
                    "released_amount": int,
                    "refunded_amount": int,
                },
                ...
            ],
            "active_dispute": None | {
                "milestone_id": str,
                "raised_by": str,
                "reason": str,
                "raised_at": int,
            },
            "dispute_history": [
                {
                    "milestone_id": str,
                    "raised_by": str,
                    "reason": str,
                    "raised_at": int,
                    "resolved_at": int,
                    "resolved_by": str,
                    "outcome": str,  # "release" | "refund" | "split"
                    "seller_share_bps": int | None,
                    "released_amount": int,
                    "refunded_amount": int,
                },
                ...
            ],
        }
    """

    def __init__(self, clock: Callable[[], int]) -> None:
        """Initialize the engine with a monotonic integer-second clock callable."""
        raise NotImplementedError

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
        """Create a new escrow in CREATED status and return its snapshot dict.

        Each item in ``milestones`` must be ``{"milestone_id": str, "amount": int}``
        with unique non-empty IDs and strictly positive integer cent amounts.
        ``buyer``, ``seller``, and ``arbiter`` must be distinct non-empty strings.
        ``review_window_seconds`` must be a strictly positive integer.
        """
        raise NotImplementedError

    def fund_escrow(
        self,
        escrow_id: str,
        actor: str,
        amount: int,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Fund a CREATED escrow as buyer with exact total_amount; return snapshot dict."""
        raise NotImplementedError

    def submit_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PENDING milestone as seller on an ACTIVE escrow; return snapshot dict."""
        raise NotImplementedError

    def approve_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Approve a SUBMITTED milestone as buyer, releasing its funds; return snapshot dict."""
        raise NotImplementedError

    def raise_dispute(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute on a SUBMITTED milestone as buyer or seller; return snapshot dict."""
        raise NotImplementedError

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the active dispute as arbiter.

        ``outcome`` is one of ``"release"``, ``"refund"``, or ``"split"``.
        For ``"split"``, ``seller_share_bps`` must be an integer in ``1..9999``.
        For ``"release"`` and ``"refund"``, ``seller_share_bps`` must be ``None``.
        Returns the updated snapshot dict.
        """
        raise NotImplementedError

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        raise NotImplementedError

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due review-window auto-releases for one or all escrows.

        Returns:
            {
                "now": int,
                "released": [
                    {"escrow_id": str, "milestone_id": str, "amount": int},
                    ...
                ],
            }
        """
        raise NotImplementedError

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        raise NotImplementedError
