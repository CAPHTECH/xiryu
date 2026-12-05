# Domain DSL Reference (`domain` subcommand)

xiryu supports domain-specific formal languages under `domains/<name>/` that lower to `.xry` IR
instead of inventing a new SAT compiler from scratch.

> **Security Note:** All `domain` commands execute the domain's Python modules (`translator.py`, `reference.py`, `generator.py`, `faults.py`) **locally without sandboxing**. `domain new` prints a warning and runs the acceptance gate automatically immediately after writing LLM-generated files.

## Commands

| Command | Purpose |
| :--- | :--- |
| `python3 "$XIRYU/xiryu.py" domain list` | List every domain under `domains/` and static structural readiness (`READY` / `INVALID`) |
| `python3 "$XIRYU/xiryu.py" domain check <name> [--count N] [--seed S] [--fresh-seed S] [--fresh-count M] [--case S:I]` | Run the acceptance gate: shipped examples + fixed-seed & fresh-seed differential checks vs `reference.py` + every fault listed in `faults.py` (`0` pass, `1` fail, `2` error) |
| `python3 "$XIRYU/xiryu.py" domain verify <name> <spec> [--emit-xry PATH] [--reference-timeout S] [--reference-memory MiB]` | Run the acceptance gate **live** (fixed + fresh seeds + all faults), then verify `<spec>` twice — translator -> `.xry` -> `xiryu-kernel`, and `reference.py` on the same text — and print a verdict only if both agree. Exit `2` if the live gate fails or on `DOMAIN MISMATCH`; `3` (`INCONCLUSIVE`) if the reference exceeds its budget (default 60 s / 2048 MiB) |
| `python3 "$XIRYU/xiryu.py" check --domain <name> [--emit-xry PATH] [--reference-timeout S] [--reference-memory MiB] <spec> ...` | Same live-gated, cross-checked verification via `check` (`--auto-steps` only works if the domain emits `mode induction` / `mode ltl_complete`; on `mode bmc` domains like `approval_flow` it exits `2`) |
| `python3 "$XIRYU/xiryu.py" domain new <name> <requirements.md> [--llm-cmd "CMD"] [--count N] [--seed S] [--force]` | Two separate LLM calls: the translator bundle (`prompts/domain_forge_system.md`), then `reference.py` alone (`prompts/domain_reference_system.md` + requirements + `spec.md`, never `translator.py`); writes `domains/<name>/`, warns about local code execution, and immediately runs `domain check <name>` |

## Shipped Domain: `approval_flow`

Located at `domains/approval_flow/` (language reference in `domains/approval_flow/spec.md`):
- Models finite-horizon approval workflows (`states`, `initial`, `roles`, `flags`, `counter`, `transition ... when/set/clear/inc/reset`, `deny`, `assume`) and safety properties (`forbid_state`, `forbid_flag`, `require_before`).
- Lowers to `.xry` `mode bmc` with `steps <horizon>`, so `VERIFIED` is **bounded up to `horizon` steps** (`0..horizon`), not unbounded.
- Examples live in `domains/approval_flow/examples/`.

## Guarantee Scope

When reporting results from `domain verify` or `check --domain`:
- **What a verdict means:** two independent implementations of `spec.md` agreed on this exact input — the translator pipeline (kernel-certified `.xry` result) and `reference.py`'s explicit-state BFS (Detail ends with `cross-checked by independent reference: <STATUS>`) — and the live gate passed in the same run.
- **Counterexamples:** for `VIOLATION` the verdict and the shallowest violating step are cross-checked. Report the path printed under `Counterexample from the independent reference (domain terms):`; the `Translator-level .xry trace (NOT independently confirmed)` is the translator's word only.
- **Root invariant:** in domain mode exit `0`/`1` only ever comes from a printed, cross-checked verdict; anything else (exceptions, `SystemExit`/`KeyboardInterrupt` raised by domain code, reference crashes) is exit `2` (or `3` for the reference budget). `--emit-xry` is written only after agreement and carries only the translator's word. With several specs the exit code is the numeric maximum, so read every block.
- **`DOMAIN MISMATCH` (exit 2):** `[xiryu] ERROR: DOMAIN MISMATCH: translator pipeline=<A>, reference=<B>` means the two implementations disagree on this input; no verdict exists. Report it as a domain DSL bug (translator.py and/or reference.py), never pick one side.
- **Reference over budget:** `INCONCLUSIVE` (exit 3) with Detail `independent reference could not confirm within its budget`; the translator's verdict is shown in the Detail only for information. Retry with `--reference-timeout` / `--reference-memory` or shrink the spec; never report it as VERIFIED.
- **Residual risk:** both implementations can share the same misreading of `spec.md` (agreement cannot detect that), and both are untrusted AI-written Python run locally without sandboxing.
- **Bounded scope (`approval_flow`):** state clearly that `VERIFIED` holds within `horizon` steps (BMC).
- **Live gate != correctness proof of `translator.py`.** There is no trusted `.gate.json`; the gate runs live on every verification, checking 0 mismatches on examples + fixed/fresh generated specs (`verdict_mismatch`), **corpus sufficiency** (`>= 3` verdict-changing programs for every semantic mutant in `reference.py`'s `SEMANTIC_MUTANTS` including list-position `first-only`/`drop-last`, context/initial/depth checks, and counter boundary flips — which exercises listed single/edge semantics but not arbitrary multi-element interactions or unlisted behaviors), and detection of the **specific faults listed in `faults.py`** (source replacements or `.xry` output transforms, keeping `fault_maintenance` separate from `fault_missed`).
- `check_independence` (AST import/call + shared regex-literal checks) is **heuristic**; it cannot detect shared conceptual misinterpretations of `spec.md` present in both `translator.py` and `reference.py`.
