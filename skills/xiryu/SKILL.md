---
name: xiryu
description: Formal verification and theorem proving with xiryu (犀龍). Use when checking requirements, RBAC/business rules, state-transition workflows (approval flows, retries, UI states), or server/infrastructure configurations (Docker Compose, Kubernetes, Terraform via domain extract, pools, bounded queues/bags) for safety violations (bmc / k-induction), stuttering safety refinement (refine across .xry or declarative .dsl specs), or livelocks (ltl / ltl_complete), when creating or checking Domain-Specific Formal Languages (DSFLs — standard zero-Python declarative TOML schemas via domain init / check / verify / new --declarative / extract, or escape-hatch Python packages under domains/), when auditing .xry or declarative .dsl specs for vacuity, dead states/actions, or weak guards with mutation testing (meta / meta --domain), or when writing and machine-checking .xrytt dependent-type proofs and boolean/macro equivalence or implication laws (prove / prove --equiv / prove --implies). Covers check/domain/meta/refine/prove/forge, all 5 language surfaces, and how to interpret VERIFIED / VIOLATION / REFINES / INCONCLUSIVE / VACUOUS / REJECTED / SPEC ERROR and Assurance levels without overclaiming.
---

# xiryu (犀龍)

xiryu unifies **five language surfaces** around two minimal, zero-dependency Rust TCB kernels (`xiryu-kernel`, ~314-line RUP/DRAT checker, and `xiryu-tt`, dependent-type checker):
1. **Core `.xry`**: narrow-waist finite-state transition IR and direct spec language (`bmc`, `induction`, `ltl`, `ltl_complete`), solved by CaDiCaL with every UNSAT proof certified by `xiryu-kernel`.
2. **Declarative DSFLs (`.toml` + `.dsl` — Standard Recommended)**: zero-Python high-level domain layer (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, or custom `.toml`), dual-lowered to Path A (`.xry`) + Path B (`BSemantics`) with kernel-certified 1-step DRAT translation validation (`domain_tv.py`) + explicit search.
3. **Custom Python DSFLs (`domains/<name>/`, `domain_engine.py` — Canonical Reference / Escape Hatch)**: free-form domain syntax (e.g. `domains/approval_flow/`) backed by an independent `reference.py` (`evaluate()` + `semantics()`) + 1-step DRAT TV; prefer declarative `workflow` / `.toml` DSFLs for standard project workflows.
4. **Refinement (`map.txt` / `refine`)**: stuttering safety simulation between two `.xry` or declarative `.dsl` (`--domain` / `--design-domain` / `--req-domain`) specs, certified via DRAT by `xiryu-kernel`.
5. **Dependent-Type `.xrytt` (`prove`)**: standalone dependent-type proofs (`NatRec`, `EqRec`) **and** an active proof bridge (`prove --equiv` / `--implies [--domain ...] [--name ...] [-o OUT.xrytt]` via `tt_bridge.py`, plus `examples/poc_tt_bridge/macro_laws.xrytt`) machine-checking boolean and declarative macro laws in `xiryu-tt`.

Use xiryu to find counterexamples and back claims with a mechanical checker result instead of your own reasoning.

## 0. Locate and prepare the install (do this first)

xiryu is not on PATH. It is a checkout containing `xiryu.py`, `xiryu-forge/` and `xiryu-kernel/`.
`XIRYU_HOME` is this skill's convention (xiryu itself does not read it); ask the user for the path if it is not set.

```bash
# expect-exit: 0
# expect-stdout: [xiryu] Result: VERIFIED
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}"   # the dir that contains xiryu.py
(cd "$XIRYU/xiryu-kernel" && cargo build -q)                   # builds target/debug/xiryu-kernel and xiryu-tt
[ -n "${XIRYU_CADICAL:-}" ] || command -v cadical              # CaDiCaL: $XIRYU_CADICAL, else `cadical` on PATH
python3 "$XIRYU/xiryu.py" check "$XIRYU/examples/poc_approval/approval.xry"   # spec paths are relative to YOUR cwd
```

Only `$XIRYU/xiryu-kernel/target/debug/` is used (a `--release` build is not). Missing tools give one line
`[xiryu] ERROR: ...` and exit 2 — see `references/troubleshooting.md`.

