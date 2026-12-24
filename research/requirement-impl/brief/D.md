# Your method: Small declarative DSFL models with `xiryu` + `unittest`

Build small declarative DSFL models (aim for 25–65 lines per model, saved under `models/` inside your proposal folder) using `/home/rizumita/workspace/xiryu/xiryu-forge-rs/target/release/xiryu`:

- **v1 Phase 1 (Questions)**:
  1. Write `models/v1_before.dsl` encoding **only** what `SPEC_v1.md` explicitly promises. Leave every outcome that `SPEC_v1.md` does not forbid as allowed nondeterminism. (Split into two small models if helpful.)
  2. Run `xiryu check --domain ...`, `xiryu ambiguity --domain ...`, and `xiryu capability --domain ...` to expose contradictions, unreachability, and input sequences that allow two materially different observable outcomes.
  3. Also inspect `SPEC_v1.md` directly for numeric/rounding/data-field boundaries not captured by the finite model, and submit `v1/questions.json` (in spec terms only — no tool/model terms).
- **v1 Phase 2 (Implementation)**:
  1. Update to `models/v1_after.dsl` incorporating `v1/answers.json`, re-run `check` / `ambiguity` / `capability`.
  2. Implement `v1/service.py` and `v1/test_service.py` (`unittest`). Optionally run `xiryu conformance --domain` if helpful.
- **v2 Phase 1 (Change Questions)**:
  1. Model the v2 change (`models/v2_before.dsl`) and run `xiryu diff --domain` (against `v1_after.dsl`, or on deterministic slices), `check`, `ambiguity`, and `capability` to spot unintended changes, conflicts with v1 invariants, and new undecided interactions.
  2. Submit `v2/questions.json` (in spec terms only).
- **v2 Phase 2 (Update)**:
  1. Update to `models/v2_after.dsl` with `v2/answers.json` and re-check with `xiryu`.
  2. Implement `v2/service.py` and `v2/test_service.py` (`unittest`), verifying both v2 behavior and v1 regressions.

Permitted references (in addition to released files in `targets/escrow/`):
- `/home/rizumita/workspace/xiryu/docs/declarative-dsfl.en.md`
- `/home/rizumita/workspace/xiryu/examples/api/payment_webhook_ambiguity.dsl`
- `/home/rizumita/workspace/xiryu/xiryu-forge/declarative_templates/`
- `xiryu <subcommand> --help`

Note: The built `xiryu` binary does not have `trace check --domain`; use `check`, `ambiguity`, `capability`, `diff`, and (optionally) `conformance --domain`.
Do **not** read `research/` (other than released files in `targets/escrow/` and your own folder) or `docs/dsfl-adoption.ja.md`.
