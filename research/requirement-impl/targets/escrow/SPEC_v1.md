# Escrow & Milestone Settlement Engine Specification (v1)

## S1. Scope, Actors, and Monetary Model

The Escrow & Milestone Settlement Engine coordinates milestone-based settlement between a buyer and a seller under the oversight of a designated arbiter.
The service runs in-memory with a deterministic injected clock so that settlement timing, review-window expiration, and payout auditing remain reproducible across callers.

- **R1.1** Every escrow binds three distinct, non-empty string actor identifiers at creation time: `buyer`, `seller`, and `arbiter`.
  Actor matching is exact and case-sensitive.
  Any call made by an unknown identifier or an actor not authorized for the operation raises `AuthorizationError`.
- **R1.2** Time is provided via an injected `clock` callable returning monotonic integer seconds.
  Each mutating method and each `tick()` call reads `clock()` once at entry and applies that single timestamp to all records and transitions produced by the call.
- **R1.3** All monetary values are represented in integer minor units (cents).
  Durations (`review_window_seconds`) and split ratios (`seller_share_bps`) are integers.
  Floating-point values and Python `bool` instances are rejected with `ValidationError` wherever an integer parameter is required.
- **R1.4** Each escrow contains a non-empty ordered list of milestone definitions of the form `{"milestone_id": str, "amount": int}`.
  Milestone identifiers must be non-empty and unique within the escrow (`ConflictError` on duplicate `milestone_id`, `ValidationError` on malformed items or missing keys).
  Each milestone `amount` must be strictly positive (`> 0`).
  The escrow's `total_amount` equals the sum of all milestone amounts.
- **R1.5** `create_escrow` requires a non-empty `escrow_id` and a strictly positive `review_window_seconds`.
  Creating an escrow whose `escrow_id` already exists raises `ConflictError`, unless the request is an exact idempotent replay (see S6).
- **R1.6** Every escrow satisfies the fund conservation invariant at all times:
  `released_total + refunded_total + held_balance == funded_amount`.
  Prior to funding, `funded_amount` is `0`. Once funded, `funded_amount` equals `total_amount`.
  In every terminal status (`COMPLETED` or `CANCELLED`), `held_balance` equals `0`.

### Role Matrix

| Operation | Authorized Actor(s) |
| --- | --- |
| `fund_escrow` | `buyer` |
| `submit_milestone` | `seller` |
| `approve_milestone` | `buyer` |
| `raise_dispute` | `buyer`, `seller` |
| `resolve_dispute` | `arbiter` |
| `cancel_escrow` | `buyer` |

## S2. Escrow Creation, Funding, and Lifecycle States

An escrow follows a single top-level lifecycle status alongside independent statuses for each milestone.
Every mutation atomically validates preconditions before altering in-memory state; rejected calls produce zero side effects.

- **R2.1** Top-level escrow statuses are `CREATED`, `ACTIVE`, `DISPUTED`, `COMPLETED`, and `CANCELLED`.
  Both `COMPLETED` and `CANCELLED` are terminal states.
  Once an escrow reaches a terminal state, all subsequent mutating calls raise `InvalidStateError` (except idempotent replays covered in S6).
- **R2.2** Newly created escrows start in `CREATED` status with `created_at = now`, `funded_at = None`, `completed_at = None`, `cancelled_at = None`, `funded_amount = 0`, `released_total = 0`, `refunded_total = 0`, `held_balance = 0`, `active_dispute = None`, and `dispute_history = []`.
  Every milestone starts in `PENDING` status with `submitted_at = None`, `review_deadline = None`, `settled_at = None`, `released_amount = 0`, and `refunded_amount = 0`.
- **R2.3** `fund_escrow` may be called only by `buyer` while the escrow is `CREATED`.
  Passing any `amount` other than `total_amount` (including partial or excess deposits) raises `ValidationError`.
  Funding sets `funded_amount = total_amount`, `held_balance = total_amount`, `funded_at = now`, and transitions the escrow to `ACTIVE`.