## 1. Commands

| Command | Purpose |
| :--- | :--- |
| `python3 "$XIRYU/xiryu.py" check [--auto-steps [MAX]] [--domain NAME_OR_TOML] [--emit-xry PATH] [-v\|--verbose] [--no-cache] [--reference-timeout S] [--reference-memory MiB] [--require-reference] <spec> [more ...]` | Verify specs (`.xry` directly, or via a Python DSFL under `domains/<name>/`, a declarative `.toml` schema path, `domains/<name>/domain.toml`, or built-in template `workflow` / `state_machine` / `protocol` / `cluster` / `config_policy`). Python DSFLs run the acceptance gate (live or HMAC-cached unless `--no-cache`), check each spec with both the translator pipeline and `reference.py`, and prove the `.xry` 1-step equivalent to `semantics()`; gate failure or `DOMAIN MISMATCH` exits 2; reference over budget gives only a labelled 2-implementation verdict (`translator+semantics`), and only if TV passed and the spec is within the gate's size envelope (else `INCONCLUSIVE` exit 3, or exit 2 without TV); `--require-reference` refuses TV-only verdicts. Declarative `.toml` DSFLs lower through Path A (`.xry`) + Path B (`BSemantics`), run 1-step DRAT TV + explicit search across `bmc`/`induction`/`ltl`/`ltl_complete`. `--auto-steps` applies only to `induction` / `ltl_complete` (exit 2 on `mode bmc` domains such as `approval_flow`) |
| `python3 "$XIRYU/xiryu.py" domain list / init / check / verify / new / extract` | Manage DSFLs: list domains & declarative templates, scaffold declarative `.toml` schemas (`domain init`), run acceptance/example gates (`domain check`), verify specs (`domain verify`), LLM-synthesize (`domain new`, or `domain new --declarative` for pure TOML), or extract Compose/K8s/Terraform configs into `.dsl` (`domain extract`) — see `references/domain-dsl.md` |
| `python3 "$XIRYU/xiryu.py" meta [--depth N] <spec.xry>` or `python3 "$XIRYU/xiryu.py" meta --domain NAME_OR_TOML [--depth N \| --auto-steps [MAX]] [--jobs N] [--strict] [--verify-mutants-tv] [--no-reachability] <spec.dsl>` | Mutation test: on `.xry`, delete each `rule`/`assume`/`trans`/fairness line and set each `action` guard to `true` (`--depth N`: BMC re-check on induction `INCONCLUSIVE`). With `--domain` (declarative `.toml` DSFLs only), runs Base Verification Gate (1-step DRAT TV + explicit cross-check; `--depth`/`--auto-steps` ignored in fixed-bound `bmc`/`ltl`), pre-mutation BFS reachability sanity pass (`DEAD STATE (within <steps> steps)` / `DEAD ACTION (within <steps> steps)` in `bmc`, `is unreachable` / `can never fire` otherwise; skip with `--no-reachability`), and parallel pre-expansion domain mutations respecting `[keywords]` and trailing `#` comments (`when`/`=>` guard drop & conjunct drops, `apply` effect invocations, `deny`/`assume`/`rule`/`fair*`/`kind="assume"` macro removal, extracted config flag flips & `cfg_*_replicas` decrement) |
| `python3 "$XIRYU/xiryu.py" refine [--domain D] [--design-domain D1] [--req-domain D2] <design> <requirements> <map.txt>` | Check stuttering safety refinement between `.xry` or declarative `.dsl` specs (pure `.xry`, both declarative, or mixed `.dsl` <-> `.xry`; runs 1-step DRAT TV on declarative specs first and formats counterexamples with domain labels; Python DSFLs exit `2`; see `docs/refinement.en.md`) |
| `python3 "$XIRYU/xiryu.py" prove <proof.xrytt>` or `python3 "$XIRYU/xiryu.py" prove (--equiv \| --implies) "<lhs>" "<rhs>" [--domain D] [--name NAME] [-o OUT.xrytt]` | Type-check every `(def ...)` in `<proof.xrytt>` with `xiryu-tt`, or synthesize and `xiryu-tt`-certify a nested-`NatRec` equivalence/implication proof over up to 6 free boolean parameters (true nesting depth `<= 64` with flat associative `and`/`or`/`<->` chains excluded, α-renaming prelude-colliding binders; use `<->` for unconstrained boolean equivalence — `==`/`!=` require both sides statically `Bool` and reject chained `a == b == c` and unprefixed `state_or_flag` arguments without `flag:`; expands declarative `[exprs.*]` and propositional `[properties.*]` macros when `--domain` is passed, treating free identifiers as independent propositional boolean atoms) |
| `python3 "$XIRYU/xiryu.py" forge <requirements.md> [-o out.xry] [--llm-cmd "CMD"]` | Pipe a prompt + requirements to an LLM CLI (default `claude -p`), write its output as `.xry`, then `check` it |

