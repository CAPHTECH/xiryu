"""Public API contract for the Escrow & Milestone Settlement Engine (v2).

Backward-compatible extension of ``api_v1`` adding holdback retention with a
warranty window, partial cancellation of unsubmitted milestones, and arbiter
replacement with a cooling-off period.
"""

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
    """In-memory milestone escrow engine (v2) using integer cents and an injected clock.

    Snapshot dict returned by ``state()`` and mutating methods extends v1 with:
        - ``"status"``: adds ``"WARRANTY"``
        - ``"holdback_bps"``: int (0..5000)
        - ``"warranty_window_seconds"``: int
        - ``"arbiter_cooling_off_seconds"``: int
        - ``"holdback_retained"``: int
        - ``"holdback_released"``: int
        - ``"holdback_refunded"``: int
        - ``"holdback_balance"``: int
        - ``"warranty_ends_at"``: int | None
        - ``"pending_arbiter_change"``: None | {
              "new_arbiter": str,
              "proposed_by": str,
              "proposed_at": int,
              "effective_at": int,
          }
        - ``"arbiter_history"``: [
              {
                  "previous_arbiter": str,
                  "new_arbiter": str,
                  "proposed_by": str,
                  "finalized_by": str,
                  "proposed_at": int,
                  "finalized_at": int,
              },
              ...
          ]
        - Each milestone adds ``"holdback_retained"``: int
        - ``"active_dispute"`` (when not None) adds ``"kind"``: ``"milestone" | "holdback"``
          (``"milestone_id"`` is ``None`` when ``"kind" == "holdback"``)
        - Each ``"dispute_history"`` item adds ``"kind"``: ``"milestone" | "holdback"``
          and ``"holdback_retained"``: int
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
        holdback_bps: int = 0,
        warranty_window_seconds: int = 0,
        arbiter_cooling_off_seconds: int = 3600,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a new escrow in CREATED status and return its snapshot dict.

        ``holdback_bps`` must be an integer in ``0..5000``.
        When ``holdback_bps > 0``, ``warranty_window_seconds`` must be ``> 0``;
        when ``holdback_bps == 0``, ``warranty_window_seconds`` must be ``0``.
        ``arbiter_cooling_off_seconds`` must be a strictly positive integer.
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
        """Approve a SUBMITTED milestone as buyer, applying holdback retention; return snapshot dict."""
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

    def raise_holdback_dispute(
        self,
        escrow_id: str,
        actor: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Raise a dispute against retained holdback during WARRANTY; return snapshot dict."""
        raise NotImplementedError

    def resolve_dispute(
        self,
        escrow_id: str,
        actor: str,
        outcome: str,
        seller_share_bps: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the active milestone or holdback dispute as arbiter; return snapshot dict."""
        raise NotImplementedError

    def release_holdback(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Release all remaining retained holdback early as buyer during WARRANTY; return snapshot dict."""
        raise NotImplementedError

    def cancel_milestone(
        self,
        escrow_id: str,
        actor: str,
        milestone_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a single PENDING milestone as buyer on an ACTIVE escrow; return snapshot dict."""
        raise NotImplementedError

    def cancel_escrow(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an escrow as buyer and return its snapshot dict."""
        raise NotImplementedError

    def propose_arbiter(
        self,
        escrow_id: str,
        actor: str,
        new_arbiter: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Propose a replacement arbiter, starting the cooling-off period; return snapshot dict."""
        raise NotImplementedError

    def cancel_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Withdraw or reject the pending arbiter replacement proposal; return snapshot dict."""
        raise NotImplementedError

    def finalize_arbiter_change(
        self,
        escrow_id: str,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Apply the pending arbiter replacement once its cooling-off period has elapsed."""
        raise NotImplementedError

    def tick(self, escrow_id: str | None = None) -> dict[str, Any]:
        """Process due milestone review-window and warranty holdback auto-releases.

        Returns:
            {
                "now": int,
                "released": [
                    {
                        "escrow_id": str,
                        "milestone_id": str,
                        "amount": int,
                        "holdback_retained": int,
                    },
                    ...
                ],
                "holdback_releases": [
                    {"escrow_id": str, "amount": int},
                    ...
                ],
            }
        """
        raise NotImplementedError

    def state(self, escrow_id: str) -> dict[str, Any]:
        """Return a deep-copied snapshot dict for ``escrow_id``."""
        raise NotImplementedError
