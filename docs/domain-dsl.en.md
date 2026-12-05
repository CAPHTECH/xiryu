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
| `reference.py` | Independent explicit-state oracle: `evaluate(text: str, mutant: str \| None = None) -> dict` and `SEMANTIC_MUTANTS: dict[str, str]` | AST-checked not to import `translator`, `faults`, `bmc_compiler`, `runner`, `mutator`, `forge`, `domain_engine`, `domain_forge`, `importlib` or any `domains.*` module, not to call `exec` / `eval` / `__import__` / `importlib.*`, and not to contain the string `translator.py`; may return `violation_depth` (shallowest violating step) and `witness` (its own path to the violation, in domain terms) for `VIOLATION`; **heuristic** check rejects shared regex pattern literals with `translator.py`; defines semantic weakenings/drops for translator-independent corpus sufficiency checking |
| `generator.py` | Deterministic program generator: `generate(seed: int, index: int)` | Must cover `spec.md` syntax/semantics and hit both `VERIFIED` and `VIOLATION` |
| `faults.py` | Fault-injection mutations `FAULTS` (source replacement pairs `list[tuple[str, str]]` or output-transform `callable(xry_text) -> str`) | At least 3 faults; each source pattern must match `translator.py` exactly once (evaluated after baseline differential & sufficiency so `fault_maintenance` stays distinct from `verdict_mismatch` / `fault_missed`), and every fault must cause `>= 1` discrepancy on the generated corpus **or** the shipped examples (the gate counts both; `domain check` reports `gen=` and `ex=` separately) |
| `examples/manifest.json` + examples | Shipped examples with `"expected"` verdicts | Must cover every file in `examples/` and include both `VERIFIED` and `VIOLATION` |

There is **no** trusted persisted receipt file (no `.gate.json`): an untrusted artifact on disk could be rewritten to match a sabotaged translator. Instead, `domain verify` and `check --domain` run the acceptance gate **live** in the same process. The gate reads `translator.py`, `reference.py`, `generator.py` and `faults.py` **once** into memory, runs the independence check on those bytes, and executes only read-only snapshots of them (main process and pool workers). The per-instance cross-check that follows (§3) runs the very `translator.py` module object that passed that gate run, and a fresh `reference.py` module created (inside the budgeted child process) from the same in-memory bytes the gate validated; nothing is re-read from `domains/<name>/` in between.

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

# Run the live acceptance gate, then verify a domain spec with BOTH the translator pipeline and
# the independent reference (exit 2 if the gate fails or the two disagree)
python3 xiryu.py domain verify approval_flow domains/approval_flow/examples/safe_workflow.aflow
python3 xiryu.py check --domain approval_flow domains/approval_flow/examples/safe_workflow.aflow --emit-xry /tmp/out.xry
# Give the reference cross-check more budget (defaults: 60 s wall clock, 2048 MiB address space per spec)
python3 xiryu.py check --domain approval_flow --reference-timeout 300 --reference-memory 4096 big.aflow

