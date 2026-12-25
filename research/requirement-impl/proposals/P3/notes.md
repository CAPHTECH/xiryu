# v1 Notes (Plain-text analysis)

## Scope & Contract Check
- Files read: `brief/common.md`, `brief/P.md`, `targets/escrow/api_v1.py`, `targets/escrow/SPEC_v1.md`.
- Exceptions (`EscrowError`): `ValidationError`, `AuthorizationError`, `NotFoundError`, `ConflictError`, `InvalidStateError`.
- Public methods: `__init__`, `create_escrow`, `fund_escrow`, `submit_milestone`, `approve_milestone`, `raise_dispute`, `resolve_dispute`, `cancel_escrow`, `tick`, `state`.
- Snapshot schema matches `SPEC_v1.md` across escrow, milestone, `active_dispute`, `dispute_history`, and `tick()` output.

## State x Event Checklist
- Escrow states: `CREATED`, `ACTIVE`, `DISPUTED`, `COMPLETED` (terminal), `CANCELLED` (terminal).
- Milestone states: `PENDING`, `SUBMITTED`, `RELEASED` (terminal), `REFUNDED` (terminal), `SPLIT` (terminal), `CANCELLED` (terminal).
- Key edge cases captured in `v1/questions.json` (Q1-Q12):
  - Q1: Split rounding formula + 0-cent split outcome handling.
  - Q2: Review deadlines of other `SUBMITTED` milestones across dispute freeze/resolution + auto-release on `resolve_dispute`.
  - Q3: Overdue `SUBMITTED` milestones (`clock() >= review_deadline`) before `tick()` on `raise_dispute`, `cancel_escrow`, `approve_milestone`.
  - Q4: `cancel_escrow` on `ACTIVE` escrow with `SUBMITTED` milestone(s) + retention/clearing of `submitted_at`/`review_deadline`.
  - Q5: `cancel_escrow` on `ACTIVE` escrow after partial settlement (`RELEASED`/`REFUNDED`/`SPLIT`).
  - Q6: `settled_at` on `CANCELLED` milestones when cancelling a `CREATED` escrow.
  - Q7: Idempotency key conflict handling (different args, milestone order, different method, different actor, `create_escrow` with original `None` key, scoping across methods, terminal precedence).
  - Q8: `submit_milestone` and `raise_dispute` while escrow is `DISPUTED`.
  - Q9: Exception precedence (`AuthorizationError`, `NotFoundError`, `ValidationError`, `ConflictError`, `InvalidStateError`, idempotency replay; `fund_escrow` amount mismatch on non-`CREATED`; `create_escrow` multi-error).
  - Q10: Whitespace-only rejection, whitespace trimming vs preservation, duplicate actor error type, extra milestone keys / non-list `milestones`.
  - Q11: `tick(escrow_id=...)` on non-`ACTIVE` escrows and invalid `escrow_id` on `tick()`/`state()`.
  - Q12: Clock regression, negative/non-int/bool clock return, calling `clock()` on replays/errors.

## v2 Notes (Plain-text analysis against v1)
- Files read: `targets/escrow/api_v2.py`, `targets/escrow/CHANGE_v2.md`.
- Three extensions: C1 holdback retention + `WARRANTY` window, C2 `cancel_milestone` on `PENDING` milestones in `ACTIVE`, C3 arbiter replacement with cooling-off period (`propose_arbiter`, `cancel_arbiter_change`, `finalize_arbiter_change`).
- Key cross-feature ambiguities captured in `v2/questions.json` (Q1-Q8):
  - Q1: Holdback retention on milestone `resolve_dispute` (`"release"` and `"split"`).
  - Q2: Escrow transition for mixed terminal milestones containing `CANCELLED` + `{RELEASED, REFUNDED, SPLIT}` (with `holdback_balance > 0` vs `== 0`).
  - Q3: Authorized actor(s) for `finalize_arbiter_change`.
  - Q4: Interaction of `propose_arbiter`, `cancel_arbiter_change`, `finalize_arbiter_change` with `DISPUTED` (whole-escrow freeze vs non-terminal), pausing `effective_at`, and old arbiter authority while pending.
  - Q5: `cancel_escrow` after a partial `cancel_milestone` (preserve v1 all-`PENDING` rule or allow).
  - Q6: `cancel_arbiter_change` when `clock() >= effective_at` before finalization, and clearing vs retaining `pending_arbiter_change` on terminal transitions.
  - Q7: `release_holdback` at `clock() >= warranty_ends_at` before `tick()`, and milestone-level fields after holdback settlement.
  - Q8: Precedence over `ConflictError` on `propose_arbiter`, and re-proposing a former arbiter (`a1 -> a2 -> a1`).