There are no other flags. `forge` calls a real LLM by default; only run it if the user wants that,
and review the generated spec yourself — it is untrusted output.

## 2. Results and exit codes — quote the status line, not just the exit code

With several specs in one `check` (plain or `--domain`), each spec's result or error goes under `=== <path> ===` on stdout (also `SPEC ERROR` / `ERROR`, which go to stderr for a single spec), followed by one `[xiryu] Summary: exit <code> <STATUS>: <path>` line per spec. The exit code is the maximum over specs, so a `SPEC ERROR` (2) can hide behind a `VACUOUS`/`INCONCLUSIVE` (3): read the Summary lines, not just the exit code. `-v`/`--verbose` and `--no-cache` are domain-only (see `references/domain-dsl.md`).

| Command | Status | Exit | Meaning |
| :--- | :--- | :---: | :--- |
| check / forge | `VERIFIED` | 0 | Kernel accepted every UNSAT proof. Scope is in `Detail:`: `VERIFIED UP TO N STEPS (BMC)`, `INFINITE-STEP VERIFIED (k-Induction)`, `NO LASSO WITHIN N STEPS (bounded LTL)`, `INFINITE-STEP VERIFIED (complete LTL, steps=N)` |
| | `VIOLATION` | 1 | Counterexample trace from `init` (solver model checked against every CNF clause, not kernel-checked); ltl traces have exactly N transitions, not necessarily the shortest lasso |
| | `SPEC ERROR` (stderr) | 2 | Invalid `.xry` (`SPEC ERROR: <file>:<line>: ...`); nothing verified (`forge`: `[forge] Generated .xry is invalid: ...`) |
| | `ERROR` (stderr) | 2 | Missing cadical/kernel, unreadable file, solver/kernel failure (bad exit, invalid SAT model, killed); forge: unreadable requirements, unwritable `-o`, empty `--llm-cmd`, LLM command not found/failed |
| | `INCONCLUSIVE` | 3 | induction: nothing bad within `steps`, but the inductive step failed; trace = CTI (add helper `invariant` / `forbid` or raise `steps`). ltl_complete: no fair lasso within `steps`, but completeness not reached; raise `steps` |
| | `VACUOUS` | 3 | `init` + `rule`/`assume`s contradictory, or (ltl modes) no fair infinite run within `steps` (kernel-certified): VERIFIED would be meaningless |
| | `REJECTED` | 4 | Kernel refused the solver's proof: no conclusion either way |
| check --domain / domain verify | `ERROR: DOMAIN MISMATCH: translator pipeline=A, reference=B` or `ERROR: DOMAIN MISMATCH: 1-step translation validation failed ...` (stderr) | 2 | The translator pipeline and the independent `reference.py` disagree on this spec (verdict, or the lowered transition system itself, with a domain-level witness): no verdict (DSFL bug) |
| | `VERIFIED` / `VIOLATION` + `[xiryu] Assurance: <level> (...)` | 0 / 1 | Quote the Assurance line: Python DSFLs = `translator+semantics+evaluate` (normal), `translator+evaluate` (no TV), `translator+semantics` (**weaker**: reference over budget, Result reads `VERIFIED (2-implementation agreement; explicit reference skipped)`); Declarative DSFLs = `declarative+tv+explore` (1-step DRAT TV + explicit search agreed) or `declarative+tv` (**TV-only**: explicit search skipped/over budget, Result reads `... (TV-only; explicit search skipped)`) |
| | `INCONCLUSIVE` + `[xiryu] Assurance: none` | 3 | Python DSFL over budget outside the gate's size envelope or `--require-reference`; or Declarative DSFL over budget under `--require-reference`, k-induction CTI / incomplete LTL, or bounded `mode ltl` when an infinite counterexample exists beyond `steps` (not a verdict) |
| | `ERROR: ... no verdict ... could not confirm within its budget` | 2 | Reference exceeded `--reference-timeout` (60 s) / `--reference-memory` (2048 MiB) and translation validation did not pass: not verified |
| meta | `[meta] PASS` / `WARN` / `UNDECIDED` / `FAIL` | 0 / 1 / 2 | `.xry`: 0 only if base VERIFIED, at least one mutant, and every mutant VIOLATION; 2 on SPEC ERROR / ERROR |
| meta --domain | `PASS (caught)` / `ASSUME-REQUIRED` / `WARN` / `REDUNDANT (allowed)` / `VACUOUS` / `INCONCLUSIVE` / `Reachability warnings` | 0 / 1 / 2 / 3 / 4 | Base not VERIFIED exits 1 (`VIOLATION`), 3 (`VACUOUS`/`INCONCLUSIVE`), 4 (`REJECTED`), or 2 (`SPEC ERROR`/`ERROR`/`DOMAIN MISMATCH`, incl. Python domains). Removing `assume`/`rule`/`kind="assume"` macro lines that exposes `VIOLATION` is reported as `ASSUME-REQUIRED` (tracked separately as `assume_required=`, never `CAUGHT`). Matching `.xry` `meta` parity, exits `1` by default whenever any unallowed `SURVIVED` mutant exists (`survived > 0`) or 0 mutants ran; `0` when base `VERIFIED`, `>=1` mutant, and `survived == 0` (explicitly: `ASSUME-REQUIRED` is an informational audit flag rather than an error exit, so it exits `0` even under `--strict`). `--strict` also exits `1` on any `DEAD STATE`/`DEAD ACTION`, reachability budget exceeded (`reachability_over_budget`), `VACUOUS`, or `INCONCLUSIVE`. Preceding or trailing `# meta:allow-redundant` exempts conjunct/constraint/config/effect mutations; `# meta:allow-redundant:all` is required to exempt full `when`/`=>` guard drops |
| refine | `REFINES` | 0 | Design has a legal initial state, any declarative `.dsl` side passed 1-step DRAT TV, and `xiryu-kernel` certified UNSAT on every refinement obligation |
| refine | `REFINEMENT VIOLATION: <obligation>` | 1 | First failed obligation with replayed concrete witness `s` (and `s'`, `map(s)`, `map(s')`), formatted with domain labels when `--domain` / `--design-domain` / `--req-domain` is used |
| refine | `SPEC ERROR` / `ERROR` (stderr) | 2 | Invalid spec/`map.txt`, vacuous design, `DOMAIN MISMATCH` on 1-step TV, or Python DSFL passed to `--domain` |
| prove | `VERIFIED` + `QED [name]` lines | 0 | Standalone `<proof.xrytt>`: every def type-checked in `xiryu-tt`; `--equiv` / `--implies`: synthesized `NatRec` proof certified by `xiryu-tt` |
| prove | `REJECTED` + `REJECTED [name]: ...` / `Parse error` / `Counterexample: ...` | 1 | Standalone: first failing def (earlier `QED [name]` lines still printed); `--equiv` / `--implies`: truth-table counterexample refutes equivalence/implication |
| prove | `ERROR` (stderr) | 2 | Missing `xiryu-tt`, unreadable/unwritable file, or invalid `--equiv`/`--implies` arguments (`>6` free boolean parameters, true nesting depth `>64` excluding flat associative `and`/`or`/`<->` chains, inline `#` comments or control/newline chars in CLI inputs, chained `==`/`!=` (`a == b == c`), untyped/non-boolean `==`/`!=` such as `x == y`, unprefixed `state_or_flag` macro arguments without `flag:`, or `state`/`enum` comparisons, temporal macros, or Python DSFL) |

