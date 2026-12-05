# Domain-Specific Formal Languages (Domain DSLs) in `xiryu`

`xiryu` supports project-specific, domain-tailored verification languages under `domains/<name>/`.
Instead of lowering domain syntax directly to SAT/CNF (which would expand the trusted/encoder
testing burden from scratch), each domain DSL lowers to `.xry` as its intermediate representation (IR)
and then reuses the verified `.xry -> bmc_compiler -> CaDiCaL -> xiryu-kernel` pipeline.

`xiryu-kernel`, `xiryu-tt`, and the core `.xry` compiler are untouched.

---

## 1. Domain Package Layout (`domains/<name>/`)

Each domain package lives under `domains/<name>/` and contains six required components:

| File | Role | Independence / Check |
| :--- | :--- | :--- |
| `spec.md` | Human- and AI-readable syntax & semantics reference | Documents all constructs, bounded/unbounded scope, and assumptions |
| `translator.py` | Untrusted compiler: `translate(text: str) -> str` producing `.xry` | Must not import `reference`, `faults`, or `generator` |
| `reference.py` | Independent explicit-state oracle: `evaluate(text: str, mutant: str \| None = None) -> dict` and `SEMANTIC_MUTANTS: dict[str, str]` | AST-checked not to import `translator`, `bmc_compiler`, `runner`, `mutator`, `forge`, `importlib`, or `exec`/`eval`; **heuristic** check rejects shared regex pattern literals with `translator.py`; defines semantic weakenings/drops for translator-independent corpus sufficiency checking |
| `generator.py` | Deterministic program generator: `generate(seed: int, index: int)` | Must cover `spec.md` syntax/semantics and hit both `VERIFIED` and `VIOLATION` |
| `faults.py` | Fault-injection mutations `FAULTS` (source replacement pairs `list[tuple[str, str]]` or output-transform `callable(xry_text) -> str`) | At least 3 faults; each source pattern must match `translator.py` exactly once (evaluated after baseline differential & sufficiency so `fault_maintenance` stays distinct from `verdict_mismatch` / `fault_missed`), and every fault must cause `>= 1` generator discrepancy |
| `examples/manifest.json` + examples | Shipped examples with `"expected"` verdicts | Must cover every file in `examples/` and include both `VERIFIED` and `VIOLATION` |

There is **no** trusted persisted receipt file (no `.gate.json`): an untrusted artifact on disk could be rewritten to match a sabotaged translator. Instead, `domain verify` and `check --domain` run the acceptance gate **live** in the same process and execute only the exact in-memory `translator.py` snapshot validated by that gate run.

---

## 2. CLI Commands & Local Execution Warning

> **Security Warning:** Running `domain check`, `domain verify`, `check --domain`, or `domain new` executes the domain's Python modules (`translator.py`, `reference.py`, `generator.py`, `faults.py` — including AI-generated code) **locally without sandboxing**. `domain new` runs the acceptance gate automatically immediately after writing generated files to `domains/<name>/` (and prints this warning beforehand).

```bash
# List domains and static structural readiness (READY / INVALID)
python3 xiryu.py domain list

# Run the acceptance gate (examples + fixed & fresh seed generated checks + all faults)
python3 xiryu.py domain check approval_flow
python3 xiryu.py domain check approval_flow --count 150 --seed 2026 --fresh-count 100

# Reproduce a single generated (seed, index) case
python3 xiryu.py domain check approval_flow --case 2026:5

# Run the live acceptance gate, then verify a domain spec (refuses with exit 2 if gate fails)
python3 xiryu.py domain verify approval_flow domains/approval_flow/examples/safe_workflow.aflow
python3 xiryu.py check --domain approval_flow domains/approval_flow/examples/safe_workflow.aflow --emit-xry /tmp/out.xry

# AI-synthesize a new domain package under domains/<name>/ and immediately run the gate
python3 xiryu.py domain new <name> <requirements.md> --llm-cmd "claude -p"
```

### Exit Codes & Options
- `domain check`: `0` gate passed, `1` gate failed, `2` missing CaDiCaL/kernel or bad arguments. Runs BOTH the fixed `--seed` (`--count` specs, default `150` from `2026`) AND a fresh random `--fresh-seed` (`--fresh-count` specs, default `100`) on every run, and prints both seeds.
- `domain new`: `0` generated & gate passed, `1` generated but gate failed, `2` LLM/bundle error or bad arguments.
- `domain verify` / `check --domain`: runs the live acceptance gate (`fixed=100, fresh=50` + all examples + all faults) first; exits `2` (`ERROR`) if the live gate fails, otherwise `0`/`1`/`3`/`4` as for `check`. `--auto-steps` applies only if the domain lowers to `mode induction` or `mode ltl_complete` (passing `--auto-steps` to a `mode bmc` domain such as `approval_flow` exits `2`).

---

## 3. Guarantee Scope (Important)

- **Bounded vs. Unbounded:** A domain DSL inherits its temporal scope from the `.xry` mode it emits. For example, `approval_flow` lowers to `mode bmc`, so `VERIFIED` means **bounded safety up to `horizon` transitions** (`0..N` steps), NOT unbounded proof.
- **What the gate proves and does not prove:** Passing `domain check <name>` (or the live gate) is **NOT** a mathematical proof that `translator.py` is bug-free on all possible inputs. It establishes only bounded empirical evidence:
  1. All shipped examples in `examples/manifest.json` gave the expected verdict in both `reference.py` and `translator.py -> .xry -> CaDiCaL -> xiryu-kernel`.
  2. Across both the fixed-seed and fresh-seed programs generated by `generator.py`, there were **zero** verdict discrepancies between `reference.py` and the `.xry` pipeline (with both `VERIFIED` and `VIOLATION` covered).
  3. **Translator-independent corpus sufficiency (`SEMANTIC_MUTANTS`):** For every semantic mutant defined in `reference.py` (value/clause weakenings, list-position mutants (`first-only` / `drop-last` on `set`, `clear`, `inc`, `reset`, `deny`, `assume`, guards, and properties), context/depth mutants (`skip-depth0`, `skip-in-initial`, `skip-final-depth`, `disable-self-loop`, `disable-from-initial`), comparison/horizon/init/frame mutants, and counter boundary flips at `0` / `max`), at least `k = 3` programs across the generated corpus + shipped examples actually change verdict under that mutant (`hits >= 3`).
     - **What this guarantees:** each listed semantic element and positional/contextual edge case is genuinely exercised in a verdict-changing way (preventing unused syntax or first-element-only / non-initial coverage from masking missing translator logic).
     - **What this does NOT guarantee:** interaction bugs caused by arbitrary combinations of multiple semantic elements together, or semantic behaviors omitted from `SEMANTIC_MUTANTS`.
  4. Every **specific fault listed in `faults.py`** (source replacements or `.xry` output transforms) caused at least one detectable discrepancy (`gen_mismatches > 0`). Gate failure reports separate `failure_kind` (`verdict_mismatch`, `corpus_insufficient`, `fault_missed`, `fault_maintenance`, `structure_or_independence`), and stale patterns (`fault_maintenance`) never mask or masquerade as fault detection.
  5. `check_independence` AST checks (including the shared regex-literal check) are **heuristic**: they catch obvious code/regex copying between `translator.py` and `reference.py`, not subtle shared semantic misunderstandings of `spec.md`.
  6. Once lowered to `.xry`, UNSAT certificates are still mechanically verified by `xiryu-kernel` (and the `.xry -> CNF` compiler remains calibrated by `tests/differential/`).
