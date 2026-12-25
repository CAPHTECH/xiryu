# v1 Phase 1 Plain-Text Analysis Notes

## State / Event Table (Escrow)

| Event | CREATED | ACTIVE | DISPUTED | COMPLETED | CANCELLED |
| --- | --- | --- | --- | --- | --- |
| `create_escrow` (new ID) | -> CREATED | — | — | — | — |
| `create_escrow` (existing ID) | ConflictError (unless exact replay) | ConflictError (unless exact replay) | ConflictError (unless exact replay) | ConflictError (unless exact replay) | ConflictError (unless exact replay) |
| `fund_escrow` (buyer, exact amount) | -> ACTIVE | InvalidStateError (amount!=total: Q9) | InvalidStateError (amount!=total: Q9) | InvalidStateError (amount!=total: Q9) | InvalidStateError (amount!=total: Q9) |
| `submit_milestone` (seller, PENDING) | InvalidStateError | -> ACTIVE (ms SUBMITTED) | InvalidStateError per R3.1 (Q6) | InvalidStateError | InvalidStateError |
| `approve_milestone` (buyer, SUBMITTED) | InvalidStateError | -> ACTIVE/COMPLETED (ms RELEASED; overdue?: Q4) | InvalidStateError | InvalidStateError | InvalidStateError |
| `raise_dispute` (buyer/seller, SUBMITTED) | InvalidStateError | -> DISPUTED (overdue?: Q4) | InvalidStateError vs ConflictError (Q6) | InvalidStateError | InvalidStateError |
| `resolve_dispute` (arbiter) | InvalidStateError | InvalidStateError | -> ACTIVE/COMPLETED (ms RELEASED/REFUNDED/SPLIT; split rounding: Q1; deadlines: Q3) | InvalidStateError | InvalidStateError |
| `cancel_escrow` (buyer) | -> CANCELLED (settled_at?: Q7) | -> CANCELLED (SUBMITTED/settled?: Q2; overdue?: Q4; preserved timestamps?: Q7) | InvalidStateError | InvalidStateError | InvalidStateError |
| `tick(escrow_id)` | empty released (confirm Q12) | releases due SUBMITTED in creation order -> ACTIVE/COMPLETED | skipped, empty released | empty released (confirm Q12) | empty released (confirm Q12) |
| `state(escrow_id)` | deep copy | deep copy | deep copy | deep copy | deep copy |

## Edge-Case Checklist

- [x] Monetary / split rounding and zero-cent leg (Q1)
- [x] Cancellation with SUBMITTED milestones and already-settled milestones (Q2)
- [x] Dispute duration interaction with other SUBMITTED milestones' review_deadline (Q3)
- [x] Operations on overdue SUBMITTED milestones before tick() runs (Q4)
- [x] Idempotency key reuse across different operations, payloads, milestone orders, actors (Q5)
- [x] Operations while DISPUTED not explicitly listed in R3.4/R4.2 (submit_milestone, second raise_dispute) (Q6)
- [x] Milestone timestamps (settled_at, submitted_at, review_deadline) on cancellation (Q7)
- [x] Whitespace-only strings and trimming/preservation across identifiers, keys, reasons (Q8)
- [x] Error precedence across NotFound/Authorization/Validation/Conflict/InvalidState (Q9)
- [x] create_escrow validation edge cases (duplicate roles, extra keys, non-list sequence, duplicate milestone_id vs malformed item) (Q10)
- [x] Clock return validation, monotonicity, negative timestamps, reading on error/replay (Q11)
- [x] tick(escrow_id) on non-ACTIVE escrows and empty/non-string escrow_id/milestone_id/actor (Q12)

# v2 Phase 1 Plain-Text Change Analysis Notes

- C1 (Holdback & Warranty):
  - Holdback on `resolve_dispute` (`release`/`split`) & `dispute_history["holdback_retained"]` -> v2 Q1
  - Mixed `CANCELLED` + settled milestones on C1.3 transition -> v2 Q2
  - `warranty_ends_at` after `WARRANTY -> COMPLETED` -> v2 Q8
- C2 (Partial Cancellation):
  - `cancel_milestone` leaving `RELEASED`/`REFUNDED`/`SPLIT` + `CANCELLED` -> v2 Q2
  - `cancel_escrow` after prior `cancel_milestone` -> v2 Q7
- C3 (Arbiter Replacement):
  - Arbiter replacement during `DISPUTED` (vs v1 Q6 whole-escrow freeze) + resolving currently active dispute -> v2 Q3
  - Authorization for `finalize_arbiter_change` -> v2 Q4
  - `pending_arbiter_change` upon reaching `COMPLETED`/`CANCELLED` -> v2 Q5
  - `cancel_arbiter_change` / `resolve_dispute` when `clock() >= effective_at` before `finalize_arbiter_change` -> v2 Q6
  - Re-nominating a previously replaced arbiter (`A -> B -> A`) -> v2 Q8