## 3. Workflow for `.xry` (requirements, policies, workflows)

1. Write the spec (syntax: `references/xry-dsl.md`; for standard workflows, protocols, clusters, or infra policies consider declarative `.toml` DSFLs in `references/domain-dsl.md`). Pick the mode:
   static rules → `mode bmc`, `steps 0`; "can this go wrong within K steps" → `mode bmc`, `steps K`;
   "never, at any depth" → `mode induction`; "eventually / no livelock" → `mode ltl` (bounded) or
   `mode ltl_complete` (unbounded once `steps` is large enough). Prefer `action name: guard => effect`
   over raw `trans` for state machines: unmentioned variables keep their value automatically (`havoc(v1, ...)` strictly in positive top-level conjunction position in `<effect>` — `havoc(x)` or `<effect> and havoc(x)` — leaves listed variables free within their domain; negated/nested `not havoc(x)`, `not not havoc(x)`, or `... or havoc(x)` raises `SPEC ERROR`), and there is
   no implicit stutter (add `action idle: true => true` if "nothing happens" is allowed). `int` supports
   `+`/`-` and `< <= > >=` (`next.c == c + 1`; direct bare-var comparisons against out-of-range constants raise `SPEC ERROR` symmetrically on LHS or RHS, while multi-term out-of-range arithmetic makes the step impossible with no wrap-around). `var ==/!= var`, `enum ==/!= enum` (matching value tuples), `assume` (alias of `rule`), `invariant` (safety alias of `forbid not (...)`), and trailing `#` comments are supported (on `include` lines, separate trailing `#` comments with whitespace: `include path.xry # comment`; `include foo#bar.xry` raises `SPEC ERROR`).
   Split large specs with `include <relative path>`, or check stuttering safety simulation between concrete and abstract `.xry`/`.dsl` specs with `refine` (`docs/refinement.en.md`). Add
   `weak_fair`/`strong_fair`/`fair` only for fairness the real system guarantees, and report them as assumptions.
