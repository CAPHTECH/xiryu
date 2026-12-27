# Interpreting xiryu results

For changes to xiryu itself, follow [xiryu-qa](../../xiryu-qa/SKILL.md). A VERIFIED model can still have a failing implementation. Read CONFORMS against the driven steps and projected fields, and count NOT_RUN cases as gaps. See the [retry example](test-plans.md) for a reproducible failure and replay.

Both CLIs use `xiryu-forge-rs/src/verify.rs` and `cnf.rs` for verification. See also `xry_meta.rs`, `refine.rs` and `structure.rs` for native commands and `xiryu-forge/runner.py` and `xiryu-forge/delegate.py` for delegated commands.

## What each mode actually checks

Let N = `steps`. Before any phase, a **vacuity check** asks whether `init` + all `rule` / `assume` constraints are satisfiable at
step 0; if not (kernel-certified), the result is `VACUOUS` (exit 3) and no phase runs. In `ltl` / `ltl_complete`
a second check asks whether **some fair lasso with exactly N transitions** exists from `init`, ignoring the property;
if not (kernel-certified), the result is also `VACUOUS` (exit 3).

| Mode | Phases (stop at the first SAT one) | VERIFIED means |
| :--- | :--- | :--- |
| `bmc` | one query per depth d = 0..N: `init`, `rule`/`assume` at 0..d, `trans` at 0..d-1, some `forbid` (or negated `invariant`) holds at step d | No `forbid` (or negated `invariant`) state is reachable from `init` within N transitions. Bounded. Detail `VERIFIED UP TO N STEPS (BMC)`. |
| `induction` | base cases = the bmc queries above; inductive step = N+2 states **without `init`**, all `forbid`s false / `invariant`s true at 0..N, some `forbid` true (or `invariant` false) at N+1 | Base + step all UNSAT ⇒ no `forbid` / negated `invariant` state is reachable at **any** depth (k-induction, k = N+1). Detail `INFINITE-STEP VERIFIED (k-Induction)`. |
| `ltl` | one SAT query for a fair lasso: states 0..N with state N equal to some earlier state l (`[LOOP START]`), fairness satisfied on the loop l..N, and the property violated on it | No fair lasso-shaped counterexample with N transitions. Bounded: a counterexample that needs a longer stem or loop is not excluded. Detail `NO LASSO WITHIN N STEPS (bounded LTL)`. |
| `ltl_complete` | the `ltl` query, then per property a query for a simple path of N+1 distinct vertices in state × property monitor × fairness tracker | Both UNSAT ⇒ no fair counterexample of any length (the product has no simple path longer than N, so every lasso fits in N). Detail `INFINITE-STEP VERIFIED (complete LTL, steps=N)`. If only the lasso query is UNSAT: `INCONCLUSIVE`. |

Facts that follow from the encoding:
- `rule` and `assume` lines are **assumptions** at every step (also inside the inductive step). They are never checked.
- `forbid` and `invariant` (`forbid not (...)`) lines are the **only** checked safety properties; in induction mode all of them are proved together
  (each is assumed for steps 0..N of the inductive step). That is why a helper invariant must be added as an `invariant` or `forbid`.
- bmc/induction check every depth separately, so a state that has no successor does not hide violations
  reached before it.
- Without `fair` / `weak_fair` / `strong_fair`, any repeating loop the transitions allow counts as a run,
  including "nothing happens forever" if a self-loop (or an `idle` action) is allowed. Fairness lines remove
  the runs that violate them; they are assumptions, like `rule`.
- Runs that end in a deadlock are not infinite and are never liveness counterexamples. With `action`s there is
  no implicit stutter: a state where no action can run is a deadlock.
- `weak_fair A` / `strong_fair A` read "A is enabled" as "A's guard holds". If the guard can hold while A's effect
  contradicts `trans`/`rule`, fairness removes runs that should count, and VERIFIED can be wrong for your intent.

## VIOLATION (exit 1)

Trace format (`--full-trace`): one line per step with the variables that are **true** (`s==v` for enums/ints; false booleans
are not shown; `(none)` = all false). Title line `Counterexample Trace:`. Default (diff-compressed): the title line is
`Counterexample Trace: [diff: ...]`, Step 0 is shown in full as above and every later step lists only the variables that
changed (`v` = became true, `!v` = became false, `v==x` = set to x, `(no change)` = stutter step); CTI and completeness
witnesses use the same form. Every core `check` result ends with one `[xiryu] Scope: <scope>; unmodeled: <...>` line
that states what the verdict covers (or `not a proof ...`); quote it. DSFLs (`check --domain`) print instead
the independent reference's path in domain terms (`Counterexample from the independent reference (domain terms):`) and
the translator's `.xry` trace under `Translator-level .xry trace (NOT independently confirmed):` — report the former. If the
reference was over budget (verdict backed by translation validation), the path appears under `Counterexample (translator .xry
trace, replayed step by step against the independent semantics; domain terms):` — report that one, and say the verdict is
the weaker 2-implementation one.