- **R2.4** Individual milestone statuses are `PENDING`, `SUBMITTED`, `RELEASED`, `REFUNDED`, `SPLIT`, and `CANCELLED`.
  The terminal milestone statuses are `RELEASED`, `REFUNDED`, `SPLIT`, and `CANCELLED`.
  Whenever an operation leaves all milestones in terminal statuses (outside `cancel_escrow`), the escrow transitions to `COMPLETED` and records `completed_at = now`.
- **R2.5** `state(escrow_id)` returns a deep-copied snapshot dict matching the schema in `api_v1.py`.
  Mutating any dict or list returned by `state()` or by a mutating method must not affect internal engine state.
  Referencing an unknown `escrow_id` or `milestone_id` raises `NotFoundError`.

### Escrow Status Summary

| Status | Meaning | Terminal |
| --- | --- | --- |
| `CREATED` | Escrow registered, awaiting exact deposit from `buyer` | No |
| `ACTIVE` | Funded and open for milestone progression | No |
| `DISPUTED` | Active dispute awaiting `arbiter` ruling | No |
| `COMPLETED` | All milestones settled; `held_balance == 0` | Yes |
| `CANCELLED` | Closed by `buyer`; remaining deposit returned | Yes |

## S3. Milestone Submission, Approval, and Auto-Release

Work progresses independently per milestone while the escrow is `ACTIVE`.
The buyer review window protects sellers from indefinite silence by allowing automatic settlement through `tick()`.

- **R3.1** `submit_milestone` may be called only by `seller` while the escrow is `ACTIVE` and the target milestone is `PENDING`.
  Submission transitions the milestone to `SUBMITTED`, sets `submitted_at = now`, and sets `review_deadline = now + review_window_seconds`.
- **R3.2** A `SUBMITTED` milestone stays under buyer review until approved, disputed, or automatically released.
  Once `clock() >= review_deadline`, the milestone is eligible for automatic release to the seller.
  Calling `tick(escrow_id=None)` inspects all `ACTIVE` escrows (or only the specified `escrow_id`, raising `NotFoundError` if unknown), releases each eligible `SUBMITTED` milestone to the seller, records `settled_at = now` and `released_amount = amount`, updates `released_total` and `held_balance`, and returns `{"now": now, "released": [{"escrow_id": ..., "milestone_id": ..., "amount": ...}, ...]}`.
- **R3.3** `approve_milestone` may be called only by `buyer` while the escrow is `ACTIVE` and the target milestone is `SUBMITTED`.
  Approval immediately transitions the milestone to `RELEASED`, sets `released_amount = amount` and `settled_at = now`, increments `released_total` by `amount`, and decrements `held_balance` by `amount`.
- **R3.4** Attempting to submit a milestone whose status is not `PENDING` or to approve a milestone whose status is not `SUBMITTED` raises `InvalidStateError`.
  Operations targeting milestones in `CREATED`, `COMPLETED`, or `CANCELLED` escrows likewise raise `InvalidStateError`.
- **R3.5** Because milestones settle independently, approving or auto-releasing one milestone leaves all other `PENDING` or `SUBMITTED` milestones unaffected and keeps the escrow in `ACTIVE` until the final milestone reaches a terminal status.

## S4. Disputes and Arbiter Rulings

When the buyer and seller disagree on submitted work, either party may escalate to the escrow's arbiter to halt settlement and obtain a binding ruling.

- **R4.1** While an escrow is `ACTIVE`, `buyer` or `seller` may call `raise_dispute` on a `SUBMITTED` milestone with a non-empty `reason` string (`ValidationError` if `reason` is not a `str` or is empty/whitespace-only).
  Calling `raise_dispute` when the target milestone is `PENDING`, `RELEASED`, `REFUNDED`, `SPLIT`, or `CANCELLED` raises `InvalidStateError`.
- **R4.2** Raising a dispute transitions the escrow from `ACTIVE` to `DISPUTED`, records `active_dispute = {"milestone_id": milestone_id, "raised_by": actor, "reason": reason, "raised_at": now}`, and freezes all payouts on the escrow until the arbiter rules.
  While the escrow is `DISPUTED`, `tick()` skips it without releasing any milestone, and `approve_milestone` and `cancel_escrow` raise `InvalidStateError`.