2. `check`, then interpret with `references/interpreting-results.md`:
   - bmc VERIFIED = "no forbidden state within N steps" (every depth 0..N is checked). Say "up to N steps".
   - induction INCONCLUSIVE = no proof and no real counterexample. Add a helper invariant **as an extra
     `invariant` or `forbid`** (it gets proved too) that excludes the CTI's Step 0, or raise `steps`; never as `rule` / `assume`.
   - ltl VERIFIED = no fair lasso counterexample within N steps; not a full liveness proof.
   - ltl_complete VERIFIED = no fair counterexample at any length, under the fairness lines. INCONCLUSIVE:
     raise `steps`. VACUOUS: no fair run exists within `steps` (fairness unsatisfiable, deadlock, or `steps` too small).
   - `weak_fair A`/`strong_fair A` treat "A's guard holds" as "A is enabled": make each fair action's guard
     imply its effect is possible, or VERIFIED can rest on runs being wrongly excluded.
3. Sanity-check before reporting VERIFIED: contradictory `init`/`rule`/`assume` are caught as VACUOUS, but a target
   made unreachable by over-strong `trans`/`rule`/`assume` is not. Run a reachability probe (temporarily
   `forbid <state you expect to be reachable>` → must give VIOLATION) and `meta`; explain every WARN/UNDECIDED.
4. Report: mode, `steps`, status + Detail line, trace (if any), what the spec assumes (`rule`/`assume`/`init`), what is not covered.

## 4. Workflow for `.xrytt` proofs & boolean/macro bridge

