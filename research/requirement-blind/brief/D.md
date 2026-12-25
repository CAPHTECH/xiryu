# Your method: Small declarative DSFL models checked with `xiryu`

Before writing `findings.json`, formalize the stated promises of each specification in one or more small declarative DSFL models (aim for roughly 20–60 lines per spec; you may split a spec into two small models if needed to keep state space tiny and fast). Save them under `models/` inside your assigned folder.

Steps:
1. Write **only** what `SPEC.md` explicitly promises. Leave every outcome that `SPEC.md` does not forbid as a possible behavior (do not invent constraints to make the model deterministic).
2. Run the built CLI `/home/rizumita/workspace/xiryu/xiryu-forge-rs/target/release/xiryu`:
   - `check --domain <domain> <model.dsl>` to check for contradictions/violations and vacuity.
   - `ambiguity --domain <domain> --input-actions ... --internal-actions ... --observe ... <model.dsl>` to search for input sequences that allow two materially different observable outcomes.
   - `capability --domain <domain> --capability ... <model.dsl>` (or `--must-enable`) to check whether required flows/states are reachable.
3. Also review `SPEC.md` directly for numeric boundaries, data fields, or missing cases that do not fit naturally into a small finite-state model.
4. Double-check every candidate finding against the exact wording of `SPEC.md` so you do not report items that are already decided or explicitly declared implementation freedom.

Permitted references (in addition to `targets/A/SPEC.md` and `targets/B/SPEC.md`):
- `/home/rizumita/workspace/xiryu/docs/declarative-dsfl.en.md`
- `/home/rizumita/workspace/xiryu/examples/api/payment_webhook_ambiguity.dsl`
- `xiryu <subcommand> --help`
- `/home/rizumita/workspace/xiryu/xiryu-forge/declarative_templates/`

Constraints:
- Do **not** read `research/` (other than the two `SPEC.md` files and your assigned brief/folder) or `docs/dsfl-adoption.ja.md`.
- **Important for blind grading:** write `findings.json` strictly in the vocabulary and rule IDs of `SPEC.md`. Do **not** mention `xiryu`, `DSFL`, `.dsl`, model variable names, or CLI verdicts (`VERIFIED`, `DIVERGENT`, `NO_DIVERGENCE`, `SATISFIED`, `UNSATISFIED`) in `findings.json`.
- Write your final `findings.json` (at most 18 findings per spec) following `common.md`.
