# v2 Plain-Text Change Analysis Notes (`CHANGE_v2.md` + `api_v2.py` vs v1)

## New Capabilities & Cross-Feature Interaction Checklist

1. **C1 Holdback Retention & Warranty Window**:
   - `holdback_bps` in `0..5000`, strict int; `> 0` requires `warranty_window_seconds > 0`; `== 0` requires `warranty_window_seconds == 0` (`C1.1`).
   - `approve_milestone` and `tick()` retain `(amount * holdback_bps) // 10_000` (`C1.2`).
   - **Gap (Q1)**: Does `resolve_dispute` on a *milestone* dispute (`kind="milestone"`) apply holdback retention for `"release"` and `"split"`? And what is `dispute_history["holdback_retained"]` on a `holdback` dispute?
   - **Gap (Q7)**: `release_holdback` when `clock() >= warranty_ends_at` before `tick()` runs.
   - `raise_holdback_dispute` at `clock() >= warranty_ends_at` -> `InvalidStateError` (`C1.4`).
   - `WARRANTY` -> `DISPUTED` (`active_dispute["kind"]="holdback"`, `milestone_id=None`) -> `resolve_dispute` -> `COMPLETED`.

2. **C2 Partial Cancellation (`cancel_milestone`)**:
   - Only `buyer`, `ACTIVE`, target `PENDING` (`C2.1`). Allowed even if other milestones are `SUBMITTED` or settled (`C2.2`).
   - **Gap (Q2)**: `C1.3` omits `CANCELLED` and `C2.3` covers only all-`CANCELLED` with `released_total == 0` and `holdback_balance == 0`. Mixed terminal states (`RELEASED`/`SPLIT`/`REFUNDED` + `CANCELLED`, with `holdback_balance > 0` or `== 0`) in either order need explicit transitions.
   - **Gap (Q6)**: Does v1 Q4 still reject `cancel_escrow` after `cancel_milestone` left a milestone `CANCELLED`?

3. **C3 Arbiter Replacement (`propose_arbiter`, `cancel_arbiter_change`, `finalize_arbiter_change`)**:
   - `arbiter_cooling_off_seconds: int = 3600`, strictly positive (`C3.1`).
   - **Gap (Q3)**: Authorized actor(s) for `finalize_arbiter_change` not stated in `C3.3`.
   - **Gap (Q4)**: Interaction with v1 Q10 whole-escrow dispute freeze — can all 3 ops run in `DISPUTED` (and confirm `CREATED`, `WARRANTY`)? Does a dispute shift `effective_at`?
   - **Gap (Q5)**: Pending proposal when escrow transitions to `COMPLETED`/`CANCELLED` (clear vs preserve); `cancel_arbiter_change` at `clock() >= effective_at`.
   - **Gap (Q8)**: Re-proposing a former arbiter; `ValidationError` vs `ConflictError` precedence when a proposal is already pending.

4. **C4 Compatibility, Idempotency, Schema**:
   - Extend `create_escrow` fingerprint with `holdback_bps`, `warranty_window_seconds`, `arbiter_cooling_off_seconds`.
   - Add fingerprints for all 6 new mutating methods (`cancel_milestone`, `release_holdback`, `raise_holdback_dispute`, `propose_arbiter`, `cancel_arbiter_change`, `finalize_arbiter_change`).
   - Extend snapshot fields, `dispute_history`, `active_dispute`, and `tick()` return dict (`holdback_releases`, `released[i]["holdback_retained"]`).
   - Enforce `0 <= holdback_balance <= held_balance` and `holdback_balance == holdback_retained - holdback_released - holdback_refunded` in `_assert_invariants`.