- **Standalone `.xrytt` proofs:** write `(def name Type term)` forms (`references/xrytt-tt.md` has templates that pass, plus `examples/poc_tt_bridge/macro_laws.xrytt`), run `prove <file.xrytt>`, fix the first `REJECTED [name]` and rerun. REJECTED on a hand-written proof means the proof term did not check — not that the statement is false. A file with no defs is VERIFIED vacuously, so check the expected `QED [name]` lines.
- **Boolean & declarative macro proof bridge (`tt_bridge.py`):** run `prove --equiv "<lhs>" "<rhs>" [--domain D] [--name NAME] [-o OUT.xrytt]` or `prove --implies "<lhs>" "<rhs>" [--domain D] [--name NAME] [-o OUT.xrytt]` to check propositional boolean formulas (up to 6 free boolean parameters, true nesting depth `<= 64` with flat associative `and`/`or`/`<->` chains excluded, expanding declarative `[exprs.*]` and `forbid`/`assume`/`init` `[properties.*]` macros when `--domain` is given — treating free identifiers in expanded macros as independent propositional boolean atoms for algebraic flag/macro laws, whereas one-hot `state_machine` state invariants are verified by `check --domain` — and α-renaming parameter names that collide with `.xrytt` prelude defs like `band`/`bor`/`b2n` on `Pi`/`Lam` binders) and certify a synthesized nested-`NatRec` proof in `xiryu-tt` (exit `0` `VERIFIED`, `1` `REJECTED` with `Counterexample: ...`, `2` `ERROR`). Use `<->` (or `not (... <-> ...)`) for boolean equivalence/XOR over unconstrained variables: `==` and `!=` are accepted **only** when both operands are statically known to be `Bool` (compound boolean formulas, `true`/`false`, variables directly constrained by top-level boolean connectives, `type = "flag"` / `type = "expr"` macro parameters, or `flag:`-prefixed `type = "state_or_flag"` macro arguments), while chained `==`/`!=` (`a == b == c`), untyped `x == y`, `==`/`!=` on unprefixed `state_or_flag` arguments without `flag:`, `state`/`enum` comparisons, and inline `#` comments or control/newline characters in CLI `<lhs>`/`<rhs>` exit `2`.

## 5. What VERIFIED does and does not mean (trust boundary)

- Trusted: the Rust kernels. `xiryu-kernel` only certifies "this CNF is UNSAT"; the runner pipes it the
  compiled CNF bytes on stdin (the solver's files are never reopened as the formula). The DRAT proof is
  a file written by the solver and is untrusted (a bad one is REJECTED). Not defended: a same-user
  process tampering with the kernel binary or the Python runner itself.
  Neither kernel is formally verified as a whole: `xiryu-tt` is covered by tests only, and the
  DRAT kernel has unit/CLI tests, small-bound Kani harnesses for its RUP check, and a Lean proof about
  a model of its algorithm (parsers not modelled; model-to-code link informal).
- Untrusted: everything in Python — parsing `.xry`, the CNF encoding, the induction/lasso construction,
  the counterexample decoding — and your translation of the requirements into `.xry`.
- So VERIFIED = "the property holds **in the model you wrote**, within the Detail's bound". It does not
  validate the model against the real system, and VIOLATION traces are not kernel-checked (replay them by hand).
- Python DSFLs (`check --domain <name>`): a verdict additionally means that, on this exact input, the translator's
  `.xry` was proved 1-step equivalent (kernel-certified) to the semantics the independently written
  `reference.py` builds with its own parser (Detail: `1-step translation validated (DRAT-certified; ...)`),
  and/or the reference's explicit search agreed (Detail: `cross-checked by independent reference: ...`; for
  VIOLATION also on the shallowest step). Say which one the Detail shows. Quote the domain-level
  counterexample; a `.xry` trace labelled NOT independently confirmed is the translator's word only. The
  translator and the reference can still share a misreading of the domain's `spec.md`. A
  `TV not applicable` translation is refused (`DOMAIN MISMATCH`) for domains whose `domain.json` says
  translation validation is `required` (the shipped `approval_flow`).
