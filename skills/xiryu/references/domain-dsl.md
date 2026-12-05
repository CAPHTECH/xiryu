# Domain DSL Reference (`domain` subcommand)

xiryu supports domain-specific formal languages under `domains/<name>/` that lower to `.xry` IR
instead of inventing a new SAT compiler from scratch.

> **Security Note:** All `domain` commands execute the domain's Python modules (`translator.py`, `reference.py`, `generator.py`, `faults.py`) **locally without sandboxing**. `domain new` prints a warning and runs the acceptance gate automatically immediately after writing LLM-generated files.

## Commands

| Command | Purpose |
| :--- | :--- |
| `python3 "$XIRYU/xiryu.py" domain list` | List every domain under `domains/` and static structural readiness (`READY` / `INVALID`) |
| `python3 "$XIRYU/xiryu.py" domain check <name> [--count N] [--seed S] [--fresh-seed S] [--fresh-count M] [--case S:I]` | Run the acceptance gate: shipped examples + fixed-seed & fresh-seed differential checks vs `reference.py` + every fault listed in `faults.py` (`0` pass, `1` fail, `2` error) |
| `python3 "$XIRYU/xiryu.py" domain verify <name> <spec> [--emit-xry PATH]` | Run the acceptance gate **live** (fixed + fresh seeds + all faults), then translate `<spec>` -> `.xry` and verify via `xiryu-kernel`. Refuses with exit `2` if the live gate fails |
| `python3 "$XIRYU/xiryu.py" check --domain <name> [--emit-xry PATH] <spec> ...` | Same live-gated verification via `check` (`--auto-steps` only works if the domain emits `mode induction` / `mode ltl_complete`; on `mode bmc` domains like `approval_flow` it exits `2`) |
| `python3 "$XIRYU/xiryu.py" domain new <name> <requirements.md> [--llm-cmd "CMD"] [--count N] [--seed S] [--force]` | Prompt an LLM CLI (`prompts/domain_forge_system.md`) to generate `domains/<name>/`, warn about local code execution, and immediately run `domain check <name>` |

## Shipped Domain: `approval_flow`

Located at `domains/approval_flow/` (language reference in `domains/approval_flow/spec.md`):
- Models finite-horizon approval workflows (`states`, `initial`, `roles`, `flags`, `counter`, `transition ... when/set/clear/inc/reset`, `deny`, `assume`) and safety properties (`forbid_state`, `forbid_flag`, `require_before`).
- Lowers to `.xry` `mode bmc` with `steps <horizon>`, so `VERIFIED` is **bounded up to `horizon` steps** (`0..horizon`), not unbounded.
- Examples live in `domains/approval_flow/examples/`.

## Guarantee Scope

When reporting results from `domain verify` or `check --domain`:
- **Bounded scope (`approval_flow`):** state clearly that `VERIFIED` holds within `horizon` steps (BMC).
- **Live gate != correctness proof of `translator.py`.** There is no trusted `.gate.json`; the gate runs live on every verification, checking 0 mismatches on examples + fixed/fresh generated specs (`verdict_mismatch`), **corpus sufficiency** (`>= 3` verdict-changing programs for every semantic mutant in `reference.py`'s `SEMANTIC_MUTANTS` including list-position `first-only`/`drop-last`, context/initial/depth checks, and counter boundary flips — which exercises listed single/edge semantics but not arbitrary multi-element interactions or unlisted behaviors), and detection of the **specific faults listed in `faults.py`** (source replacements or `.xry` output transforms, keeping `fault_maintenance` separate from `fault_missed`).
- `check_independence` (AST import/call + shared regex-literal checks) is **heuristic**; it cannot detect shared conceptual misinterpretations of `spec.md` present in both `translator.py` and `reference.py`.
