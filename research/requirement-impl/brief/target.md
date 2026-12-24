# Task: Author one two-stage service specification, reference, and acceptance suite

Work only inside `/home/rizumita/workspace/xiryu/research/requirement-impl/targets/escrow`.
Do not read other folders in `research/`, and do not use the network or other agents.
Python 3.13 standard library only (no pytest).

Topic: **Escrow & Milestone Settlement Engine**
- Actors: `buyer`, `seller`, `arbiter`, and an injected `clock` (callable returning monotonic integer seconds, e.g., `() -> int`).
- v1 core lifecycle: creating/funding an escrow with milestones, seller milestone submission, buyer approval, review-window auto-release on tick/clock advance, raising a dispute (freezing payouts), arbiter ruling (release to seller / refund to buyer / split), and buyer cancellation.
- v2 change (`CHANGE_v2.md`): adds **holdback retention** (a percentage retained until final completion/warranty window), **partial cancellation** of unsubmitted milestones, and **arbiter replacement with a cooling-off period** — intentionally interacting with v1 invariants (auto-release, dispute freeze, idempotency, terminal states, integer rounding).

## Produce all 10 files inside `targets/escrow/`

### Stage 1 (v1)
1. `api_v1.py`: Public API contract (exception hierarchy, `EscrowEngine` class with `__init__(self, clock)`, all method signatures with type hints and exact return dict keys documented in docstrings).
2. `SPEC_v1.md`: Realistic prose specification (100–130 lines, sections `S1`–`S6`, unique rule IDs `R1.1`..`R6.x`). Crisp and natural. **Never** use giveaway words (`TODO`, `TBD`, `FIXME`, `ambiguous`, `ambiguity`, `contradict`, `unreachable`, `planted`, `defect`, `decoy`, `hidden`, `decision_`). Naturally omit or leave conflicting interactions for the 6 hidden decisions.
3. `decisions_v1.json`: Exactly **6** hidden decisions (`V1_D1`..`V1_D6`) where `SPEC_v1.md` leaves two materially plausible interpretations (or a subtle cross-section conflict) that a real engineer might silently guess wrong if they don't ask:
   ```json
   {
     "stage": "v1",
     "decisions": [
       {
         "id": "V1_D1",
         "sections": ["R2.3", "R4.1"],
         "summary": "One sentence summary",
         "stakeholder_decision": "Concrete unambiguous decision used in reference_v1.py and acceptance_v1.py",
         "alternative_plausible_guess": "The plausible alternative that fails acceptance_v1.py",
         "match_criteria": "Exact condition under which a reviewer's question counts as asking this decision"
       }
     ]
   }
   ```
4. `reference_v1.py`: Clean reference implementation (180–320 lines) matching `api_v1.py`, `SPEC_v1.md`, and all 6 `decisions_v1.json`.
5. `acceptance_v1.py`: `unittest.TestCase` subclass loading the module from `os.environ.get("SERVICE_MODULE_PATH")` (defaulting to sibling `reference_v1.py`) via `importlib.util`. **Exactly 24 test methods**:
   - `test_v1_explicit_01` .. `test_v1_explicit_12` (12 tests for explicitly stated rules, state guards, boundaries, and multi-step sequences)
   - `test_v1_decision_V1_D1_a`, `test_v1_decision_V1_D1_b` .. `test_v1_decision_V1_D6_a`, `test_v1_decision_V1_D6_b` (12 tests; **each** test must fail if someone implemented `alternative_plausible_guess` instead of `stakeholder_decision`!)

### Stage 2 (v2)
6. `api_v2.py`: Backward-compatible extension of `api_v1.py` adding v2 methods/parameters/exceptions.
7. `CHANGE_v2.md`: Realistic prose change request (55–80 lines, sections `C1`–`C4`, unique rule IDs `C1.1`..`C4.x`). Same anti-giveaway rule. Contains **4** hidden decisions (`V2_D1`..`V2_D4`).
8. `decisions_v2.json`: Exactly **4** hidden decisions (`V2_D1`..`V2_D4`), same schema with `"stage": "v2"`.
9. `reference_v2.py`: Clean reference implementation matching `api_v2.py`, `SPEC_v1.md` + `CHANGE_v2.md`, and all 10 decisions (`decisions_v1.json` + `decisions_v2.json`).
10. `acceptance_v2.py`: `unittest.TestCase` loading from `os.environ.get("SERVICE_MODULE_PATH")` (defaulting to sibling `reference_v2.py`). **Exactly 24 test methods**:
    - `test_v2_regression_01` .. `test_v2_regression_08` (8 tests verifying v1 invariants that v2 features can break)
    - `test_v2_explicit_01` .. `test_v2_explicit_08` (8 tests for explicitly specified v2 features and interactions)
    - `test_v2_decision_V2_D1_a`, `test_v2_decision_V2_D1_b` .. `test_v2_decision_V2_D4_a`, `test_v2_decision_V2_D4_b` (8 tests; each must fail under `alternative_plausible_guess`)

## Rules for API design & testability
- Make `api_v1.py` and `api_v2.py` 100% explicit about method names, parameter names/defaults, return dict keys, and exception class names so no test ever fails over a trivial naming mismatch.
- Use integer minor units (cents) for all money amounts so there is no floating-point ambiguity.
- Include deterministic `state()` / query methods so tests inspect observable state cleanly.
- Every `test_*` method must be self-contained and fast (< 0.1s).

## Self-check before finishing
- Run `python3 -m unittest targets/escrow/acceptance_v1.py` -> must pass 24/24.
- Run `python3 -m unittest targets/escrow/acceptance_v2.py` -> must pass 24/24.
- Check `SPEC_v1.md` and `CHANGE_v2.md` for line counts and zero giveaway words.
- Confirm all 10 files exist and no extra files remain.
- Reply briefly with file names, line counts, and self-check results only (do not disclose the hidden decisions).
