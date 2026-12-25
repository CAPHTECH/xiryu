# v1 Plain-Text Analysis Notes (`SPEC_v1.md` + `api_v1.py`)

## State / Event Matrix (Top-Level Escrow Status)

| Operation | `CREATED` | `ACTIVE` | `DISPUTED` | `COMPLETED` | `CANCELLED` |
| --- | --- | --- | --- | --- | --- |
| `create_escrow` (new id) | -> `CREATED` | N/A | N/A | N/A | N/A |
| `create_escrow` (existing id) | `ConflictError` unless exact replay | same | same | same | same |
| `fund_escrow` (`buyer`, exact `total_amount`) | -> `ACTIVE` | `InvalidStateError` (see Q7) | `InvalidStateError` (see Q7) | `InvalidStateError` (see Q7) | `InvalidStateError` (see Q7) |
| `submit_milestone` (`seller`, `PENDING`) | `InvalidStateError` | -> `SUBMITTED` | `InvalidStateError` per R3.1 (confirm Q10) | `InvalidStateError` | `InvalidStateError` |
| `approve_milestone` (`buyer`, `SUBMITTED`) | `InvalidStateError` | -> `RELEASED` (may -> `COMPLETED`) | `InvalidStateError` | `InvalidStateError` | `InvalidStateError` |
| `raise_dispute` (`buyer`/`seller`, `SUBMITTED`) | `InvalidStateError` | -> `DISPUTED` (see Q3 if overdue) | `InvalidStateError` per R4.1 (confirm Q10) | `InvalidStateError` | `InvalidStateError` |
| `resolve_dispute` (`arbiter`) | `InvalidStateError` | `InvalidStateError` | -> `ACTIVE` or `COMPLETED` (see Q1, Q2) | `InvalidStateError` | `InvalidStateError` |
| `cancel_escrow` (`buyer`) | -> `CANCELLED` (see Q9) | -> `CANCELLED` (see Q3, Q4) | `InvalidStateError` | `InvalidStateError` | `InvalidStateError` |
| `tick(escrow_id=...)` | skip? (confirm Q12) | auto-release due `SUBMITTED` (may -> `COMPLETED`) | skip | skip? (confirm Q12) | skip? (confirm Q12) |
| `state(escrow_id)` | deep copy | deep copy | deep copy | deep copy | deep copy |

## Edge-Case Checklist Summary

- **Monetary & rounding**: `bool`/`float` rejection (`R1.3`), `amount > 0` (`R1.4`), exact funding (`R2.3`), conservation invariant (`R1.6`), `"split"` rounding & zero-side payout (`Q1`).
- **Timing & deadlines**: single `clock()` read per mutating call / `tick()` (`R1.2`), `now >= review_deadline` boundary (`R3.2`), other milestones' deadlines during/after dispute (`Q2`), overdue `SUBMITTED` milestone before `tick()` (`Q3`), `settled_at` on `CREATED` cancel (`Q9`).
- **Cancellation**: cancelling with `SUBMITTED` or previously settled milestones (`Q4`).
- **Disputes**: `submit_milestone` and second `raise_dispute` during `DISPUTED` (`Q10`).
- **Idempotency**: per-escrow vs per-operation scope, mismatch conflict (`Q5`), unauthorized actor replay and invalid arg precedence (`Q6`), failed calls not cached (`R6.3`), deep-copy return (`R6.2`).
- **Validation & error precedence**: `AuthorizationError` vs `ValidationError` vs `NotFoundError` vs `InvalidStateError`, `fund_escrow` exact amount on non-`CREATED` (`Q7`), `create_escrow` validation vs duplicate checks and extra keys/tuple (`Q8`), whitespace/non-string identifiers & trimming (`Q11`), `tick(escrow_id=...)` on non-`ACTIVE` escrows (`Q12`).
- **Determinism & isolation**: deep copies on input and output (`R2.5`), creation order in `tick()` (`R6.5`), repeated `tick()` no-op (`R6.4`), atomic validation with zero side effects on errors (`S2`).