- **R4.3** `resolve_dispute` may be called only by `arbiter` while the escrow is `DISPUTED` (`InvalidStateError` otherwise).
  The `outcome` parameter must be one of `"release"`, `"refund"`, or `"split"` (`ValidationError` otherwise):
  - `"release"`: `seller_share_bps` must be `None` (`ValidationError` otherwise). Transitions the disputed milestone to `RELEASED`, sets `released_amount = amount` and `refunded_amount = 0`, and credits `released_total`.
  - `"refund"`: `seller_share_bps` must be `None` (`ValidationError` otherwise). Transitions the disputed milestone to `REFUNDED`, sets `released_amount = 0` and `refunded_amount = amount`, and credits `refunded_total`.
  - `"split"`: `seller_share_bps` must be an integer in `1..9999` inclusive (`ValidationError` otherwise). Transitions the disputed milestone to `SPLIT` and partitions `amount` into integer cent payouts `released_amount` and `refunded_amount` such that `released_amount + refunded_amount == amount`.
- **R4.4** Resolving a dispute sets `settled_at = now` on the disputed milestone, clears `active_dispute` to `None`, appends the full ruling record (including `resolved_at`, `resolved_by`, `outcome`, `seller_share_bps`, `released_amount`, and `refunded_amount`) to `dispute_history`, updates escrow totals, and transitions the escrow to `COMPLETED` if all milestones are terminal or back to `ACTIVE` otherwise.

## S5. Buyer Cancellation

The buyer may cancel an escrow prior to completion in order to close out the agreement and reclaim deposited funds.

- **R5.1** `cancel_escrow` may be called only by `buyer` (`AuthorizationError` otherwise) while the escrow is in `CREATED` or `ACTIVE` status and not under dispute.
  Calling `cancel_escrow` on a `DISPUTED`, `COMPLETED`, or `CANCELLED` escrow raises `InvalidStateError`.
- **R5.2** Cancelling transitions the escrow to `CANCELLED`, records `cancelled_at = now`, and marks remaining open milestones as `CANCELLED`.
- **R5.3** On a `CREATED` escrow, no funds have been deposited, so `funded_amount`, `refunded_total`, `held_balance`, and each milestone's `refunded_amount` remain `0`.
  On an `ACTIVE` escrow, the remaining `held_balance` is refunded to the buyer, bringing `held_balance` to `0`, incrementing `refunded_total`, and recording `refunded_amount = amount` and `settled_at = now` on each cancelled milestone.

## S6. Idempotency, Validation, and Deterministic Processing

Network retries and repeated scheduler ticks must leave ledger totals exact and side effects predictable.

- **R6.1** Every mutating method accepts an optional `idempotency_key: str | None = None`.
  When provided, it must be a non-empty string (`ValidationError` if empty, whitespace-only, or non-string).
  Idempotency keys are scoped independently per escrow; the same key may be used on two different escrows without collision.
- **R6.2** Repeating a mutating operation with the same `idempotency_key` on the same escrow does not apply the state change a second time and returns a deep copy of the original recorded snapshot dict.
  This holds even if the escrow has subsequently moved to another status or reached a terminal state.
- **R6.3** Requests that raise an exception are never recorded in the idempotency cache.
  A subsequent corrected call may reuse the same `idempotency_key`.
- **R6.4** Calling `tick()` repeatedly when no additional milestones are eligible produces no state changes and returns `released: []`.
- **R6.5** `tick()` iterates escrows in deterministic creation order and milestones within each escrow in creation order.
- **R6.6** All domain errors inherit from `EscrowError`: `ValidationError` (invalid inputs, amounts, durations, basis points, empty identifiers, or empty dispute reasons), `AuthorizationError` (unpermitted actor), `NotFoundError` (missing `escrow_id` or `milestone_id`), `ConflictError` (duplicate identifiers or conflicting request state), and `InvalidStateError` (operation disallowed in the current escrow or milestone status).
- **R6.7** For any call targeting an existing escrow, existence (`NotFoundError`) and basic argument validation (`ValidationError`) take precedence over state transition checks (`InvalidStateError`).
  On `create_escrow`, `escrow_id` validation precedes duplicate checks, and invalid milestone definitions raise `ValidationError` before any escrow record is created.