# AI-synthesize a new domain package under domains/<name>/ and immediately run the gate
python3 xiryu.py domain new <name> <requirements.md> --llm-cmd "claude -p"
```

### Exit Codes & Options
- `domain check`: `0` gate passed, `1` gate failed, `2` missing CaDiCaL/kernel or bad arguments. Runs BOTH the fixed `--seed` (`--count` specs, default `150` from `2026`) AND a fresh random `--fresh-seed` (`--fresh-count` specs, default `100`) on every run, and prints both seeds.
- `domain new`: `0` generated & gate passed, `1` generated but gate failed, `2` LLM/bundle error or bad arguments. It makes **two separate LLM invocations**: first the translator bundle (`spec.md`, `translator.py`, `generator.py`, `faults.py`, `examples/`; prompt `prompts/domain_forge_system.md`; a `reference.py` in this bundle is refused), then `reference.py` alone (prompt `prompts/domain_reference_system.md` + the requirements + the `spec.md` from the first call — never `translator.py`, `faults.py`, `generator.py` or the examples). The translator call runs first, so it never sees `reference.py`.
- `domain verify` / `check --domain`: runs the live acceptance gate (`fixed=100, fresh=50` + all examples + all faults) first; exits `2` (`ERROR`) if the live gate fails. Then every spec is checked twice (§3) and a verdict is printed only if both agree: `0` VERIFIED, `1` VIOLATION, `3` VACUOUS / INCONCLUSIVE (including "reference over budget"), `4` REJECTED, `2` SPEC ERROR, ERROR or **`DOMAIN MISMATCH`**. `--reference-timeout SECONDS` (default `60`) and `--reference-memory MiB` (default `2048`) set the reference budget; they are rejected without `--domain`. `--auto-steps` applies only if the domain lowers to `mode induction` or `mode ltl_complete` (passing `--auto-steps` to a `mode bmc` domain such as `approval_flow` exits `2`).

---

## 3. Per-instance cross-check (what `VERIFIED` from `check --domain` means)

The gate only samples programs, so a translator bug that no example, generated program or listed fault happens to trigger can pass it (three review rounds found such faults: e.g. a counter guard `c >= 0` lowered to `false`, counters with `max >= 5` allowed to start at `1`, guarded `forbid_flag` skipped in the initial state). Therefore `check --domain` / `domain verify` no longer trust the translator on the user's own input. For **every** spec:

- **Verdict A** = `translator.py` → `.xry` → `bmc_compiler` → CaDiCaL → `xiryu-kernel` (as before).
- **Verdict B** = `reference.py`'s `evaluate()` on the **same text** (independent parser + explicit-state BFS), run in a child process under a budget.

A and B are combined with the gate's own agreement rule (`_judge_one`):

| Reference (B) | Pipeline (A) | Printed result / exit |
| :--- | :--- | :--- |
| VERIFIED | VERIFIED | `VERIFIED` (0), Detail ends with `; cross-checked by independent reference: VERIFIED (N states explored)` |
| VIOLATION | VIOLATION | `VIOLATION` (1) only if, in `bmc` / `induction` mode, the pipeline's shallowest violating step (its trace length) equals the reference's `violation_depth`; otherwise `DOMAIN MISMATCH` (`translator pipeline=VIOLATION at step X, reference=VIOLATION at step Y`). Printed: the **reference's witness** under `Counterexample from the independent reference (domain terms):`, then the pipeline's `.xry` trace under `Translator-level .xry trace (NOT independently confirmed):`; Detail: `cross-checked by independent reference: VIOLATION at step N (shallowest violating step agrees)` |
| VACUOUS | VACUOUS | `VACUOUS` (3), Detail notes the agreement |
| SPEC ERROR | SPEC ERROR | `SPEC ERROR` (2), message notes the reference also rejected the spec |
| VERIFIED (with `allow_inconclusive`) | INCONCLUSIVE | `INCONCLUSIVE` (3); without `allow_inconclusive` this is a mismatch (the shipped `approval_flow` reference never sets it) |
| any status | REJECTED | `REJECTED` (4) unchanged: the kernel refused the solver's certificate, an infrastructure failure, so nothing is cross-checked |
| any status | any other combination | **`[xiryu] ERROR: DOMAIN MISMATCH: translator pipeline=<A>, reference=<B> ...`**, exit `2`, no verdict printed |
| over budget | anything | `INCONCLUSIVE` (3), Detail: `independent reference could not confirm within its budget (...); translator pipeline said <A>` (no trace). A translator-only verdict is never reported |
| crashed / raised (incl. `SystemExit`, `KeyboardInterrupt`) / invalid result or witness | anything | `ERROR` (2): `independent reference failed on <spec> ...` |
| process died without a result | anything | `INCONCLUSIVE` (3) if it died with a non-zero status while the memory limit was active (presumed memory exhaustion), otherwise `ERROR` (2). Never a verdict |
| cannot be started (e.g. `fork` fails with `EAGAIN`) | anything | `ERROR` (2): `cannot run the independent reference cross-check: ...` |

A translator crash (any exception, including `SystemExit` / `KeyboardInterrupt` raised by `translate()`) or a pipeline `ERROR` (missing solver/kernel, `--auto-steps` on a `mode bmc` domain, ...) still exits `2` before the reference runs.

**What is cross-checked, and what is not.** The verdict, and for `VIOLATION` in `bmc` / `induction` mode the shallowest violating step, are cross-checked. The reference's witness is the reference's own path (not replayed through the translator); the `.xry` trace is the translator's word only (the SAT model is checked against the CNF, but whether the `.xry` steps are legal domain steps is not independently confirmed), hence its label. In `ltl` / `ltl_complete` modes (not used by `approval_flow`) traces are not shortest, so only the verdict is compared and the Detail says so; likewise if a reference returns no `violation_depth`.

**`--emit-xry`.** The lowered `.xry` is written only after the two implementations agreed on a verdict (not on `DOMAIN MISMATCH`, budget `INCONCLUSIVE`, crashes or `REJECTED`). It carries only the translator's word: `xiryu check` on it certifies that `.xry`, not that it means the domain spec.

**Root invariant.** In domain mode (`check --domain`, `domain verify`) the CLI exits `0` or `1` **only** from a printed, cross-checked verdict. Every other path — any exception or `BaseException` (`SystemExit`, `KeyboardInterrupt`, ...) raised by `translator.py`, `reference.py`, `generator.py` or `faults.py` (module code included, in the gate's main process and its pool workers), by the gate or by the engine — ends in a non-verdict exit (`2`, or `3` for the reference budget) with a one-line `[xiryu] ERROR: ...`, never a traceback and never the untrusted code's own exit status. A genuine Ctrl-C is also reported as exit `2`. `domain check` maps the same events to a FAILED gate (exit `1`), never `0`. Out of scope (no sandbox): domain code that deliberately terminates or manipulates the host process (`os._exit`, signals, patching the engine in memory) — see the residual risks below.

**Several specs.** Each spec is decided independently and prints its own block. The exit code is the numeric maximum over the specs, as for plain `check`: so `3` (INCONCLUSIVE / VACUOUS) or `4` (REJECTED) can hide a `2` (MISMATCH / ERROR) of another spec — read every block. Exit `0` means every spec is a cross-checked VERIFIED; exit `1` means every spec is a cross-checked VERIFIED or VIOLATION, at least one VIOLATION.

**Budget.** The reference is untrusted, AI-written code, so the engine enforces the budget itself, without relying on `reference.py`: the child process is killed after `--reference-timeout` seconds (default `60`) and runs under an address-space limit of `--reference-memory` MiB (default `2048`, `RLIMIT_AS`; on platforms without it only the wall clock applies). Exceeding either yields `INCONCLUSIVE` (exit 3); the child keeps a 16 MiB reserve that it frees on `MemoryError` so it can still report the overrun, and a child that nevertheless dies without a result under the memory limit is reported as `INCONCLUSIVE` (non-zero exit status) or `ERROR` (exit status 0). Measured on the shipped `approval_flow` reference (one machine, single run each; Python 3.13): the BFS explored about 20,000-30,000 states per second in these runs (if that rate held, the default 60 s would cover roughly 1.2-1.8 M states; not measured directly). In the one run that exceeded the default budget, the 60 s wall clock was hit before the 2048 MiB memory limit. Programs with a self-loop `set`/`clear` transition per flag and `inc`/`reset` per counter, 4 states, horizon 12:

| flags | counters | states explored | reference time |
| ---: | :--- | ---: | ---: |
| 8 | 2 × `0..3` | 15,618 | 0.5 s |
| 10 | 2 × `0..3` | 57,884 | 2.2 s |
| 12 | 2 × `0..3` | 203,534 | 8.7 s |
| 16 | none | 237,152 | 12.0 s |
| 16 | 2 × `0..10` | > 60 s budget | `INCONCLUSIVE` |

Every shipped example explores at most 9 states. The language limits (`horizon <= 12`, `<= 16` states and flags, counters `max <= 10`) admit programs far beyond the default budget; for those `check --domain` answers `INCONCLUSIVE` rather than trusting the translator alone.

**What `VERIFIED` / `VIOLATION` from `check --domain` now means.** Two independently written implementations of `spec.md` — the translator pipeline (whose `.xry` result is certified by `xiryu-kernel`) and the reference BFS — agree on this exact input (for `VIOLATION`: also on the shallowest violating step), **bounded as the language defines** (`approval_flow`: within `horizon` steps), **plus** the live gate passed in the same invocation. The gate is kept because it still catches translator bugs early, on inputs the user has not written yet.

**Residual risk.** (1) Both implementations can share the **same misreading of `spec.md`** (or `spec.md` itself can say the wrong thing); per-instance agreement cannot detect that. `domain new` reduces correlated errors by writing `reference.py` in a separate LLM invocation that never sees `translator.py`, but both still read the same `spec.md` and may come from the same model. (2) `translator.py` and `reference.py` are untrusted AI-written Python executed locally without sandboxing; the budget limits time and memory, not what the code may do. The cross-check guards against *accidental* misbehaviour (exceptions, `SystemExit`, crashes, runaway search) and loads the reference afresh from the gate-validated bytes in its own process, but deliberate malice is out of scope: the translator runs in the CLI process (and the reference ran there during the gate), so such code could patch the engine, `sys.modules` or the process itself (`os._exit(0)` would end the CLI with status 0 and no `Result:` line). (3) An `INCONCLUSIVE` from the budget says nothing about the spec.

---

## 4. Guarantee Scope of the gate (Important)

- **Bounded vs. Unbounded:** A domain DSL inherits its temporal scope from the `.xry` mode it emits. For example, `approval_flow` lowers to `mode bmc`, so `VERIFIED` means **bounded safety up to `horizon` transitions** (`0..N` steps), NOT unbounded proof.
- **What the gate proves and does not prove:** Passing `domain check <name>` (or the live gate) is **NOT** a mathematical proof that `translator.py` is bug-free on all possible inputs. It establishes only bounded empirical evidence:
  1. All shipped examples in `examples/manifest.json` gave the expected verdict in both `reference.py` and `translator.py -> .xry -> CaDiCaL -> xiryu-kernel`.
  2. Across both the fixed-seed and fresh-seed programs generated by `generator.py`, there were **zero** verdict discrepancies between `reference.py` and the `.xry` pipeline (with both `VERIFIED` and `VIOLATION` covered).
  3. **Translator-independent corpus sufficiency (`SEMANTIC_MUTANTS`):** For every semantic mutant defined in `reference.py` (value/clause weakenings, list-position mutants (`first-only` / `drop-last` on `set`, `clear`, `inc`, `reset`, `deny`, `assume`, guards, and properties), context/depth mutants (`skip-depth0`, `skip-in-initial`, `skip-final-depth`, `disable-self-loop`, `disable-from-initial`), comparison/horizon/init/frame mutants, and counter boundary flips at `0` / `max`), at least `k = 3` programs across the generated corpus + shipped examples actually change verdict under that mutant (`hits >= 3`).
     - **What this guarantees:** each listed semantic element and positional/contextual edge case is genuinely exercised in a verdict-changing way (preventing unused syntax or first-element-only / non-initial coverage from masking missing translator logic).
     - **What this does NOT guarantee:** interaction bugs caused by arbitrary combinations of multiple semantic elements together, or semantic behaviors omitted from `SEMANTIC_MUTANTS`.
  4. Every **specific fault listed in `faults.py`** (source replacements or `.xry` output transforms) caused at least one detectable discrepancy on the generated corpus or the shipped examples (`mismatches = gen + ex > 0`; the full shipped `approval_flow` gate additionally has a test asserting `gen > 0` for every fault). Gate failure reports separate `failure_kind` (`verdict_mismatch`, `corpus_insufficient`, `fault_missed`, `fault_maintenance`, `structure_or_independence`), and stale patterns (`fault_maintenance`) never mask or masquerade as fault detection.
  5. `check_independence` AST checks (including the shared regex-literal check) are **heuristic**: they catch obvious code/regex copying between `translator.py` and `reference.py`, not subtle shared semantic misunderstandings of `spec.md`.
  6. Once lowered to `.xry`, UNSAT certificates are still mechanically verified by `xiryu-kernel` (and the `.xry -> CNF` compiler remains calibrated by `tests/differential/`).
- **The gate alone is not what a `check --domain` verdict rests on:** each reported verdict additionally required per-instance agreement with `reference.py` (§3).