- Declarative DSFLs (`--domain <path.toml | workflow | state_machine | protocol | cluster | config_policy>`): execute zero untrusted Python; lower through a shared declarative frontend & desugaring pipeline (`parse_declarative_spec`, incl. `user`/`deny`/`inc`/`dec`/`havoc`/pool-quantifier/queue-bag/`rule`/capture-avoiding α-renamed `[exprs.*]`/`[effects.*]` + `apply`/`kind="assume"`/`"init"` macro expansion/`flags_init_false`/`defaults`; shadowing enclosing quantifier/action bound vars or declared spec symbols in `.dsl` is a `SPEC ERROR`) into Path A (`.xry` -> CaDiCaL -> `xiryu-kernel` DRAT) and Path B (`build_semantics` -> `BSemantics`), verify 1-step equivalence (`domain_tv`) across `bmc`, `induction`, `ltl`, and `ltl_complete`, and cross-check against budgeted explicit-state search over Path B (`explore`, `explore_induction`, fair-SCC `explore_ltl`; note deadlocking runs are never LTL counterexamples — including for `inevitable` — unless `stutter = true`, and `weak_fair` treats a transition as enabled whenever its `when` guard holds even if post-state constraints block its effect). Because both lowering paths and explicit search share the frontend & desugaring, frontend or custom `[exprs.*]` / `[effects.*]` / `[properties.*]` macro mistakes are mitigated by inline `[[examples]]` (`VERIFIED` + non-vacuous outcome-changing checks for `[properties.*]`, non-freezing transition reachability for `assume`/`init` macros, constant `true` and constant `false` substitution verdict-change checks across non-`SPEC ERROR` `[[examples]]` for every `own_expr_macros` macro — catching constant/unused expression macros in pure guard/property positions — and observable `apply`-drop sensitivity for every `own_effect_macros` macro, rejecting dead effect macros) checked strictly by `domain check`, and spec-level dead branches, weak guards, redundant `apply` calls, or unused extracted config fields can be audited with `meta --domain`. Note `assume`, `rule`, and `kind = "assume"` macros are unchecked assumptions that can mask violations if wrong. Similarly, `domain extract` (`config_extract.py`) deterministically parses Compose/K8s/Terraform configs into `.dsl` `var`/`int`/`assume` (and optional `pool`) snippets for `include` inside `config_policy`/`cluster` specs (failing closed with exit `2` on unsupported K8s kinds unless opted in via `--ignore-kind`, which accepts **only** the 20 passive non-workload, non-routing metadata/RBAC/storage/monitoring Kinds — `ConfigMap`, `Secret`, `Namespace`, `ServiceAccount`, `Role`, `ClusterRole`, `RoleBinding`, `ClusterRoleBinding`, `ResourceQuota`, `LimitRange`, `PriorityClass`, `RuntimeClass`, `Lease`, `StorageClass`, `PersistentVolume`, `PersistentVolumeClaim`, `VolumeAttachment`, `ServiceMonitor`, `PodMonitor`, `PrometheusRule` — validated against their expected standard Kubernetes or `monitoring.coreos.com` `apiVersion` groups, prints a warning summary of ignored resources to `stderr` plus `# WARNING: ignored unmodeled K8s kinds (opt-in): ...` in the `.dsl` header, and refuses availability/cert/webhook/CRD Kinds like `HorizontalPodAutoscaler`/`Issuer`/`Certificate`/`CustomResourceDefinition`, spoofed `apiVersion`s, workload or network/exposure Kinds like `Pod`/`DaemonSet`/`Job`/`CronJob`/`Gateway`/`HTTPRoute`, security-modeled K8s kinds, or all-ignored empty output with exit `2`; also fails closed on invalid CIDR strings, missing/empty inbound `Allow` Azure NSG source prefixes, Compose `extends`/`depends_on` collisions, or Terraform `after_unknown` entries outside its benign-only allowlist; CIDR `"public"` exposure in `has_public_ingress` / `public_db_exposed` means `0.0.0.0/0`, `::/0`, `*`, `Internet`, `Any`, or CIDR unions covering all of IPv4 or IPv6, while partial blocks like `0.0.0.0/1` alone or narrow external allowlists are treated as restricted/non-universal); review extracted assumptions against the target config semantics.

## Guardrails

- Never claim a property holds unless the run printed VERIFIED with exit 0; state the mode and the Detail line.
- INCONCLUSIVE, VACUOUS, REJECTED and SPEC ERROR are not "verified" and not "bug found". Say which one you got.
- Never weaken the property or add `rule` / `assume` lines just to make a check pass; if you add assumptions, report them.
- Distinguish "VIOLATION in the model" from "bug in the system": check the trace against the requirements.
