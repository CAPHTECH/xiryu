# Escrow & Milestone Settlement Engine — Change Request (v2)

This change request extends `SPEC_v1.md` backward-compatibly with three capabilities requested for production contracts:

1. Holdback retention released after a post-completion warranty window.
2. Partial cancellation of unsubmitted milestones.
3. Arbiter replacement protected by a cooling-off period.

All existing v1 invariants (integer-cent accounting, monotonic clock injection, authorization checks, dispute freeze behavior, and deterministic `tick()` ordering) continue to govern the engine unless explicitly extended below.

## C1. Holdback Retention and Warranty Window

To protect buyers against issues discovered after individual milestones are accepted, an escrow may retain a configurable percentage of seller payouts until a final warranty window expires.

- **C1.1** `create_escrow` accepts optional parameters `holdback_bps: int = 0` and `warranty_window_seconds: int = 0`. `holdback_bps` must be an integer in `0..5000` (booleans and floats raise `ValidationError`). When `holdback_bps > 0`, `warranty_window_seconds` must be strictly positive (`> 0`). When `holdback_bps == 0`, `warranty_window_seconds` must be `0`. Any violation raises `ValidationError`.
- **C1.2** When `approve_milestone` or `tick()` releases a milestone of `amount`, the retained portion is computed in integer cents as `retained = (amount * holdback_bps) // 10_000`, and the immediate net payout to the seller is `amount - retained`. The milestone records `released_amount = amount - retained` and `holdback_retained = retained`. On the escrow, `released_total` increases by `amount - retained`, `holdback_retained` and `holdback_balance` increase by `retained`, and `held_balance` decreases only by `amount - retained` so retained holdback remains part of `held_balance`. Each milestone entry returned by `tick()["released"]` reports `amount` as the net payout and adds `holdback_retained`.
- **C1.3** Whenever all milestones have reached `RELEASED`, `REFUNDED`, or `SPLIT`, the engine inspects `holdback_balance = holdback_retained - holdback_released - holdback_refunded`. If `holdback_balance > 0`, the escrow enters `WARRANTY` status and records `warranty_ends_at = now + warranty_window_seconds` instead of `COMPLETED`. If `holdback_balance == 0`, the escrow transitions directly to `COMPLETED` and records `completed_at = now`.
- **C1.4** During `WARRANTY` status, the following actions apply:
  - `release_holdback` may be called only by `buyer` (`AuthorizationError` otherwise; `InvalidStateError` outside `WARRANTY`). It releases the entire `holdback_balance` to the seller, increments `holdback_released` and `released_total`, sets `held_balance` and `holdback_balance` to `0`, records `completed_at = now`, and transitions the escrow to `COMPLETED`.
  - `raise_holdback_dispute` may be called by `buyer` or `seller` (`AuthorizationError` otherwise; `InvalidStateError` outside `WARRANTY`) with a non-empty `reason` (`ValidationError` if empty or invalid) while `clock() < warranty_ends_at`. Calls at or after `warranty_ends_at` raise `InvalidStateError` without mutating state, leaving the holdback for `tick()` to auto-release. Accepting the dispute sets `status = "DISPUTED"` with `active_dispute["kind"] = "holdback"` and `active_dispute["milestone_id"] = None`.
  - `tick()` skips `WARRANTY` escrows before `warranty_ends_at`, and when `clock() >= warranty_ends_at` auto-releases the entire `holdback_balance` to the seller, appends `{"escrow_id": ..., "amount": ...}` to `holdback_releases`, sets `completed_at = now`, and transitions the escrow to `COMPLETED`.
  - `resolve_dispute` on an active holdback dispute settles `holdback_balance` directly (applying no additional holdback retention; `"split"` uses integer cents summing to `holdback_balance` under the same rule as `R4.3`), updates `holdback_released` / `holdback_refunded` and `released_total` / `refunded_total`, records `kind = "holdback"` in `dispute_history`, clears `active_dispute`, and transitions the escrow to `COMPLETED`.

## C2. Partial Cancellation of Unsubmitted Milestones

Buyers may trim remaining contract scope by cancelling individual milestones that the seller has not yet submitted.

- **C2.1** `cancel_milestone(escrow_id, actor, milestone_id, idempotency_key=None)` may be called only by `buyer` (`AuthorizationError` otherwise). The escrow must be `ACTIVE` and the target milestone must be `PENDING`; calling it in any other escrow status or against a `SUBMITTED`, `RELEASED`, `REFUNDED`, `SPLIT`, or `CANCELLED` milestone raises `InvalidStateError`. An unknown `escrow_id` or `milestone_id` raises `NotFoundError`.
- **C2.2** Eligibility depends solely on the escrow being `ACTIVE` and the target milestone being `PENDING`, so cancelling an unsubmitted milestone is permitted even when other milestones are `SUBMITTED` or already settled. Cancelling marks the target milestone `CANCELLED`, sets `settled_at = now` and `refunded_amount = amount`, increments `refunded_total` by `amount`, and decrements `held_balance` by `amount`.
- **C2.3** If `cancel_milestone` leaves every milestone in `CANCELLED` status with `released_total == 0` and `holdback_balance == 0`, the escrow transitions to `CANCELLED` and records `cancelled_at = now`.

