# xiryu (犀龍)

**A hybrid formal verification framework where an Untrusted AI (the dragon, 龍) dynamically generates domain-specific specifications and proofs, while minimal, zero-dependency Trusted Kernels (犀, *sai*) mechanically audit every result.**

[日本語 README](README.ja.md) | [Architecture](docs/architecture.en.md) | [DSL Reference](docs/dsl-reference.en.md) | [Declarative DSFLs](docs/declarative-dsfl.en.md) | [Python DSFLs](docs/domain-dsl.en.md) | [Refinement](docs/refinement.en.md) | [AI Agent Skill](skills/xiryu/SKILL.md)

---

## Concept & Name Origin

Named after **Sairyu (犀龍)**, the dragon of the Izumi Kotarō legend of Azumino, Nagano, Japan. She is Kotarō's mother, who broke through the mountains with him to drain a lake and open the Azumino plain. The Sai River (犀川) is often said to be named after her, though other etymologies exist; one, for example, derives it from *sakigawa* (拆川, "the river where the mountains were split"), later pronounced *saigawa*. In the legend, Sairyu is a single dragon. xiryu borrows the two characters of the name as a metaphor for its two layers:
* **犀 (*sai*): `xiryu-kernel` & `xiryu-tt`.** Minimal (a few hundred lines each), zero-dependency Rust proof checkers forming the Trusted Computing Base (TCB), small enough to be audited line by line. Line counts (`wc -l`, including comments and blank lines): `xiryu-kernel/src/main.rs` has 626 lines, of which about 314 (lines 1–314) are the checker itself and the rest are Kani harnesses and unit tests; `xiryu-kernel/src/bin/xiryu-tt.rs` has 882 lines (its tests live in `xiryu-kernel/tests/`, not counted). Only parts of the DRAT kernel are formally checked, and `xiryu-tt` has no formal proof (see [Self-Verification](#self-verification--chain-of-trust)).
* **龍 (*ryū*, dragon): `xiryu-forge`.** Untrusted AI-assisted frontend that translates natural language requirements or domain specs across xiryu's **five language surfaces** into CNF / DRAT obligations or dependent-type proof terms:
  1. **Core `.xry`**: narrow-waist state-transition IR and direct specification language (`bmc`, `induction`, `ltl`, `ltl_complete`).
  2. **Declarative DSFLs (`.toml` + `.dsl`)**: **standard recommended** zero-Python domain layer (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, or custom `.toml`), dual-lowered to Path A (`.xry`) + Path B (`BSemantics`) and checked via 1-step DRAT translation validation (`domain_tv.py`) + explicit search.
  3. **Custom Python DSFLs (`domain_engine.py`, e.g. `domains/approval_flow/`)**: **canonical reference / escape hatch** for free-form domain syntax backed by an independent `reference.py` (`evaluate()` + `semantics()`) and 1-step DRAT TV (use declarative `workflow` / `.toml` DSFLs for standard project workflows).
  4. **Safety Refinement (`map.txt` / `refine`)**: stuttering simulation checks between `.xry` or declarative `.dsl` (`--domain` / `--design-domain` / `--req-domain`) specs, certified via DRAT by `xiryu-kernel`.
  5. **Dependent-Type `.xrytt` (`prove`)**: standalone dependent-type proofs **and** an active proof bridge (`prove --equiv` / `--implies [--domain ...]`, `xiryu-forge/tt_bridge.py`, `examples/poc_tt_bridge/macro_laws.xrytt`) machine-checking boolean and declarative macro laws in `xiryu-tt`.

By separating synthesis from verification (the **de Bruijn criterion** applied to AI), `xiryu` extracts mathematical certainty from untrusted AI outputs.

---

## Supported Formal Methods (v0.3)

| Method | Kernel | Capabilities |
| :--- | :--- | :--- |
| **Static Constraint Verification** | `xiryu-kernel` (DRAT) | RBAC policies, feature-flag conflicts, business rule consistency |
| **Bounded Model Checking (BMC)** | `xiryu-kernel` (DRAT) | State-transition safety within $K$ steps (every depth $0..K$ is checked) with shortest-depth counterexample traces |
| **k-Induction** | `xiryu-kernel` (DRAT) | **Infinite-step** safety proofs with `enum` and bounded `int` arithmetic (`+`, `-`, `<`, `<=`, `>`, `>=`, `==`, `!=`); a failed inductive step is reported `INCONCLUSIVE`, never as a proof or a violation |
| **Linear Temporal Logic (LTL)** | `xiryu-kernel` (DRAT) | Fair bounded & **unbounded** liveness (`eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`): `mode ltl` searches fair lassos within $N$ transitions; `mode ltl_complete` adds a DRAT-certified simple product-path completeness check for `INFINITE-STEP VERIFIED` proofs (`--auto-steps` finds `steps` automatically) |
| **Action Modeling & Modular Specs** | `xiryu-forge` (Tseitin CNF) | Full boolean expressions (`and`, `or`, `not`, `->`, `<->`, `()`, `true`, `false`), `var ==/!= var` & `enum ==/!= enum`, bounded `int` arithmetic/comparisons (symmetric out-of-range constant `SPEC ERROR`), `rule`/`assume`, `forbid`/`invariant`, `unchanged(...)` & positive top-level `havoc(...)`, `action name: guard => effect` with automatic frames, trailing `#` comments (whitespace-separated on `include`), and multi-file `include` / `check spec1.xry spec2.xry` |
| **Meta-Verification** | `xiryu-forge/mutator.py` & `declarative_meta.py` | Mutation testing of `.xry` (`rule`/`assume`/`trans`/`action`/fairness) and declarative `.dsl` (`meta --domain`: BFS reachability + guard/conjunct/`apply`-effect/config mutations, `# meta:allow-redundant`) to catch weak, redundant, or vacuous checks |
| **Safety Refinement** | `xiryu-forge/refine.py` + `xiryu-kernel` | Stuttering safety simulation between `.xry` or declarative `.dsl` specs (`refine [--domain D] [--design-domain D1] [--req-domain D2]`), enforcing 1-step DRAT TV on declarative sides and certifying obligations via DRAT |
| **Dependent-Type Theorem Proving & Bridge** | `xiryu-tt` + `tt_bridge.py` | Deductive proofs with `NatRec`/`EqRec` **plus** `prove --equiv` / `--implies [--domain D] [--name N] [-o OUT.xrytt]` synthesizing and kernel-checking nested-`NatRec` proofs for propositional boolean & algebraic declarative macro laws over independent boolean atoms (`<->` equivalence; statically-`Bool` `==`/`!=` rejecting chained `a == b == c` and unprefixed `state_or_flag` operands unless `flag:`-prefixed; flat associative `and`/`or`/`<->` chains excluded from the 64-level nesting cap; `examples/poc_tt_bridge/macro_laws.xrytt`) |
| **Declarative DSFLs (`.toml`, Recommended)** | `declarative_domain.py` + `declarative_templates/` | **Standard recommended** single-file pure-TOML DSLs (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`) with capture-avoiding α-renamed `[exprs.*]`/`[effects.*]`/`[properties.*]` macros, bounded `pool`s (quantifiers/`count`/parameterized actions), FIFO `queue`s, lossy/duplicating `bag`s, `bmc`/`induction`/`ltl`/`ltl_complete`, 1-step DRAT TV + explicit cross-check, plus fail-closed `xiryu domain extract` for Compose / Kubernetes (20-Kind passive allowlist + `apiVersion`-validated `--ignore-kind`) / Terraform configs |
| **Custom Python DSFLs (Escape Hatch)** | `domain_engine.py` + `domains/<name>/` | **Canonical reference / escape hatch** (`domains/approval_flow/` shipped; `VERIFIED` bounded up to `horizon` steps in BMC) for free-form syntax lowered to `.xry`, protected by a live/HMAC-cached differential (fixed + fresh seeds) and `faults.py` injection gate, independent `reference.py` evaluation, and per-instance 1-step DRAT translation validation (`domain_tv.py`) |

---

## Quick Start

### Prerequisites
* Rust (`cargo`)
* Python 3.10+
* CaDiCaL SAT solver (`brew install cadical` on macOS, `sudo apt install cadical` on Debian/Ubuntu)
  * xiryu looks for the solver in the `XIRYU_CADICAL` environment variable first, then for `cadical` on `PATH`
    (e.g. `export XIRYU_CADICAL=/opt/cadical/bin/cadical`). If it is not found, xiryu prints a one-line error and exits with code 2.

### 1. Build the Trusted Kernels

```bash
cd xiryu-kernel
cargo build
cd ..
```

Do this before running any `xiryu.py` command. `xiryu.py` uses only the debug binaries in `xiryu-kernel/target/debug/`
(a `--release` build alone is not enough); if they are missing it prints a one-line `[xiryu] ERROR` and exits with code 2.
Rebuild after every source update: before it gives a kernel any certificate or proof, each run asks it once for its
protocol (`xiryu-kernel --protocol` must print exactly `xiryu-kernel protocol 2`, `xiryu-tt --protocol` exactly
`xiryu-tt protocol 2`, exit 0). A binary built from older sources answers differently (the path-only kernel prints its
usage), and xiryu stops with `[xiryu] ERROR: kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build`
(exit 2) instead of reading a verdict from it.

### 2. Run Verification Examples

```bash
# Static RBAC verification                      -> VERIFIED, Detail: VERIFIED UP TO 0 STEPS (BMC), exit 0
python3 xiryu.py check examples/poc_rbac/policy.xry

# Workflow Bounded Model Checking (BMC)          -> VERIFIED, Detail: VERIFIED UP TO 3 STEPS (BMC), exit 0
python3 xiryu.py check examples/poc_approval/approval.xry

# Infinite-step safety proof (k-Induction)       -> VERIFIED, Detail: INFINITE-STEP VERIFIED (k-Induction), exit 0
python3 xiryu.py check examples/poc_retry/retry_limit.xry

# LTL livelock detection (intentionally buggy spec) -> VIOLATION with a lasso trace, exit 1
python3 xiryu.py check examples/poc_ltl/liveness_approval.xry

# Peterson's mutual exclusion safety & starvation-freedom (sharing peterson_model.xry via include)
python3 xiryu.py check examples/poc_peterson/peterson_safety.xry examples/poc_peterson/peterson_liveness.xry

# Auto-increase `steps` on INCONCLUSIVE / VACUOUS (fair_run) up to a ceiling (default 32)
python3 xiryu.py check --auto-steps examples/poc_peterson/peterson_liveness.xry

# Meta-verification (mutation testing; --depth N checks deeper BMC violations for induction)
python3 xiryu.py meta --depth 6 examples/poc_approval/approval.xry

# Dependent-type theorem proving & boolean/macro proof bridge -> VERIFIED (ALL THEOREMS QED), exit 0
# (`prove --domain` treats free identifiers in expanded macros as independent boolean atoms for algebraic flag/macro laws; one-hot `state_machine` invariants are checked via `check --domain`)
python3 xiryu.py prove examples/poc_theorem/add_zero.xrytt
python3 xiryu.py prove examples/poc_tt_bridge/macro_laws.xrytt
python3 xiryu.py prove --equiv "require_before(paid, approved)" "not paid or approved" --domain workflow --name req_before_law

# Stuttering safety refinement (.xry <-> .xry, or declarative .dsl via --domain / --design-domain / --req-domain)
python3 xiryu.py refine examples/refine/design.xry examples/refine/requirements.xry examples/refine/map.txt

# Forge .xry from natural language requirements and verify (calls a real LLM; exit code as for check)
python3 xiryu.py forge examples/poc_approval/requirements.md -o out.xry --llm-cmd "claude -p"

# Declarative DSFLs (Recommended: .toml, all 4 modes bmc/induction/ltl/ltl_complete, zero Python required)
python3 xiryu.py domain init ./my_flow.toml --template workflow
python3 xiryu.py domain check examples/declarative/peterson_dsl.toml
python3 xiryu.py check --domain examples/declarative/peterson_dsl.toml --auto-steps 20 examples/declarative/peterson_liveness.dsl
python3 xiryu.py domain check cluster && python3 xiryu.py domain check config_policy
python3 xiryu.py check --domain cluster examples/infra/rolling_deploy_safe.dsl examples/infra/outbox_network_safe.dsl
python3 xiryu.py domain extract auto examples/infra/fixtures/k8s_deploy_safe.yml -o extracted.dsl
python3 xiryu.py check --domain config_policy examples/infra/k8s_policy_safe.dsl
python3 xiryu.py meta --domain config_policy examples/infra/k8s_policy_safe.dsl
python3 xiryu.py domain new my_flow requirements.md --declarative --llm-cmd "claude -p"

# Custom Python DSFLs (Escape hatch / canonical reference: see docs/domain-dsl.en.md)
python3 xiryu.py domain check approval_flow
python3 xiryu.py domain verify approval_flow domains/approval_flow/examples/safe_workflow.aflow
python3 xiryu.py check --domain approval_flow domains/approval_flow/examples/safe_workflow.aflow domains/approval_flow/examples/purchase_safe.aflow
python3 xiryu.py domain new my_domain requirements.md --llm-cmd "claude -p"
```

### Results and exit codes

Read the status line (`[xiryu] Result: ...`), not only the exit code.

| Command | Status | Exit | Meaning |
| :--- | :--- | :---: | :--- |
| `check`, `forge` | `VERIFIED` | 0 | Every UNSAT certificate was accepted by `xiryu-kernel`. The `Detail:` line states the scope: `VERIFIED UP TO N STEPS (BMC)` = no forbidden state (`forbid` / negated `invariant`) is reachable within N transitions; `INFINITE-STEP VERIFIED (k-Induction)` = safety at any depth; `NO LASSO WITHIN N STEPS (bounded LTL)` = no fair lasso within N transitions (bounded); `INFINITE-STEP VERIFIED (complete LTL, steps=N)` = no fair counterexample of any length (simple product-path completeness), under the `rule`/`assume` and fairness assumptions; deadlocking runs are never counterexamples. |
| | `VIOLATION` | 1 | Counterexample trace starting from `init` (solver model; before it is used it must assign every CNF variable exactly once and satisfy every clause, but it is not kernel-checked). BMC / k-induction traces end at the shallowest violating step. LTL traces have exactly N transitions (the requested bound, not necessarily the shortest lasso); the last step equals the `[LOOP START]` step. |
| | `SPEC ERROR` | 2 | Invalid `.xry`: one line `[xiryu] SPEC ERROR: <file>:<line>: <msg>` (or `line N: <msg>` from stdin, with 1-based line number when tied to a directive) on stderr, nothing verified. (`forge` prints `[forge] Generated .xry is invalid: ...` instead.) |
| | `ERROR` | 2 | Missing CaDiCaL / kernel, unreadable input file, or a tool failure: CaDiCaL cannot be started, exits with a code other than 10/20, writes non-UTF-8 output, answers SAT with a missing, contradictory or clause-falsifying model, or answers UNSAT without a proof file; a kernel cannot be started, is killed by a signal or exits with an unexpected code. One line `[xiryu] ERROR: <msg>` on stderr, no `Result:` line. `forge` uses the same line for an unreadable requirements file, an unwritable `-o` file, an empty or unparsable `--llm-cmd`, and an LLM command that is not found, fails or writes non-UTF-8 output (on stdout or stderr). |
| | `INCONCLUSIVE` | 3 | `induction`: no violation within `steps` from `init` (kernel-certified), but the inductive step failed (CTI trace whose Step 0 may be unreachable; add helper `invariant` / `forbid` lines or increase `steps`). `ltl_complete`: no fair lasso within `steps`, but a simple product path of length `steps` still exists (increase `steps`). |
| | `VACUOUS` | 3 | The `init` + `rule`/`assume` constraints are contradictory (kernel-certified UNSAT at step 0), or, in `ltl` / `ltl_complete`, no fair infinite run with N transitions exists from `init` (fairness that cannot hold, every run deadlocks, or N too small; kernel-certified). Any VERIFIED would be meaningless. |
| | `REJECTED` | 4 | `xiryu-kernel` refused the solver's UNSAT certificate (of a verification phase or of the vacuity check): the proof does not establish UNSAT, or the proof/CNF does not parse (kernel exit 1 or 2). No conclusion either way. |
| `check --domain`, `domain verify` | as `check`, plus: | | A verdict is printed only when the translator's `.xry` passes the 1-step translation validation against `reference.py`'s semantics (`Detail:` `1-step translation validated (DRAT-certified; ...)`) and/or the independent `reference.py` search agrees (`cross-checked by independent reference: <STATUS>`). Every result has a mandatory line `[xiryu] Assurance: <level> (...)`: `translator+semantics+evaluate` (normal), `translator+evaluate` (translation validation not applied), `translator+semantics` (reference over budget, see below), `none` (not a verdict). |
| | `VERIFIED (2-implementation agreement; explicit reference skipped)` / `VIOLATION (...)` | 0 / 1 | Weaker verdict: `reference.py`'s explicit search was over budget, so only the translator and `reference.py`'s `semantics()` agree (translation validation passed); a mistake both make the same way is not caught. `[xiryu] Assurance: translator+semantics (...)`. Given only for specs within the sizes the gate exercised (`domain.json` `coverage`), and never with `--require-reference`. |
| | `INCONCLUSIVE` with `[xiryu] Assurance: none` | 3 | Reference over budget and translation validation passed, but the spec is larger than the gate's size envelope or `--require-reference` was given: not a verdict. |
| | `ERROR: DOMAIN MISMATCH: ...` | 2 | `translator pipeline=A, reference=B` (verdicts differ) or `1-step translation validation failed ...` (the lowered transition system differs, with a domain-level witness `s`, `s'`): no verdict (a bug in `translator.py` and/or `reference.py`). Also exit 2 if the live gate fails or the reference crashes. |
| | `ERROR: ... no verdict ... could not confirm within its budget` | 2 | `reference.py` exceeded `--reference-timeout` (default 60 s) or `--reference-memory` (default 2048 MiB) and translation validation did not pass (or is not available). With a passing one see the two rows above. |
| `meta` | `[meta] ...` lines | 0 / 1 / 2 (or 3 / 4 with `--domain`) | `.xry`: each `rule` / `assume` / `trans` / `fair` / `weak_fair` / `strong_fair` line deleted, each `action` guard replaced by `true`. 0: base spec VERIFIED, `>= 1` mutant, and every mutant `VIOLATION` (`PASS (caught)`). 1: base not VERIFIED (`FAIL`), no mutant generated (`FAIL`), or a mutant still VERIFIED (`WARN`) or `UNDECIDED`. 2: SPEC ERROR / ERROR. With `--domain` (declarative `.toml` DSFLs): runs BFS reachability + guard/conjunct/`apply`-effect/constraint/config mutations (`ASSUME-REQUIRED` is an informational audit flag exiting `0` even under `--strict` when `survived == 0`; honors preceding or trailing `# meta:allow-redundant[:all]`; see [docs/declarative-dsfl.en.md](docs/declarative-dsfl.en.md)). |
| `refine [--domain D] [--design-domain D1] [--req-domain D2] <design> <req> <map.txt>` | `REFINES` / `REFINEMENT VIOLATION` / error | 0 / 1 / 2 | Check [stuttering safety refinement](docs/refinement.en.md) across `.xry` or declarative `.dsl` specs (running 1-step DRAT TV on declarative specs first) with kernel-checked DRAT proofs or a domain-formatted replayed counterexample (Python DSFLs exit 2). |
| `prove` | `VERIFIED` | 0 | Standalone `<proof.xrytt>`: every `(def ...)` type-checked in `xiryu-tt`. Proof bridge (`--equiv` / `--implies <lhs> <rhs> [--domain D] [--name N] [-o OUT.xrytt]`): synthesized nested-`NatRec` proof certified by `xiryu-tt` (`QED [<name>]`; prelude-colliding parameter names α-renamed; `--domain` treats free identifiers in expanded macros such as `require_before(paid, approved)` as independent propositional boolean atoms for algebraic flag/macro identities, whereas mutually-exclusive `state_machine` one-hot state constraints are verified by `check --domain`). |
| | `REJECTED` | 1 | Standalone: a def did not type-check or the file did not parse (earlier `QED [name]` lines are still printed). Proof bridge (`--equiv` / `--implies`): formulas are not equivalent / implication fails (`Counterexample: ...`). |
| | `ERROR` | 2 | Missing `xiryu-tt`, unreadable/unwritable file, invalid bridge flags/expressions (`> 6` free boolean parameters, true nesting depth `> 64` — flat associative `and`/`or`/`<->` chains do not count toward the 64-level cap — inline `#` comments or control/newline chars in CLI inputs, chained `==`/`!=` (`a == b == c`), untyped/non-boolean `==`/`!=` such as `x == y`, unprefixed `state_or_flag` macro arguments unless prefixed with `flag:`, or `state`/`enum` comparisons — use `<->` for unconstrained boolean equivalence — or Python DSFL passed to `--domain`), or `xiryu-tt` killed by a signal / exiting with a code other than 0 or 1. |

Command-line usage errors (argparse) also exit 2.

Every input file is read exactly once and the verdict is about exactly those bytes: `check`, `meta` and `prove` also work on a pipe (`... | python3 xiryu.py prove /dev/stdin`); `meta` verifies and mutates the same snapshot; `prove` gives `xiryu-tt` a private read-only copy of the bytes it read. For each UNSAT claim the runner pipes the compiled CNF bytes it holds in memory to the kernel's stdin (`xiryu-kernel - proof.drat`), only after the binary has answered the `--protocol` handshake (an older path-only kernel would open a file named `-` instead), so no file (the solver's input or any other) is reopened as the formula and rewriting files cannot change what is certified. The DRAT proof is still a file the kernel reads after the solver exits; it is untrusted by definition, and a modified proof can only be refused, not make a satisfiable CNF pass. Remaining trust assumptions: the kernel binary in `xiryu-kernel/target/debug/` and the Python runner that compiles and pipes the CNF are not tampered with (CaDiCaL runs as the same user and is not sandboxed), and the `.xry`-to-CNF translation (Python, untrusted) is not certified: a kernel-accepted proof certifies only that this CNF is UNSAT. `forge` writes the generated spec to `-o` as the UTF-8 bytes of exactly the text it verified.
For **DSFLs** (`domains/<name>/`), there is no trusted persisted `.gate.json` inside the repository: `domain verify` and `check --domain` accept one or more spec paths, fix `PYTHONHASHSEED=0` when invoked via `xiryu.py`, and run the acceptance gate once per invocation (`--no-cache` forces a live run every time; by default, after a gate pass in which domains conform statically via AST and dynamically via `sys.addaudithook` across the gate and cached per-spec runs to the pure stdlib allowlist — `__future__`, `re`, `difflib`, `dataclasses`, `collections`/`collections.abc`, `itertools`, `functools`, `math`, `string`, `typing`, `enum`, `heapq`, `bisect`, `copy`, `fractions`, `hashlib`, `json` `loads`/`dumps`, and explicitly seeded `random.Random(seed)`, with no `open`/`os`/`pathlib`/`io`/`sys`/`time`/`datetime`/`id`/reflection, and modules used only through public, non-module API (a guard against accidental impurity, not deliberately obfuscated access) — and pass both the baseline 8-seed verdict determinism probe (**Phase 1**: `PYTHONHASHSEED=0..7`, `30 s` per-seed timeout, where any mismatch or timeout **fails the gate**), a cache-only extended multi-layout probe when caching is eligible and baseline audit passes (**Phase 2**: 8 parallel processes across `PYTHONHASHSEED=0..7` with 1 initial load plus 3 fill-then-fragment scrambled-heap reloads each = 32 layouts, bounded by a fixed `3.0 s` per-child CPU budget regardless of core count and scaled wall timeout, over all shipped examples and fixed/fresh generated specs — excluding `faults.py`, `evaluate(mutant=...)`, position mutants, and CLI-only formatting — comparing `translate()`, `evaluate()`, and canonicalized `semantics()`, where any sorted-line string difference in `translate()` [not only line reordering, including comments or within-line order] or canonical `semantics()` difference triggers parent SAT/Rust verdict fallbacks capped by a `2.0 s` parent comparison budget fail-closed on missing raw data, and any Phase 2 mismatch, `3.0 s` child CPU budget overrun [so domains with heavy per-spec evaluation are not cached without changing gate pass/fail], wall timeout, `2.0 s` parent comparison budget overrun, or incomplete child skips caching cleanly without changing gate pass/fail; this sample-based check is **not complete** — measured `3/45` cached on `poc_addr_set` (`3/32` of gate-passed), `0/45` on `poc_addr_repr` (`0/22` of gate-passed), and `1/48` on `byp_*` — though warm runs still perform full per-spec cross-checks so the impact of a miss is limited to caching a flaky domain unless both sides drift the same way), and in-process repeatability checks, a passing record may be reused within a 24 h TTL from a user-local HMAC-SHA256 cache under `$XIRYU_CACHE_DIR` / `$XDG_CACHE_HOME/xiryu/gate_cache` / `~/.cache/xiryu/gate_cache` with dir `0700` and secret `hmac.key` `0600`, keyed over all regular files in `domains/<name>/`, `xiryu-forge/` + `xiryu.py`, native ELF/Mach-O `xiryu-kernel`/`cadical`/`python` binaries and resolved dynamic shared libraries (`ldd`/`otool`), Python version/platform, `PYTHONHASHSEED=0`, gate parameters, and curated runtime env vars `XIRYU_CADICAL`/`PYTHON*`/`LD_*`/`DYLD_*`/`LC_ALL`/`LC_CTYPE`/`LANG`/`ASAN_OPTIONS`/`UBSAN_OPTIONS`/`TSAN_OPTIONS`/`MALLOC_OPTIONS`/`GLIBC_TUNABLES`; symlinks, wrapper scripts, disallowed imports/builtins/reflection, runtime purity violations, non-`0` `PYTHONHASHSEED`, or loose permissions skip caching with `[domain] Gate cache skipped:` on stderr while still running the live gate; cached hits print `cached`, UTC timestamp, and seeds on stderr and do not roll a new `fresh_seed`; note HMAC protects against external tampering with hashed files or forging cache JSON without the key, not intentionally malicious domain Python reading `hmac.key` as the same OS user or C extensions bypassing Python hooks), and read domain files into memory once up front whenever there are no symlinks (symlinked domains skip caching and read per file at gate start). When multiple specs are given (`check` or `check --domain` / `domain verify`), `stderr` holds invocation-level messages (plus `--auto-steps` step-progress lines if used) while `stdout` prints each spec's `=== <escaped path> ===` block with its verdict or `[xiryu] SPEC ERROR:` / `[xiryu] ERROR:` right underneath, followed by `[xiryu] Summary: exit <code> <STATUS>: <escaped path>` lines; the overall exit code is `max(code_i)` across specs. **Each spec is always verified twice on the same text** — by the translator pipeline (`.xry` → CaDiCaL → `xiryu-kernel`) and by the independently written explicit-state `reference.py` — and a verdict is printed only if they agree (Detail: `cross-checked by independent reference: VERIFIED`). Disagreement exits `2` with `DOMAIN MISMATCH: translator pipeline=..., reference=...`. In addition, **per-instance 1-step translation validation** proves, with SAT + DRAT certified by the unchanged `xiryu-kernel`, that the translator's `.xry` for this input is 1-step equivalent (Init, assumptions, each transition separately, bad states, same horizon) to the symbolic semantics that `reference.py` builds from the same text with its **own** parser; a difference exits `2` with `DOMAIN MISMATCH: 1-step translation validation failed ...` and a witness `(s, s')` in domain terms. This removes the state-count wall, at a price: if the reference's explicit search exceeds its budget (`--reference-timeout`, default 60 s; `--reference-memory`, default 2048 MiB), the verdict is still printed when translation validation passed and the spec is within the sizes the gate exercised (`domain.json` `coverage`), but labelled as a **weaker 2-implementation verdict** (`[xiryu] Result: VERIFIED (2-implementation agreement; explicit reference skipped)`, `[xiryu] Assurance: translator+semantics (...)`): it rests on the translator and `semantics()` agreeing, so a mistake the two AI-written programs make the same way is not caught. `--require-reference` refuses such verdicts (`INCONCLUSIVE`, exit 3), as does a spec larger than the gate's size envelope; without a passing translation validation there is no verdict (exit 2), never a translator-only verdict. For `VIOLATION`, the shallowest violating step must agree too, and the printed counterexample is the reference's own path in domain terms (the unconfirmed `.xry` trace is hidden unless `--verbose` is passed). In domain mode exit `0`/`1` only ever comes from such a checked verdict (see its `Assurance:` line): domain `SPEC ERROR` includes `<file>:<line>:` and `did you mean` suggestions when available; exceptions and `SystemExit` / `KeyboardInterrupt` raised by domain code exit `2`, and a gate worker killed by domain code (e.g. `os._exit`) fails the gate; deliberately malicious domain code that ends or patches the CLI process itself (e.g. `os._exit(0)` inside `translate()`) is out of scope, as there is no sandbox. `--emit-xry` is written only with a verdict. So a domain `VERIFIED` means "on this input, the lowered `.xry` is proved to have the same 1-step semantics as the independently parsed reading of `spec.md`, and/or the independent explicit search agrees, within the language's bound (`approval_flow`: `horizon` steps)"; the `Assurance:` line says which. Trusted beyond the kernel: `bmc_compiler`'s multi-step unrolling (as before), the generic Side B CNF encoder and the correspondence check (`xiryu-forge/domain_tv.py`). The live gate also checks `reference.py`'s `semantics()` against its `evaluate()` (same verdict and shallowest violating step) on every example and generated program, including programs at the language's size limits, and requires the translator to pass translation validation on all of them; a domain's `domain.json` can make translation validation required (the shipped `approval_flow` does), so a translation that escapes it is refused. Remaining risks: the translator and `reference.py` can share the same misreading of `spec.md` (translation validation cannot see that); when the explicit search is over budget, a wrong verdict needs the translator and `semantics()` to make the same mistake — a correlated error of two independently written AI programs that the gate's sample-based comparison of `semantics()` with `evaluate()` cannot rule out (hence the label); DSLs whose translation needs auxiliary state are not covered by translation validation; and all domain code is AI-written Python run locally. `domain new` writes `reference.py` in a separate LLM call that never sees `translator.py`. Passing the gate is **not** a formal proof that `translator.py` is bug-free on arbitrary inputs: it establishes only zero discrepancies against the independent `reference.py` oracle across shipped examples plus fixed-seed and fresh-seed `generator.py` runs, translator-independent corpus sufficiency (`>= 3` verdict-changing programs per listed value/position/context/boundary semantic mutant in `reference.py`'s `SEMANTIC_MUTANTS` — not covering arbitrary multi-element interactions or unlisted semantics), and detection of the **specific faults listed in `faults.py`** (source replacements or `.xry` output transforms, with `failure_kind` separating `fault_maintenance` from `verdict_mismatch` and `fault_missed`); the AST/regex independence check is heuristic, `approval_flow` (`mode bmc`) `VERIFIED` is bounded up to `horizon` steps, and running the gate / `domain new` executes AI-generated Python modules locally without sandboxing (see [docs/domain-dsl.en.md](docs/domain-dsl.en.md)).

### 3. Run the Tests

The test suite uses only the Python standard library (`unittest`). Build the kernels first, then run from the repository root:

```bash
# Parallel stdlib runner (recommended)
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --fast                  # fast suite (skips test_domain_dsl, test_domain_tv)
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py -p "test_domain_tv.py"   # translation validation integration suite
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py                         # full suite (all tests)

# Or run standard unittest discovery directly
python3 -m unittest discover -s tests -v
```

`tests/run_tests.py` runs tests in parallel across CPU-pinned worker subprocesses (`-j N` to set workers, `-k SUBSTR` to filter by test ID). Tests that need CaDiCaL are skipped (with a message) if it cannot be found via `XIRYU_CADICAL` or `PATH`; tests that need the kernels are skipped if `cargo build` has not been run. `forge` tests use a fake local LLM script and never call a real LLM.

The Rust kernels have their own unit and CLI tests (no extra dependencies):

```bash
cd xiryu-kernel
cargo test
```

The CaDiCaL round-trip test in `cargo test` is skipped (with a `SKIP:` message) if CaDiCaL is not found; set `XIRYU_REQUIRE_CADICAL=1` to make it fail instead.

GitHub Actions CI (`.github/workflows/ci.yml`) runs `cargo build` + `XIRYU_REQUIRE_CADICAL=1 cargo test`, `python3 tests/run_tests.py --fast`, `python3 tests/run_tests.py -p "test_domain_tv.py"`, and `domain check` across all 9 built-in and declarative gates on every `push` to `main` and `pull_request`, plus a `full-suite` job running `python3 tests/run_tests.py` on `push` to `main` and `workflow_dispatch`.

---

## Self-Verification & Chain of Trust

1. **Architecture Self-Check:** `python3 xiryu.py check examples/self_verify/xiryu_arch.xry` (VERIFIED UP TO 2 STEPS; an abstract model of the trust chain, and `meta` on it catches every `rule`/`trans` line)
2. **Bounded checks of the RUP core (Kani):** `cd xiryu-kernel && cargo kani`
   (tested with Kani 0.68.0 / CBMC 6.11.0; install with `cargo install --locked kani-verifier && cargo kani setup`).
   Three harnesses check only `is_rup` (the unit-propagation check of one proof step), at small bounds:
   * `prove_is_rup_safety_and_bounded_soundness`: 3 variables, 2 clauses of 2 literals, a 2-literal target;
     if `is_rup` accepts, the target holds in every assignment that satisfies the clauses.
   * `prove_is_rup_sound_3v_3c_2l`: the same property for 3 variables, 3 clauses of up to 2 literals and a target of up to 2 literals.
   * `prove_is_rup_no_panic_arbitrary_literals`: arbitrary `i32` literals (including 0 and `i32::MIN`) with 3 variables;
     no panic or out-of-bounds access, and a target with an out-of-range literal is never accepted.

   Kani also checks for panics and arithmetic overflow in the code these harnesses reach. It does **not** cover `verify()`
   (the add/delete loop), the CNF/DRAT parsers, `main`, or `xiryu-tt`; those are covered by tests only (`cargo test`).
   Memory: plain `cargo kani` runs the harnesses one at a time; keep it that way (do not pass `-j`). Running them in
   parallel used up to about 82 GB of RAM; a sequential run took about 3 minutes under a 25 GB virtual-memory limit.
3. **Mathematical Soundness Proof (Lean 4, zero `sorry`):** `cd xiryu-proof && lean XiryuSoundness.lean`
   (the toolchain is pinned in `xiryu-proof/lean-toolchain` to `leanprover/lean4:v4.36.0`; with elan, run it from that directory so the pin applies).
   It proves soundness of the abstract DRAT/RUP checker (a valid proof implies the CNF is UNSAT) and of a Lean model of the
   implementation-level algorithm. It does not cover the CNF/DRAT parsers or the `.xry` compiler, and the link between the Lean
   model and the Rust code is informal (see [`xiryu-proof/MODEL_GAP.md`](xiryu-proof/MODEL_GAP.md)).

`xiryu-kernel` checks DRAT proofs using RUP steps only; RAT steps are not supported. This affects completeness (a valid proof
that needs RAT would be `REJECTED`), not soundness. CaDiCaL's proofs for xiryu's CNFs have been accepted in the test suite.

### Encoder Trust Boundary & Differential Testing

`xiryu-kernel` guarantees that a **compiled CNF** is UNSAT; it does not check that `.xry` was translated faithfully by the untrusted Python compiler (`xiryu-forge/bmc_compiler.py`). To test the encoder itself against an independent explicit-state oracle (`tests/differential/reference.py`, with Tarjan/Emerson-Lei fair-SCC checking):

```bash
# Built-in pure-Python CDCL differential tests (runs even without CaDiCaL)
python3 -m unittest tests/test_encoder_differential.py -v

# Differential-check a single .xry spec against the explicit-state oracle (requires CaDiCaL)
python3 tests/differential/run_diff.py --spec examples/poc_peterson/peterson_safety.xry

# Randomized differential fuzzing + fault-injection calibration (requires CaDiCaL)
python3 -m unittest discover -s tests/differential -v
python3 tests/differential/calibrate.py --count 2000 --seed 3
```

---

## Using xiryu from AI Agents

`skills/xiryu/` bundles a skill definition (`SKILL.md` plus references) for AI agents such as Claude Code. Place it at `.claude/skills/xiryu` and the agent can autonomously run formal verification of requirements and theorem proving.

---

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