Domain results also carry a mandatory `[xiryu] Assurance: <level> (...)` line right after `[xiryu] Result:`; quote it.
Python DSFLs: `translator+semantics+evaluate`: translator, `reference.py`'s `semantics()` and its explicit search `evaluate()` agree on
the spec. `translator+evaluate`: no translation validation, explicit search only. `translator+semantics`: the explicit search
was over budget; only the translator and `semantics()` agree (a mistake both make the same way is not caught), and the
Result line reads `VERIFIED (2-implementation agreement; explicit reference skipped)` / `VIOLATION (...)` with the usual
exit code 0 / 1.
Declarative DSFLs (`.toml`): `declarative+tv+explore`: shared declarative frontend/desugaring lowered to `.xry` and `BSemantics`, 1-step DRAT TV passed and explicit-state search agreed (across `bmc` / `induction` / `ltl` / `ltl_complete`); LTL `VIOLATION` prints `Counterexample lasso (confirmed in domain terms):` with `[LOOP START]` (note deadlocking runs are excluded unless `stutter = true`). `declarative+tv`: 1-step DRAT TV passed while explicit search skipped/over budget (Result reads `... (TV-only; explicit search skipped)`; both lowering paths share `parse_declarative_spec` + desugaring).
Native Tier 2 `VerifiedDomain` plugins (`surface: "native_verified_domain"`, Issues #423/#425; built-in `sql_migration` `.sqlm` registered across all 8 commands with zero Python required): `native_domain+tv+explore`: native domain frontend lowered directly to `DeclarativeSpec`/`.xry` (Path A) and independent source-syntax `BSemantics` (Path B), 1-step DRAT TV passed and explicit-state `explore()` agreed; `native_domain+tv`: 1-step DRAT TV passed while explicit search was skipped or over budget (Result reads `... (TV-only; explicit search skipped)`). Distinct from Tier 1 `external_frontend` (`x.frontend.origin`); mixing Tier 1 and Tier 2 fails closed with `TIER CONFLICT` (exit 2). `kernel_certified` for `native_verified_domain` requires `dsfl_translation.status == "checked"`. Residual risk: both Path A and Path B read the same domain source language, so DRAT TV checks Path A == Path B on the parsed semantics rather than external runtime/specification intent (`native_domain_correlated_misreading_risk` in `evidence.assumptions` and `unmodeled`).
External stdio frontend plugins (`--frontend-plugin MANIFEST.toml`, `xiryu-frontend/v1`, Issue #426): run **unsandboxed** (warning printed to stderr before every spawn). Tier 1 sets `evidence.external_frontend` and `evidence.frontend_plugin` (`mode: "tier1"`, `sandboxed: false`; lowering is NOT translation-validated). Tier 2 executes distinct `translator` and `reference` commands (`translator.argv != reference.argv`; shared interpreters like `python3` are allowed and this does not prove distinct underlying binaries or independent authors) with direct 1-step DRAT TV (no single-path fallback), setting `surface: "native_verified_domain"`, `evidence.native_domain`, and `evidence.frontend_plugin` (`mode: "tier2"`, `distinct_commands: true`, `sandboxed: false`). Tier 2 pipeline traces are emitted under `translator_trace` (also without `-v` when `witness` is null, with no synthetic `step` counter) rather than `reference_witness`. Declarative compilation limits report `ERROR` (`LIMIT ERROR (plugin):`, `error_kind: "limit"`, exit `2`), distinct from transport limits (`ERROR`, `PLUGIN LIMIT EXCEEDED` / `PLUGIN TIMEOUT`, exit `2`); schema errors, manifest load failures, invalid JSON, and protocol mismatches also report `ERROR` (exit `2`). Lowered DSL syntax/spec errors report `SPEC ERROR` (exit `2`), Path A/B disagreement reports `DOMAIN MISMATCH` (exit `2`), and kernel proof rejection reports `REJECTED` (exit `4`). See [`docs/frontend-plugin.en.md`](../../../docs/frontend-plugin.en.md).
`none`: `INCONCLUSIVE` (exit 3; Python DSFL over budget outside the gate's size envelope or `--require-reference`; Declarative DSFL, native Tier 2 `VerifiedDomain`, or Tier 2 `--frontend-plugin` over budget under `--require-reference` with `phase: "explicit_budget"`, or bounded `mode ltl` when explicit search found a counterexample beyond `steps` with `phase: "bounded_ltl_beyond_bound"`), and non-`VERIFIED` or failed Tier 2 `--frontend-plugin` `meta` reports (`VIOLATION`/`VACUOUS`/`INCONCLUSIVE`/`REJECTED` with `meta_status: "SKIPPED"`, or `ok: false` no-mutant failure on a `VERIFIED` base with `meta_status: "FAILED"` and `meta_error`). Tier 2 `--frontend-plugin` `meta` mutant line numbers reference `<src> (generated .xry)` rather than original plugin source lines.

- **bmc / induction**: a real path from `init` in the model, ending at the **shallowest** depth where a
  `forbid` holds (the last step is the violating one). In induction mode a VIOLATION always comes from a base case.
- **ltl**: `[LOOP START] Step l` marks where the cycle starts; the last step equals Step l (the closing line
  reads `Step N equals Step l: Steps l..N-1 repeat forever`) and the run repeats l..N-1 forever. The trace
  always has N transitions (the requested bound), even if a shorter lasso exists: it is not a shortest
  counterexample. The goal of the property is false at every step of the loop (and of the prefix after the trigger).

## INCONCLUSIVE (exit 3)

**ltl (`bounded_ltl_beyond_bound`)**: in bounded `mode ltl`, the SAT query found no fair lasso within `steps`,
but explicit-state search found an infinite fair counterexample beyond that bound. Output carries
`status: "INCONCLUSIVE"`, `phase: "bounded_ltl_beyond_bound"`, `exit_code: 3`, `assurance: "none"` (and
`bounded_ltl_counterexample_beyond_bound` in `evidence.assumptions` under `--evidence`). Increase `steps` (or
the domain's `steps` keyword) or switch to `mode ltl_complete`.

**ltl_complete**: no fair lasso with N transitions (kernel-certified), but the product graph still has a simple
path of N+1 vertices, so a longer counterexample is not excluded. The trace printed under
`Simple Product Path Witness (completeness bound not yet reached):` is that path, **not** a counterexample. Increase `steps` and rerun;
if it stays INCONCLUSIVE at the sizes you can afford, report it as a bounded result
("no fair counterexample within N steps"), not as a proof.

**induction**: all base cases passed (nothing bad within N steps from `init`, kernel-certified), but the inductive step found
N+2 states that satisfy `rule`/`trans`, avoid every `forbid` for N+1 states and hit one at the end. It is printed
under `Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):`. It is **neither a proof nor a bug**.

1. Check reachability: copy the spec, set `mode bmc` and a larger `steps`; if bmc finds a violation, it is real.
2. If it looks unreachable, find a fact that holds in all reachable states and excludes the CTI's Step 0
   (e.g. "charging ⇒ attempts ≥ 1"). **Add it as an `invariant` (or its negation as another `forbid`)**:
   `invariant state==charging -> attempts >= 1` (or `forbid state==charging and attempts==0`). Rerun. Both the property and the helper are now proved.
3. Raising `steps` (k) also helps sometimes, but not when the CTI can stutter in a loop of unreachable states.
4. Do **not** add the helper as `rule` or `assume`: that assumes it without proof, and a wrong `rule`/`assume` hides real violations.

## VACUOUS (exit 3)

Nothing was checked against the property. Two causes, distinguished by the Detail line:

- `init + rule constraints are contradictory`: there is no initial state. Find the contradicting lines
  (e.g. `init a` and `rule not a`, or two enum values forced at once).
- `no fair infinite run (lasso) with N transitions exists from init` (`ltl` / `ltl_complete` only): fairness that
  can never hold (`fair a and not a`, or a `fair P` whose `P` is unreachable), fairness that only the stem could
  satisfy, every run deadlocking, or N too small for any loop. Check the fairness lines, look for deadlocks
  (with `action`s: add `action idle: true => true` if doing nothing is allowed), or increase `steps`.

## VERIFIED (exit 0) — checklist before you report it

1. Quote the Detail line. bmc: "no violation within N steps". ltl: "no fair lasso counterexample within N steps".
   Only induction (safety) and ltl_complete (liveness) give "for all depths", and only under the `rule` and
   fairness assumptions.
2. Contradictory `init`/`rule` are reported as VACUOUS, but a forbidden state that is unreachable only because
   `trans`/`rule` are too strong still gives VERIFIED. **Reachability probe**: copy the spec, replace the `forbid`
   with a `forbid` of a state that should be reachable (e.g. the premise of the property), and expect VIOLATION.
   If the probe says VERIFIED, the original VERIFIED tells you nothing; probe simpler states to find the blocking line.
3. Run `meta` and explain WARNs and UNDECIDEDs (below).
4. State the assumptions: every `rule`, every fairness line, the `init`, and modelling choices (frame
   conditions, self-loops / `idle` actions, deadlocks).

## `meta` output

Use [`--obs obs.toml --json-out report.json`](distinguish.md#classify-meta-survivors) to investigate SURVIVED rows. Read `survivor_observations.counts` separately from the audit result. INCOMPLETE, UNSUPPORTED and ERROR leave observational equivalence unresolved.

For core .xry, `meta` first verifies the base spec; if that is not VERIFIED it prints `FAIL: Base spec must be VERIFIED` and exits 1.
Then it weakens the spec one line at a time (after stripping trailing `#` comments) and reruns: every line that starts with `rule `, `assume `, `trans `, `fair `,
`weak_fair ` or `strong_fair ` is deleted, and each `action` guard other than the literal `true` is replaced by `true`
(shown as `'<file>:<n>: <line>  [guard -> true]'`). Each mutant allows at least the runs of the original.
- `PASS (caught): '<file>:<n>: <line>'` — the mutant gives VIOLATION: the line is needed for the property.
- `WARN (redundant or weak check -> VERIFIED): '<file>:<n>: <line>'` — the property still holds without it. Possible reasons:
  the line is irrelevant to this property (common for frame conditions in the "safe" direction), another line
  implies it, the property is too weak, or the model is vacuous. A WARN is not a bug by itself; explain each one.
- `UNDECIDED (mutant -> <STATUS>; not counted as caught): '<file>:<n>: <line>'` — the mutant was INCONCLUSIVE, VACUOUS,
  REJECTED or a SPEC ERROR, so the deletion was not shown to matter. In induction mode a larger `steps` can let the
  base case find the mutant's violation (then it becomes PASS).
For default `.xry` weakening, exit 0 only if at least one mutant was generated and every mutant was PASS. A spec with only literal `true` guards and no other weakening target prints
`FAIL: no mutants generated` and exits 1. `init`, `enum`/`int` constraints, action effects and the properties
(`forbid`, `invariant`, `eventually`, `always_eventually`) are left unchanged by weakening.

With `--check-properties`, the checker also strengthens properties. A model with
`mode bmc`, `steps 0`, `int x 0..2`, `init x == 1` and `forbid x > 1` on separate
lines exits 1 by default and 0 with this flag. F1 strengthened to `x > 0` fails
at the initial state, so the non-triviality check passes. Liveness support
checks can also run without weakening mutants. Inspect individual outcomes.
Declarative `--strict` fails on property or liveness support failures too.
For generated `.dsl` specs carrying `#: x.meta.role: synthetic`, `meta --domain` excludes synthetic targets by default across weakening, property-strengthening, and liveness-support audits (reporting the excluded count; pass `--include-synthetic` to audit them), groups results by `#: x.meta.group` with worst-outcome rollup and `#: src:` locations, and preserves `#: x.frontend.origin` even when all targets are synthetic. Any `x.frontend.origin` adds a Tier 1 trusted-boundary disclosure (`lowering to .dsl is NOT independently translation-validated`) to `[xiryu] Assurance:`, `unmodeled`, optional `frontend_origins`, and `evidence.external_frontend` (`translation_validated: false`, assumption `"external_frontend_lowering_unproved"`) without altering `kernel_certified`. Invalid or duplicate origin/meta annotations fail closed with `ANNOTATION ERROR` (exit `2`).
A passing audit does not establish that all intended behaviors remain possible, nor does catching every weakening mutant prove observational uniqueness.
For an old and a new declarative model use [diff](diff.md) to find a lost retry
even when both the guard and its requirement changed together, or pass `--allow FILE`
to exempt a declared first-divergence change and DRAT-certify that no out-of-scope
first divergence exists (post-allowance continuations and declaration changes remain unchecked); to pin positive
requirements standalone without an older version use [capability](capability.md).
For a single finite-state safety model use [ambiguity](ambiguity.md) to search for two requirement-satisfying executions with the same initial state and external inputs that diverge in observable outcomes (decision material for human review, not automatically a defect).
To present concrete `diff` / `ambiguity` examples to stakeholders, store explicit human decisions (never treating `undecided` as approved), and re-check them against future spec changes and baseline tampering, use [judgment](judgment.md).

## `structure` output (native `xiryu structure`)

`structure` (`xiryu-forge-rs/src/cli/structure_audit.rs`) supports `.xry`, declarative `.toml` DSFLs, and native Tier 2 `sql_migration` (`.sqlm`) (1-step DRAT TV; `exit 2` on `DOMAIN MISMATCH`); other Python DSFLs (such as `approval_flow`) exit `2`: audit the `.xry` that `check --domain NAME --emit-xry out.xry SPEC` writes (after the gate and 1-step DRAT TV) with `structure out.xry`, and runs a DRAT-certified vacuity check `Init(s0) ∧ Assume(s0)` (`exit 3`, `[structure] Result: VACUOUS (init + assume/rule is unsatisfiable)`). Every UNSAT claim is certified by `xiryu-kernel` (`exit 4`, `[structure] Result: REJECTED` on any refused proof) and every SAT witness is validated against every CNF clause and replayed concretely.

| Pillar / Flag | Key Output Labels | Meaning & `--strict` Behavior |
| :--- | :--- | :--- |
| `coverage` (`--terminal EXPR`) | `COVERED (1-state DRAT-certified)` / `HOLE (witness s0 [reachable\|unreachable from init\|reachability unknown (BFS truncated)] = ...)` + `0 reachable deadlocks` / `REACHABLE DEADLOCK (...)` | Checks whether non-terminal legal states satisfy at least one action guard (`1-state DRAT`) and whether any reachable non-terminal expanded BFS state has `0` outgoing steps (including guards that hold syntactically with `0` valid post-states; unexpanded frontier nodes at `--max-states` are never mislabeled deadlocks). `HOLE`, `REACHABLE DEADLOCK`, or BFS truncation (`exit 1` under `--strict`, `exit 0` in default advisory mode). |
| `determinism` (`--actions ...`) | `DETERMINISTIC & CONFLICT-FREE` / `NON-DETERMINISTIC` + pairwise `DISJOINT (DRAT-certified)` / `CONFLUENT OVERLAP` / `CONFLICT` | 3-state DRAT check of intra-action determinism and pairwise overlapping actions: `CONFLUENT OVERLAP` means both actions reach the same post-state when co-enabled (not a defect); `NON-DETERMINISTIC` or `CONFLICT` is a defect (`exit 1` under `--strict`). |
| `idempotence` (`--actions ...`) | `IDEMPOTENT (stutter: {action}({action}(s)) == {action}(s), DRAT-certified)` / `IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)` / `IDEMPOTENT (mixed stutter/dedup-guarded: stutters when re-enabled, otherwise disabled, DRAT-certified)` / `NON-IDEMPOTENT` | 3-state DRAT check distinguishing true stutter idempotence (formatted with the actual action name/label `{action}`), dedup-guarded idempotence (e.g. `Idempotency-Key` universally disabling repeat execution), and mixed stutter/dedup-guarded idempotence. `NON-IDEMPOTENT` is a defect (`exit 1` under `--strict`). |
| `commutativity` (`--actions ...`) | `COMMUTES (diamond + universal enablement, DRAT-certified)` / `COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)` / `COMMUTES (DRAT diamond + reachable enablement)` / `DIAMOND-SAFE (order-dependent enablement: ...)` / `DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states=N)` / `NON-COMMUTATIVE (...)` / `SKIPPED (... > 16 actions ...)` | 5-state diamond post-state agreement (always DRAT-certified) + enablement symmetry: universally DRAT-certified across all states satisfying static `assume`/`rule` constraints for certified functional actions (or when both 2-step compositions are vacuously DRAT-UNSAT), or verified across all reachable states (`COMMUTES (DRAT diamond + reachable enablement)`) for non-functional deterministic actions with no symbolic guard asymmetry when BFS completes without truncation. **Note:** symbolic `universal enablement` checks all states satisfying static `assume`/`rule` constraints (checked `invariant`/`forbid` properties do **not** restrict `structure`'s state space), including `[unreachable from init]` states — so an order-dependent enablement witness in an unreachable state yields `DIAMOND-SAFE` (and exits `1` under `--strict`, even when full BFS completes) unless that unreachable state is excluded by `assume`/`rule`. `DIAMOND-SAFE`, `NON-COMMUTATIVE`, and `SKIPPED` (`> 16` actions without `--actions`) are defects (`exit 1` under `--strict`). |
| `scc` (`--max-states N`) | `reachable_states=..., scc_count=..., bottom_sccs=..., deadlocks=..., trap_sccs=...` / `TRAP SCC (...)` / `TRUNCATED at --max-states=N` | Bounded explicit BFS (default `50000`) + iterative Tarjan SCC decomposition. With `--terminal`, any bottom SCC containing a non-terminal state (`1-state non-terminal deadlock`, `1-state absorbing self-loop`, or `K-state absorbing livelock cycle`) is flagged as a `TRAP SCC`; when `--terminal` is omitted, non-deadlock bottom SCCs that contain **no** initial state are flagged as absorbing non-initial traps. Non-terminal deadlocks, `TRAP SCC`, and BFS truncation (`TRUNCATED` on any BFS-dependent check `coverage`, `commutativity`, or `scc`) exit `1` under `--strict`. |
| `--conserve INT_EXPR` / `--monotone EXPR` / `--symmetry V1:W1,...` | `CONSERVED` / `MONOTONE (>=)` / `MONOTONE (latch: true -> true)` / `SYMMETRIC` vs `VIOLATION (conserve)` / `VIOLATION (monotone)` / `ASYMMETRIC` | 1-step inductive DRAT obligations ($\Phi(s') == \Phi(s)$, integer $\Phi(s') \ge \Phi(s)$ or boolean `true -> true` latch, and equivariance across `Assume`, `Init`, `Trans`, and safety `Property` including `pool[i]:pool[j]` slots). **Any failed algebraic obligation always exits `1` (`[structure] Result: FAIL`), even without `--strict`.** |

## Distinguishing Lean Model Theorems, Rust Correspondence Checks, and Kernel-Accepted Proofs

When explaining how much assurance a declarative DSFL `VERIFIED` result carries (see `xiryu-proof/DECL_MODEL_GAP.md`), keep these three artifacts separate:

1. **Lean model theorems** cover the DRAT/TT checker models and the post-IR Boolean safety fragment. `XiryuDeclBMC.lean` composes the encoders in `XiryuDeclSoundness.lean`. Each query checks init at time 0, assumptions at every state, guarded actions with implicit frames and one forbidden expression at the final time. Checking every depth from zero through the bound includes shorter deadlocked traces. `XiryuDeclFinite.lean` covers one-hot enum and inclusive integer domains independently. Typed transitions, arithmetic, parsing, induction, LTL and the Rust code itself remain outside these proofs. To reproduce the model checks, run the pinned Lean commands in `xiryu-proof/DECL_MODEL_GAP.md` §2a and `(cd xiryu-forge-rs && cargo test --test decl_soundness_correspondence)`. Expect standard axioms and ten passing tests. The multi-step tests cover trace semantics, deadlocks and finite-domain constraints at each time. Exact CNF comparison applies only to the one-step corpus.
2. **Rust correspondence & fault-injection checks** (`xiryu-forge-rs/tests/decl_soundness_correspondence.rs`, `xiryu-proof/decl_correspondence.py`, `xiryu-proof/tt_difftest.py`): reproducible **finite** differential tests showing exact agreement between the Rust binaries and the Lean models on tested inputs and confirming that injected bugs (such as guard inversion or missing frame constraints) are caught. They provide empirical correspondence evidence, **not** a machine-checked refinement proof of the Rust implementation.
3. **Kernel-accepted individual proofs** (`xiryu-kernel` / `xiryu-tt` at runtime): per-run certificates establishing UNSAT for one specific emitted CNF (plus per-run 1-step DRAT TV certifying Path A ↔ Path B on that spec's post-`xiryu-decl-ir` IR). They certify that run's formula—not other specs, not `xiryu-decl-ir`, and not real-world modeling fidelity.

Never claim "full DSFL proved" or "entire implementation proved".

## Per-stage trust assumptions and evidence (`check --json --evidence`)

To let CI inspect what this run actually checked without parsing prose `scope` strings, pass `--evidence` with `--json` or `--json-out` on native `check` (core `.xry` or declarative `.toml` DSFLs; Python DSFLs and missing `--json`/`--json-out` exit `2`). Verdicts and exit codes are unchanged, and without `--evidence` the default JSON schema is unchanged.

Each `results[i]` gains `evidence` (`schema: "xiryu-evidence/v1"`):
- **`shared_frontend`**: for declarative DSFLs, explicitly records `component: "xiryu-decl-ir"`, `shared_by: ["path_a_xry", "path_b_semantics"]`, `checked_by_tv: false`, `assumption: "shared_declarative_frontend_unproved"`.
- **`stages.parsing`**: `executed` (`runtime_parse_check`) vs `failed` / `not_run`; never claims the parser or model fidelity is proved.
- **`stages.dsfl_translation`**: `checked` (`drat_1step_tv`, `tv_status: "PASS"`) vs `not_applicable` (`not_applicable_core_xry`, or `TV NOT_APPLICABLE`) vs `failed` (`tv_counterexample` / `kernel_rejected`) vs `not_run` (`tv_status: null`, `evidence_kind: "none"`). For native Tier 2 domains and Tier 2 `--frontend-plugin` runs, pre-TV load errors (parse/spec errors, emitted `.xry` rejected by `parse_xry_spec`, or Path B failing before TV) emit `status: "not_run"`, `evidence_kind: "none"`, `tv_status: null`, and `native_domain.translation_validated: false` — never a fabricated `tv_counterexample`. Only an actual Path B TV disagreement emits `status: "failed"`, `evidence_kind: "tv_counterexample"`, `tv_status: "FAIL"`.
- **`stages.cnf_encoding`**: always `status: "executed"` (`unverified_rust_encoder`) when run, never `"checked"`. Invalid `--auto-steps` arguments (negative value, unsupported mode such as `bmc`/`ltl`, or `< starting steps`) exit `2` before calling the solver and record `status: "not_run"` for both `cnf_encoding` and `solver` (distinguishing argument errors from actual solver failures). `lean_model_reference` records `theorem_scope: "lean_model_bool_1step_safety_only"`, `proves_rust_binary: false`, `correspondence_evidence: "finite_rust_correspondence_tests_only"`, `input_within_modeled_fragment`, and exact `out_of_fragment_reasons` (e.g. `mode_not_bmc`, `steps_gt_1`, `non_bool_var_enum`, `non_bool_var_int`, `containers_or_collections`, `multiple_forbids`, `havoc_or_explicit_unchanged`).
- **`stages.solver`**: distinguishes `unsat_drat_kernel_checked` (`VERIFIED` / `VACUOUS`), `sat_witness_cnf_checked` (core `.xry` `VIOLATION` or `INCONCLUSIVE`), `sat_witness_cnf_and_semantics_replayed` (declarative `VIOLATION`), `kernel_rejected` (`REJECTED`, `status: "failed"`), and `not_run` (`solver_trusted` is always `false`).
- **`stages.explicit_search`**: `checked` (`explicit_state_cross_check`, `completed: true`, `explored_states`, `explicit_verdict`) vs `truncated` (`completed: false`, `cutoff_reason`: `"timeout"` | `"state_limit"` | `"assignment_limit"`) vs `failed` (`explicit_mismatch`) vs `not_applicable` / `not_run`. On `bounded_ltl_beyond_bound` (`mode ltl` solver `VERIFIED`, explicit search `VIOLATION`), the overall verdict is `INCONCLUSIVE` (exit `3`) and `explicit_search.assumptions` records `"bounded_ltl_counterexample_beyond_bound"` and `"no_verdict"`.
- **`--emit-xry` write failures (native domains and frontend plugins)**: without `--json`/`--json-out`, `xiryu` exits `2` with `[xiryu] ERROR: cannot write <path>: ...`. With `--json` or `--json-out`, it emits a structured `ERROR` JSON record (`status: "ERROR"`, `exit_code: 2`, `error` set to `"cannot write --emit-xry <path>: ..."`) and overwrites any stale `--json-out` file rather than exiting silently. With `--evidence`, completed stages from the underlying check are preserved while `kernel_certified` is forced to `false`, `scope_kind` is forced to `"no_verdict"`, and `"emit_xry_export_failed"` and `"no_verdict"` are appended to `assumptions` so CI can distinguish export failures from verification failures.

**CI gating example (same verdict, different evidence):**
```sh
# Case 1: complete explicit cross-check -> VERIFIED (exit 0), explicit_search.status == "checked", completed == true
xiryu check --json --evidence --domain examples/declarative/order_flow.toml examples/declarative/order_safe.dsl

# Case 2: explicit timeout cutoff -> VERIFIED (exit 0), explicit_search.status == "truncated", cutoff_reason == "timeout"
xiryu check --json --evidence --reference-timeout 0 --domain examples/declarative/order_flow.toml examples/declarative/order_safe.dsl
```
A CI gate requiring `status == "VERIFIED" and evidence.stages.explicit_search.status == "checked"` accepts Case 1 and rejects Case 2 without guessing from prose.

**What remains unchecked:** `--evidence` summarizes trust boundaries for that invocation only; it does not prove `xiryu-decl-ir`, `xry_parser`, Rust CNF emission, `explore.rs`, or system-to-model fidelity.

## BMC UNSAT proof bundles (`--proof-bundle` / `--recheck-bundle`)

For core `.xry` `mode bmc` specs that pass as `VERIFIED`, `--proof-bundle DIR` saves an offline self-contained bundle (`manifest.json`, `schema: "xiryu-proof-bundle/v1"`): exact root spec and resolved `include` bytes under `inputs/`, every `bmc@0..=bmc@N` DIMACS CNF + DRAT proof pair under `obligations/`, and SHA-256 digests (`manifest.json` is written via `manifest.json.tmp` and renamed atomically only after `VERIFIED`). Non-`VERIFIED` outcomes (`VIOLATION`, `VACUOUS`, `REJECTED`, errors) write no `manifest.json` and preserve their normal exit codes. Normal `check` without `--proof-bundle` writes nothing.

To re-verify a bundle on another host or CI runner **without CaDiCaL**:
```sh
xiryu check --recheck-bundle --manifest-sha256 <SHA256> [--kernel PATH] [--json --evidence] BUNDLE_DIR [SPEC.xry]
```
- **What this establishes:** verifies that `BUNDLE_DIR/manifest.json` matches `--manifest-sha256`, contains no duplicate JSON keys, leftover `*.tmp` files, symlinks, or unreferenced files/directories, is marked `complete: true` with exact sequential `bmc@0..=bmc@N` obligations, every input/dependency/CNF/DRAT file matches its SHA-256 digest (and optional live `SPEC.xry` + resolved `include`s parse as `mode bmc` with matching `steps` and match byte-for-byte), and every saved `(cnf, drat)` pair is certified UNSAT by `xiryu-kernel` alone (`0` `VERIFIED`, `4` `REJECTED`, `2` `ERROR` on tampering or mismatch).
- **What remains unchecked:** rechecking proves **only** that the saved CNF formulas are UNSAT under `xiryu-kernel` and the pinned `manifest.json` digest (`evidence.surface == "core_xry_proof_bundle"`, `stages.cnf_encoding.status == "not_run"`). It does **not** verify spec-to-CNF translation soundness (`xry_parser` / `cnf.rs`), initial-state non-vacuity (`sanity` SAT check), producer authenticity (trust rests on the externally pinned `--manifest-sha256`), or behavior beyond `steps`.

## REJECTED

- From `check`, `structure`, `capability`, `diff`, or `judgment` (exit 4): the solver said UNSAT but `xiryu-kernel` refused the DRAT proof (`Detail: REJECTED: Step k failed
  RUP check` or `Proof ended without deriving empty clause`). Neither VERIFIED/PASS/SATISFIED/MATCH/ALLOWED nor VIOLATION/FAIL/UNSATISFIED/REMOVED/ADDED/CHANGED/COLLISION; report it as an
  infrastructure problem. (The kernel checks RUP steps only, so a proof with RAT steps would also be rejected.)
- From `prove` (exit 1): for standalone `<proof.xrytt>`, the proof term of the named def does not type-check (or the file did not parse) — this does **not** show the statement is false, though a false statement has no valid proof; for `prove --equiv` / `--implies` (including `--nat-var`), `REJECTED` prints a `Counterexample: ...` showing the equivalence or implication is false.

## Errors are not results (exit 2, one line on stderr, no `Result:` line)

`[xiryu] SPEC ERROR: <file>:<n>: <msg>` means the spec was not checked at all (`<n>` is the 1-based line in that
file, which may be an `include`d file; text read from stdin shows `line <n>:`; errors about the whole spec, such as
a missing property, have no location). Common ones:

| Message (after `SPEC ERROR: <file>:<n>: `) | Cause | Fix |
| :--- | :--- | :--- |
| `Expected expression, got end of line` / ``Expected `)`, got end of line`` | incomplete expression (`forbid a or`, `rule (a`) | complete it |
| `Undeclared variable 'x' in 'x'` | name not declared with `var`/`enum`/`int` (also in action effects) | declare it |
| ``Invalid literal 'next.not' (`next.not x`): write `not next.x` `` | `next.not x` | `not next.x` |
| `Out-of-range integer comparison '5<n': '5' is not a declared value of int 'n' (0..3)` | direct comparison (`==`, `!=`, `<`, `<=`, `>`, `>=`) between bare `n` / `next.n` (incl. `(n)`) and an out-of-range integer constant literal on LHS or RHS | use a value within `lo..hi` or widen `int n lo..hi` (multi-term arithmetic like `n + 1 == 5` is allowed and false) |
| `Cannot compare enum 'a' (...) with enum 'b' (...): enum value sets do not match` / `Cannot compare boolean 'var' 'x' with enum 's'` / `Ambiguous identifier 'v' in 's==v': ...` | mismatched types/enum value tuples in `==`/`!=`, or an enum value colliding with another enum variable name | compare matching types/value tuples, or rename the colliding enum variable |
| `` `next.` is only allowed in `trans`, `action` effect, or fairness (not in `rule`) `` / same for `unchanged(...)` | `next.`/`unchanged` in `init`/`rule`/`assume`/a property | move to `trans` or an action |
| `` `havoc(...)` is only allowed in an `action` effect `` / ``'havoc(...)' may only appear as a positive top-level conjunct of an action effect`` / ``Conflicting `unchanged` and `havoc` for variable 'x'`` | `havoc(...)` outside an `action` `<effect>`, negated/nested (`not havoc(x)`, `not not havoc(x)`, `a or havoc(x)`), or `unchanged(x)` + `havoc(x)` in the same action | use `havoc(x)` strictly in positive top-level conjunction position (`havoc(x)` or `<effect> and havoc(x)`) without `unchanged(x)` |
| `invalid '#' in include path; separate trailing comments with whitespace` | unseparated `#` inside an `include` path (`include foo#bar.xry`) | separate trailing `#` comments with whitespace (`include foo.xry # comment`) |
| `` `action` needs the form `action <name>: <guard> => <effect>` `` / `Action 'go' is already declared` | action syntax / duplicate name | fix the line |
| ``Unknown action 'x' in `weak_fair` ...`` | fairness names an undeclared action | declare the action or write `<enabled> -> <taken>` |
| `'and' is a reserved word and cannot be an enum value: ...` | `not and or next unchanged havoc true false` used as a name or value | rename |
| `control or line-separator character U+2028 is not allowed` | form feed, vertical tab, U+2028 etc. in the file or inside a `#` comment (they could hide text) | remove it; lines end with `\n` (or `\r\n`) |
| `Unsupported syntax: ...` / `unknown directive 'reachable'` (in `.dsl`) | unknown keyword or missing argument (note `state_machine`/`protocol` renamed `reachable` to `inevitable`) | see xry-dsl.md / domain-dsl.md |
| `` `mode bmc` needs at least one `forbid` (or `invariant`) property; nothing to verify `` (no line) | no safety property (also an empty file) | add a `forbid` or `invariant` |
| `Unknown mode 'BMC' (expected one of: ...)` / `` `steps` needs a non-negative integer `` | header typo | `mode bmc` / `steps 3` |
| `` `forbid` is a safety property; use `mode bmc` or `mode induction` `` / same for `invariant` / `` `eventually` requires `mode ltl` or `mode ltl_complete` `` / same for `fair` | property kind does not match the mode | fix `mode` |
| `` `mode ltl` requires `steps >= 1` ... `` / `` `mode ltl` requires at least one `eventually` or `always_eventually`. `` (no line) | ltl config | fix `steps` / add property |

`[xiryu] ERROR: <msg>` is a setup problem (tools, file path): see troubleshooting.md.

## Stage cost benchmark

For a Linux source checkout with Python 3.11+ and CaDiCaL, use this to compare
finite model size and BMC depth independently. Run from the checkout root.

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release --example stage_cost)
python3 -B benchmarks/stage_cost.py
```

Expect two UTF-8 JSONL rows with `result=OK` and exit 0. Both BMC and BFS should report
`VERIFIED` for the safe case and `VIOLATION` at depth 2 for the unsafe case.
For a sweep add `--sizes 3 6 10 --depths 0 2 5 --jobs 2 --trials 2 --seed 197`.
Rebuild the worker after changing the embedded protocol template. Use
`sequence` to distinguish repeated grid entries within one invocation.
An `accounting_error` means the recorded counts contradict the generated
model or the configured budget. Exclude that row from timing comparisons.
A worker launch failure leaves an `ERROR` row and later trials still run.
Compare `sat_attempts` and `proof_attempts` with completed call counts to
locate interrupted work. Null counts mean no attempt records are available.
Keep `LIMIT` and `TIMEOUT` rows even when the batch exits 0. Neither gives a
complete comparison. Check `timeout` even on mismatch and error rows. A later
cutoff preserves an earlier failure. Inspect `tool_errors` for failed parallel
calls even if BMC found a witness. A negative `exit` in that list indicates
termination by signal. Check `stages.bmc.phase_errors` for failed depth
queries even when the solver returned a normal exit code. A row can retain
the earliest violation and still be an `ERROR` for measurement purposes.
Parallel SAT and proof times overlap stage wall times.
Tree RSS is sampled. See `benchmarks/README.md` for measurement boundaries.