## C3. Arbiter Replacement with Cooling-Off Period

To prevent lock-in if a designated arbiter becomes unavailable, the buyer and seller may replace the arbiter after a cooling-off period.

- **C3.1** `create_escrow` accepts an optional `arbiter_cooling_off_seconds: int = 3600`, which must be a strictly positive integer (`ValidationError` otherwise). On a non-terminal escrow, `buyer` or `seller` (`AuthorizationError` for `arbiter` or any other actor) may call `propose_arbiter` with a non-empty `new_arbiter` distinct from `buyer`, `seller`, and the current `arbiter` (`ValidationError` otherwise). Only one replacement proposal may be pending at a time (`ConflictError` if a proposal is already pending). Proposing sets `pending_arbiter_change = {"new_arbiter": new_arbiter, "proposed_by": actor, "proposed_at": now, "effective_at": now + arbiter_cooling_off_seconds}`.
- **C3.2** While a proposal is pending, either `buyer` or `seller` (`AuthorizationError` otherwise) may call `cancel_arbiter_change` to withdraw or reject it, resetting `pending_arbiter_change` to `None`. Calling `cancel_arbiter_change` when no proposal is pending raises `InvalidStateError`.
- **C3.3** Once `clock() >= effective_at`, calling `finalize_arbiter_change` replaces `arbiter` with `pending_arbiter_change["new_arbiter"]`, clears `pending_arbiter_change` to `None`, and appends `{"previous_arbiter": ..., "new_arbiter": ..., "proposed_by": ..., "finalized_by": actor, "proposed_at": ..., "finalized_at": now}` to `arbiter_history`. Calling `finalize_arbiter_change` when no proposal is pending or before `effective_at` raises `InvalidStateError`. `tick()` never auto-finalizes arbiter proposals.
- **C3.4** After finalization, the previous arbiter loses authorization for `resolve_dispute` (`AuthorizationError`), and only the new `arbiter` may resolve subsequent disputes. Multiple sequential replacements are supported over an escrow's lifetime.

## C4. Compatibility, Idempotency, and Query Surface

- **C4.1** Existing v1 callers omitting the new `create_escrow` parameters receive `holdback_bps=0`, `warranty_window_seconds=0`, and `arbiter_cooling_off_seconds=3600`. When `holdback_bps == 0`, milestone settlement pays out in full and transitions straight to `COMPLETED` without entering `WARRANTY`.
- **C4.2** Every new mutating method (`cancel_milestone`, `release_holdback`, `raise_holdback_dispute`, `propose_arbiter`, `cancel_arbiter_change`, `finalize_arbiter_change`) accepts `idempotency_key: str | None = None` and participates in the escrow's per-escrow idempotency handling defined in `S6`. Terminal statuses (`COMPLETED` and `CANCELLED`) reject all new mutating calls with `InvalidStateError`, except idempotent replays.
- **C4.3** `state()` and `tick()` expose the extended schemas documented in `api_v2.py`. At every step, `released_total + refunded_total + held_balance == funded_amount` and `0 <= holdback_balance <= held_balance` hold.

### Extended Snapshot Fields

- Escrow fields added: `holdback_bps`, `warranty_window_seconds`, `arbiter_cooling_off_seconds`, `holdback_retained`, `holdback_released`, `holdback_refunded`, `holdback_balance`, `warranty_ends_at`, `pending_arbiter_change`, `arbiter_history`.
- Milestone field added: `holdback_retained`.
- Dispute record fields added: `kind` (`"milestone"` or `"holdback"`; `milestone_id` is `None` for `"holdback"`), plus `holdback_retained` on `dispute_history` entries.
- `tick()` return dict adds `holdback_releases` (list of `{"escrow_id": str, "amount": int}`) and adds `holdback_retained` to each item in `released`.

### Migration and Compatibility Notes

- New `create_escrow` parameters appear after `review_window_seconds` and default to `holdback_bps=0`, `warranty_window_seconds=0`, and `arbiter_cooling_off_seconds=3600`.
- Escrows created without holdback always emit `holdback_retained: 0` on release entries and never enter `WARRANTY`.
- Callers inspecting `tick()` receive `holdback_releases: []` when no `WARRANTY` window expires during the tick.
- `state()` and mutating methods continue to return deep-copied snapshot dicts matching `api_v2.py`.
- Existing exception hierarchy (`EscrowError`, `ValidationError`, `AuthorizationError`, `NotFoundError`, `ConflictError`, `InvalidStateError`) is unchanged.
- Error precedence from `R6.7` applies identically to all new methods, and failed calls never occupy an `idempotency_key`.
