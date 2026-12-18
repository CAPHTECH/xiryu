# Lean model vs `xiryu-tt` (Rust): gap analysis

Scope: `xiryu-proof/XiryuTTSoundness.lean` (Lean) against `xiryu-kernel/src/bin/xiryu-tt.rs` (Rust). Written on branch
`feat/issue2-tt-verification` (parent `8b23c29`); Part 3 (consistency), the fresh-counter exit code, the `EqRec`
templates of the differential test and the split Kani harnesses were added on `feat/issue41-37-tt` (parent `75c2a75`,
issues #41 and #37). Labels: **[R]** = my inference (with the condition under which it
would be wrong); **[U]** = not verified. Everything else was observed (command + result given).

## 0. What is checked, and how

| Item | Evidence |
|---|---|
| Toolchain | `leanprover/lean4:v4.36.0`, pinned in `xiryu-proof/lean-toolchain` |
| Check | `cd xiryu-proof && lean XiryuTTSoundness.lean` → exit 0 (5–9 s, 1.7 GB on this machine; was 2.4 s before Part 3) |
| Axioms | every audited theorem: `[propext, Classical.choice, Quot.sound]` (`open_env_not_confluent`: `[propext]`). No `sorryAx`, no custom axiom |
| Enforcement | `set_option warningAsError true` + `#assert_std_axioms` for the 22 main theorems (end of file) |
| Calibration | replacing the proof of `checkProgramImpl_sound` by `sorry` → exit 1 (`declaration uses 'sorry'`); proving it from `axiom cheat : False` → exit 1 (`depends on non-standard axiom TT.cheat`) |

## 1. What the Lean file proves

Representation: de Bruijn terms `Tm` (`type u`, `var i`, `const c`, `pi`, `lam`, `app`, `nat`, `zero`, `succ`,
`natrec`, `eq`, `refl`, `eqrec`); `const c` is the c-th `(def ...)` of the program.

**Part 1 (declarative).** `Step` = beta, delta (unfold `const c`), `NatRec` on `Zero`/`Succ`, `EqRec` on `Refl`,
closed under every term former. `Conv` = its equivalence closure. `HasType env Γ t A` has one rule per Rust `infer`
case plus an **untyped** conversion rule (`t : A`, `Conv A B` ⊢ `t : B`). `WfEnv prog` = every definition's type has
type `Type u` and its body has that type, each against the definitions before it.

| Theorem | Statement (abridged) |
|---|---|
| `conv_iff_joinable` | `EnvClosed env → (Conv env t u ↔ ∃ w, Red env t w ∧ Red env u w)` (Church–Rosser, via parallel reduction + Takahashi complete development) |
| `open_env_not_confluent` | for `env = [(nat, var 0)]` reduction is **not** confluent, so the `EnvClosed` hypothesis is necessary. `WfEnv` implies it (`wf_envClosed`) |
| `pi_inj`, `eq_inj`, `lam_inj`, `refl_inj`, `succ_inj`, `type_inj`, `var_inj`, `conv_rigid_ne` | injectivity of head constructors under `Conv`, and distinct heads among `type, var, pi, lam, nat, zero, succ, eq, refl` are never convertible |
| `subject_reduction`, `subject_reduction_red` | `WfEnv env → HasType env Γ t A → Step env t t' (resp. Red) → HasType env Γ t' A` (beta, iota, J, delta and all congruences) |
| `no_normal_closed_proof_of_zero_eq_one` | `WfEnv env → HasType env [] t (Eq Nat 0 1) → ¬ Normal env t` |
| `no_normal_form_of_proof_of_zero_eq_one` | … and no reduct of `t` is normal |
| `no_normal_closed_proof_of_pi_type_var`, `no_normal_form_of_proof_of_pi_type_var` | the same for `Pi (A : Type 0), A` |

**Part 2 (algorithmic).** `whnfImpl`, `defEqImpl`, `inferImpl`, `checkImpl`, `expectTypeImpl`, `checkProgramImpl`
mirror `whnf`, `def_eq`, `infer`, `check`, `expect_type`, `main`. Each takes `fuel`, and running out of fuel rejects.

| Theorem | Statement |
|---|---|
| `checkProgramImpl_sound` | `checkProgramImpl fuel prog = true → WfEnv prog`, for every `fuel` (partial correctness; termination is not claimed) |
| `accepted_proof_of_zero_eq_one_has_no_normal_form` | if the model accepts `prog` and its definition `c` has a stated type convertible to `Eq Nat 0 1`, no reduct of its body is normal |
| `accepted_proof_of_pi_type_var_has_no_normal_form` | the same for a stated type convertible to `Pi (A : Type 0), A` |

**Part 3 (consistency, logical relation).** `RedTy E ℓ A P` ("`A` is a reducible type of level `ℓ` whose
extension is the predicate `P`") is an inductive predicate: `A` reduces (`Red`) to `nat` (extension: terms reducing to
a numeral, `NatV`), to `eq B x y` (terms reducing to some `refl`, and only if `Conv x y`), to `pi A1 B1` (functions
mapping members of `A1` to members of `inst B1 a`), or to `type j` with `j < ℓ` (extension: the reducible types of
level `j`). Levels are handled by recursion on `ℓ` (`LowerRel`); the universe case quantifies over `Tm → Prop`
(impredicative `Prop`), so **every** universe level is covered and no fixed bound `K` is needed. Lemmas: closure under
reduction in both directions (uses confluence), irrelevance (convertible reducible types have the same extension),
cumulativity in `ℓ`. `Mem E A t` = `t` is in every extension of `A`; `SemCtx` = closed-instance substitutions.

| Theorem | Statement (abridged) |
|---|---|
| `fundamental` | every `HasType env0 Γ t A` (with `env0` a prefix of `E` whose definitions are semantically valid) gives one level `ℓ` such that for every semantic instance `σ` of `Γ`, `A[σ]` is a reducible type of level `ℓ` and `t[σ]` is a member |
| `consistency` | `WfEnv E → ¬ HasType E [] t (Eq Nat 0 1)` |
| `consistency_pi_type_var` | `WfEnv E → ¬ HasType E [] t (Pi (A : Type 0), A)` |
| `no_type_in_type` | `WfEnv E → ¬ HasType E [] (Type u) (Type u)` |
| `closed_nat_numeral` | `WfEnv E → HasType E [] t Nat → NatV E t` (reduces to a numeral) |
| `accepted_program_no_proof_of_zero_eq_one`, `..._pi_type_var`, `accepted_program_no_type_in_type` | `checkProgramImpl fuel prog = true → prog[c]? = some (T, d) → ¬ Conv prog T (Eq Nat 0 1)` (resp. `Pi (A : Type 0), A`; resp. `Conv prog d (Type u) → ¬ Conv prog T (Type u)`) |

Non-vacuity: six `decide` examples. The model accepts `add` + `0 + n = n` and `Pi A:Type 0. A → A`, and rejects
`n + 0 = n` by `Refl`, `Type 0 : Type 0`, `Refl` as a proof of `0 = 1`, and `λA. A` as a proof of `Pi A:Type 0. A`.
Flipping one expected verdict makes `lean` fail (exit 1).

### What is NOT proved (theoretical boundary)

* **Consistency is now proved (Part 3), for the model.** Earlier versions only had "modulo normalization" (an
  accepted proof of `0 = 1` has no normal form). Part 3 proves that no such closed term exists, for every universe
  level. It does **not** prove normalization of all well-typed terms: the relation is about closed instances (no
  reduction under binders, no open terms); `closed_nat_numeral` is the only normalization-style corollary stated.
  Issue #2 said Gödel's second incompleteness theorem rules out a Lean proof for the whole hierarchy `∀ u, Type u`; the
  proof here does exactly that, so that statement was too strong [R: Lean's logic (impredicative `Prop` plus a
  universe hierarchy) is stronger than this predicative type theory, so Gödel does not apply; the check itself is
  the evidence — `lean` exit 0, standard axioms only].
* **The universe rules are now checked.** The mutation from the review (`HasType.type` to `type u : type u`,
  `inferImpl (type u)` returning `type u`, the `decide` example for `Type 0 : Type 0` flipped to `= true`) gives
  `lean` exit **1** on this file: the `type` case of `fundamental` needs `type u` to be a level-`u` type, i.e.
  `u < u` (`omega` fails), and `fundamental`, `consistency`, `consistency_pi_type_var`, `no_type_in_type`, ... then
  depend on `sorryAx`. The same mutation applied to the `origin/main` file (before Part 3) gives exit 0 (run once
  each, here). A second universe mutant, `Pi` living in the codomain's universe only (`type v` instead of
  `type (max u v)`, declarative and algorithmic), gives exit 1 here (the `pi` case of `fundamental`) and exit 0 on
  the `origin/main` file.
* The elimination rules: dropping the `Eq` premise of `EqRec` (declarative + algorithm) makes the file fail too, but
  for a structural reason (the `induction` alternatives of other proofs have the wrong number of names), so that run
  says nothing semantic. By reading, the `eqrec` case of `fundamental` uses that premise (`ke`) [R].
* **Untyped conversion.** The conversion rule has no premise that the target type is well-typed (the convention of
  reduction-based kernels). The equivalence with the typed-conversion presentation is not proved [U]. For a target
  that is itself well-typed, e.g. `Eq Nat 0 1`, this does not matter for the statements above.
* **Termination of the checker** (fuel is universally quantified; nothing is claimed about the Rust stack).

### Calibration (mutants of the Lean file)

Each mutant is the full file with one textual change; expected result exit 1.

| Mutant | Result |
|---|---|
| `inferImpl (type u)` returns `type u` (type in type) | exit 1 (Part 2 proof fails, because the algorithm no longer matches `HasType`). Changing `HasType.type` the same way and flipping one example also gives exit 1 since Part 3 (`fundamental` fails at the `type` case); before Part 3 it gave exit 0 |
| `defEqImpl` treats any two universes as equal | exit 1 |
| `motiveOk` drops the motive-domain check (`EqRec`/`NatRec` motive) | exit 1 |
| `upSub` forgets to lift under a binder (capture) | exit 1 (fails in the substitution algebra of Part 1). **Part 2 alone does not detect it** (exit 0 on Part 2 only), because the declarative rules and the algorithm share `inst`; only Part 1 (subject reduction and its lemmas) makes the substitution meaningful |
| `upRen` forgets to shift | exit 1 |
| J rule reduces `EqRec … (Refl …)` to `y` instead of `px` | exit 1 (subject reduction fails) |
| Type in type: `HasType.type` → `type u : type u`, `inferImpl (type u)` → `type u`, `decide` example flipped | exit 1 (Part 3, `fundamental`, `type` case); exit 0 on the `origin/main` file |
| `Pi` at the codomain level only (`type v`), declarative and algorithmic | exit 1 (Part 3, `pi` case); exit 0 on the `origin/main` file |

## 2. Item-by-item correspondence

| # | Rust (`xiryu-tt.rs`) | Lean | Gap |
|---|---|---|---|
| 1 | `tokenize`, `parse_name`, `parse_term`, the `(def …)` loop in `main` | not modeled | Parsing is outside the model. The differential test (§3) carries an independent Python copy of the front end and cross-checks it against Rust's `QED` count and parse-error position |
| 2 | `Term` with `String` names; `rename_binders` gives each binder a unique `x;N` | `Tm` with de Bruijn indices | [R] Equivalent because (a) `;` starts a comment, so no user token contains `;` and no user name equals a generated one; (b) `rename_binders` resolves the innermost binder first, then a def name, so a binder shadows a def; (c) `infer` is only ever called on subterms of the renamed input, so the name-keyed `ctx` never holds two binders with the same name. Wrong if some path calls `infer` on a reduced term (none found by reading `infer`/`check`/`expect_type`). Tested in §3 |
| 3 | `subst`: capture-avoiding, renames a binder to `x;N` when it occurs free in the value; stops at a shadowing binder | `Tm.subst` / `inst` (parallel, de Bruijn) | [R] Same result up to alpha-equivalence, provided every `x;N` is fresh. `N` comes from one counter that only increases. Since this branch the counter cannot wrap (row 11) |
| 4 | `whnf` | `whnfImpl` | Same head steps (delta, beta, NatRec on Zero/Succ, EqRec on Refl). Rust has no fuel and recurses without bound (row 12). `whnfImpl_red`: every result is a reduct |
| 5 | `def_eq` | `defEqImpl` | Rust strips matching `Succ` pairs in a loop and then compares; Lean recurses once per `Succ` (same result, different depth). For `Pi`/`Lam` bodies Rust substitutes one fresh `_eq;N` into both; Lean compares the de Bruijn bodies directly. No eta in either |
| 6 | `infer` | `inferImpl` | One case per constructor, same premises. Order differs in `EqRec`, which does not matter because every premise must pass and fuel is per call. `Var` case: Lean lifts the context entry (de Bruijn); Rust needs no lift (unique names) |
| 7 | `infer(Type u)`: `u.checked_add(1)`, error on overflow | `type (u + 1)` on `Nat` | **Known divergence**: Rust rejects `Type 18446744073709551615`, Lean accepts. Rust is stricter, so not a soundness gap |
| 8 | `expect_type`, `check` | `expectTypeImpl`, `checkImpl` | Same |
| 9 | `check` error branch: `pretty_single`, `reduction_hint` (display only, budgeted by `NORMALIZE_FUEL`/`HINT_MAX_NODES`) | not modeled | [R] They cannot affect the verdict: they run only after `def_eq` has returned `false`, and the `Err` propagates with `?` up to `main`, which exits 1 (exception: if the counter overflows inside this display code, `fresh` exits 2 — still no `VERIFIED`). No caller recovers from an `Err` (no `or_else`/`is_err` on this path). The hint does advance the counter, but only on a path that rejects |
| 10 | duplicate `(def name …)` rejected; a name sees only earlier defs | definitions are indices, so no names | Handled by the converter in §3 (duplicates rejected in the front end; forward and self references become unbound variables) |
| 11 | fresh-name counter `usize` | none | Every increment goes through `fresh`, which uses `checked_add`. Overflow ends the run with **exit 2** and `ERROR: internal error: fresh-name counter overflow (no verdict)` (issue #41; it was exit 1, i.e. shown as `REJECTED`, although it is an internal limit, not a wrong proof). `xiryu prove` reports it as `[xiryu] ERROR: xiryu-tt stopped without a verdict (exit 2): ...`, exit 2. Unit test `tests::fresh_overflow_exits_2` (child process). Not reachable in practice on 64-bit [R] |
| 12 | unbounded recursion in `whnf`/`def_eq`/`infer`/`subst` | fuel | Deep terms can overflow the Rust stack. The process then aborts (SIGABRT, exit 134). That is no verdict (never `VERIFIED`), not a `REJECTED`; `xiryu prove` treats any exit code other than 0/1 as `ERROR` (exit 2). Lean's out-of-fuel is a rejection |
| 13 | `MAX_NAT_LITERAL = 1024` (parser) | not modeled | Literals above 1024 are parse errors (front end) |
| 14 | `HashMap` contexts | `List` | Same lookup/insert semantics for the operations used [R] |
| 15 | `main`'s verdict: `VERIFIED (ALL THEOREMS QED)` / exit 0 only if at least one def was checked; no `(def …)` (empty, whitespace or comment-only input) → `ERROR: no definitions to check (no verdict)`, exit 2 (issue #74) | `checkProgramImpl fuel [] = true` (`WfEnv []`) | The exit contract is not modeled. **Known divergence**: the model accepts the empty program (soundly: it states nothing), the binary gives no verdict. Rust is stricter, so not a soundness gap. Test `tt_cli::proof_without_definitions_has_no_verdict`. The differential test (§3) does not send a program with no def to Lean; it requires the binary to answer it with exactly this exit 2 / `ERROR:` line (`no defs` in its summary) |

## 3. Differential test (model ⇄ binary)

Script: `xiryu-proof/tt_difftest.py` (stdlib-only Python, deterministic by `--seed`). It generates `.xrytt` programs
(typed templates: Nat functions via `NatRec`, equalities via `Refl`/`EqRec`, dependent `Pi`/`Lam`/`App`, large
`NatRec` type families, universes 0–3), applies boundary mutations (swapped subterms, universe changes, dropped or
renamed binders, shadowing including binders named like earlier defs, `->`, multi-binders, literals, `Eq Nat 0 1`,
`Type u : Type u`, unbound, forward and self references, duplicate names, wrong motives, token-level edits). It runs
the Rust binary, converts each program with a Python copy of the Rust front end into a de Bruijn `Tm`, and evaluates
`TT.checkProgramImpl 100000` by appending `#eval` lines to `XiryuTTSoundness.lean`. Programs that the front end
rejects (parse errors, duplicate names) are not sent to Lean and are counted separately. Rust's per-def `QED` count
and parse-error position are compared with the converter.

CI adds 12 fixed programs to the 2,000 random programs from seed 7. The option
`--extract-rust-tests xiryu-kernel/tests/tt_cli/bounded.rs` reads the exact inputs used by
the Rust CLI tests for reflexivity and nested shadowing (#37). The smoke suite checks that
all 12 are distinct, parse successfully and convert to closed terms without overflow.

A local run of this CI selection agreed on all 2,012 cases. Rust accepted 846 and rejected
1,166. The converter rejected 173 at the front end and sent 1,839 to Lean, including all
12 fixed cases (7 accepted and 5 rejected). Rechecking all 993 Lean rejections at fuel
400000 left the verdicts unchanged.

Original baseline before the generator changes in #41 (fresh-counter change included):

| Command (`--tt <release xiryu-tt>`) | Rust acc/rej | front-end rejected | sent to Lean | mismatches | wall |
|---|---|---|---|---|---|
| `--seed 7 --count 2000` | 977 / 1023 | 198 | 1802 (183 with unbound names) | **0** | 21 s |
| `--seed 11 --count 2000` | 983 / 1017 | 205 | 1795 (175 with unbound names) | **0** | not measured |
| `--count 0 --files <3 examples + add_zero.xrytt> --extract-rust-tests xiryu-kernel/tests/tt_cli.rs --targeted --batch 1` | 25 / 81, 1 crash | 28 | 79 | 1, the known `usize` overflow (row 7) | — |

* Front-end structure check: 0 mismatches in every run.
* Fuel: no Lean rejection at fuel 100000 changed when re-evaluated at fuel 400000 (825 + 812 + 53 rejections). At
  fuel 1000, 3 accepted cases (seed 7) and 0 (seed 11) became rejections (large numerals); fuel 1000 is too low
  for those, 100000 changed nothing that was re-checked.
* The one Rust crash is `expensive_invalid_equation_is_not_accepted` from `tt_cli.rs` (`pow2 20`): a stack overflow
  (SIGABRT). Lean rejects it, probably by running out of fuel [R], so this result is fuel-sensitive. The theorem is
  false, so no amount of fuel could make Lean accept it.
* Harness sensitivity: `--mutant-model univ` (defEq ignores universe levels) → 103 mismatches; `--mutant-model nolift`
  (variable rule forgets to lift) → 549 mismatches (seed 7, 2000 cases each). All of them are verdict mismatches
  (Lean returned a verdict that differs from Rust): lean-error 0, front-end-structure 0. Mutant mode exits 0 only if
  there is at least one verdict mismatch and no lean-error. Fault injection: with `inst` renamed in the model, so that
  the mutant template no longer compiles, all 180 cases sent to Lean are lean-errors and mutant mode exits 1 (seed 7,
  200 cases; before this fix it would have exited 0).
* Before this run, the same script was run against the parent `8b23c29` binary and the same model definitions:
  seeds 7 and 11 with 2000 and 20000 cases each, 0 mismatches. Four converter faults injected on purpose (def lookup
  before binders, Python whitespace, `+` levels, a bindable arrow binder) each gave 10–231 mismatches. The fault
  injector is not committed.
* **Limits:** random dependent terms come from about 20 fixed templates (the random-term generator is simply
  typed); terms are small (depth up to about 30); universe levels stay at 0–3; only about 6% of mutated programs are
  still accepted; error messages are not compared. This is evidence, not proof, that Part 2 matches the binary.

### `EqRec` misuse templates and multi-file `--model` (issue #41)

The table above is the original run. The generator now has a template `t_eqrec_misuse` (weight 2): an `EqRec` whose
premises all hold except the equality premise (`Refl` of the wrong equation, a non-equality such as `Zero`, an
equality at another type, a hypothesis about the wrong pair, a reversed hypothesis under a polymorphic `A`), plus
about 1 in 7 correct uses. This changes the random stream, so the counts below are not comparable case by case with
the table above.

Fault injection: three mutated copies of `xiryu-tt.rs`, built with `rustc -O --edition 2021` (not committed):
`f_eqrec` deletes `check(eq, &Term::Eq(a, x, y), …)` in `infer`'s `EqRec` case; `f_pidom` deletes the domain
comparison `if !def_eq(a1, a2, …) { return false; }` of `def_eq`'s `Pi`/`Lam` case; `f_succ` makes `def_eq`'s
`Succ`/`Succ` case return `true` after stripping. `--seed 7 --count 2000`, each run once:

| Binary | before (generator of `origin/main`, model of `origin/main`) | after (this branch) |
|---|---|---|
| release `xiryu-tt` (unmutated) | 0 mismatches (Rust 977 acc / 1023 rej) | 0 mismatches (Rust 839 / 1161) |
| `f_eqrec` | **1** mismatch | **140** mismatches |
| `f_pidom` | 19 | 16 |
| `f_succ` | 72 | 115 |

Seed 11 on the unmutated binary (this branch, 2000 cases): Rust 828 / 1172, 0 mismatches. The "before" counts
reproduce the numbers in issue #41 (1 / 19 / 72). Trade-off: unmutated generated programs are
accepted less often (922 of 1051 before, 781 of 1033 after), because a misuse definition stops the program; with
weight 4 instead of 2 the `EqRec` fault gave 242 mismatches but acceptance fell to 698 of 1034, so weight 2 was kept.

`--model A.lean B.lean`: the `import` lines in each file's header are hoisted to the top of the combined file and
deduplicated (`merge_model_sources`); a `prelude` file is refused with a message. Run once, with the model split into
`ModelA.lean` (everything before Part 3) and `ModelB.lean` (`import Lean` + Part 3 + axiom audit), `--seed 3
--count 100`: the `origin/main` script gives 88 lean-errors out of 88 cases sent to Lean (`invalid 'import' command, it
must be used in the beginning of the file`), this branch gives 0 lean-errors and 0 mismatches. `tests/test_tt_difftest_model.py`
(pure Python, in the fast suite) checks the merge; replacing it by plain concatenation makes 3 of its 5 tests fail.

## 4. Kani (bounded checks of the Rust code)

Command: `cd xiryu-kernel && (ulimit -v 25000000; cargo kani)` → `12 successfully verified harnesses, 0 failures`,
exit 0, 819 s wall (Kani 0.68.0 / CBMC 6.11.0; the 3 DRAT harnesses of `main.rs` included). `Cargo.toml` enables
Kani's `stubbing` feature under `[package.metadata.kani]` (metadata only; no dependency).

| Harness (`kani_proofs::`) | Checks | Bounds | Time |
|---|---|---|---|
| `prove_fresh_never_wraps` | below `usize::MAX` the counter advances by exactly 1; at `MAX` it exits with code 2 (no verdict; was 1 before issue #41) and never returns | any `usize` | 0.07 s |
| `prove_as_nat_literal` | `Succ^n(leaf)` → `Some(n)` only for a `Zero` tail | n ≤ 3 | 0.6 s |
| `prove_size_le_exact` | `size_le` = "node count ≤ limit" | any depth-1 term, any `limit` | 492 s |
| `prove_hint_step_budget` | hint budget arithmetic has no underflow | leaf terms, any fuel/nodes | 0.9 s |
| `prove_infer_type_universe` | `infer(Type u)` = `Type(u+1)`, or the overflow error at `usize::MAX` | any `u` | 2.4 s |
| `prove_type_not_in_itself` | `def_eq(Type(u+1), Type u)` is false (symbolic `u < MAX`); `check(Type w, Type w)` rejects | end-to-end for w ∈ {0, 1, MAX−1, MAX} | 4.8 s |
| `prove_rename_binders_shadowing` | `(Lam x x x)` under an outer `x`: domain → outer binder, body → new binder | concrete | 10.9 s |
| `prove_rename_binders_bounded` | fresh distinct binder name, domain resolved outside, body bound to the innermost binder, free `y` never captured | `(Lam n (Var d) (Var b))`, n, d, b ∈ {x, y}, outer `x` | 17.7 s |
| `prove_unbound_var_rejected` | `infer(Var x)`, `infer(Var y)` in an empty context fail | 2 cases | 2.1 s |

Calibration (each harness run on a mutated file, then the file restored; all `VERIFICATION FAILED`, exit 1):
`infer(Type u)` returning `Type(u)` (`prove_infer_type_universe`, `prove_type_not_in_itself`); `next_fresh` using
`wrapping_add` (`prove_fresh_never_wraps`); the binder not inserted into the inner scope of `rename_binders`
(`prove_rename_binders_shadowing` and `_bounded`, re-run at the final unwind 6); the domain renamed inside its own
scope (`_bounded`, earlier unwind setting).

**Not covered by Kani.**
* Under `cfg(kani)`, `Map`/`NameSet` are an association list (`kani_map`), not `HashMap`/`HashSet`: CBMC did not
  finish SipHash or `BTreeMap` code. `HashMap` itself is not verified. The error-text code (`pretty_single`,
  `reduction_hint`, `std::fmt::format`), `fresh_name` and `process::exit` are stubbed; by row 9 they do not decide the
  verdict.
* End-to-end soundness over symbolic terms ("`check` never accepts a proof of `Eq Nat 0 1`", "an unbound variable
  is never accepted" for depth-1 symbolic terms) ran out of memory at 25 GB or did not finish in 3–6.5 min. Those
  harnesses are not included. The bounded soundness of `infer`/`check` on symbolic terms is therefore **not**
  Kani-checked. The Lean proof (§1) covers that property for the model only.
* `hint_step`'s branch for hints over 1000 nodes is not reached.

### Symbolic universe levels (#37)

Run the extra harness separately from the 12 default harnesses. The empty Cargo feature enables
only the extra proof under `cfg(kani)`. It adds no dependency and changes no checker code.

```sh
cd xiryu-kernel
(ulimit -v 25000000; cargo kani --features kani-symbolic-universes --bin xiryu-tt \
  --exact --harness kani_proofs::prove_universe_pair --output-format terse \
  -Z unstable-options --cbmc-args --paths lifo)
```

With empty context and definitions, `check(Type u, Type v)` accepts exactly when `u < usize::MAX`
and `v = u + 1`, for independent symbolic `usize` levels. This includes rejection at overflow and
rejection of every `Type u : Type u`. The stubs described above still apply. Kani 0.68.0 with
CBMC 6.11.0 reported success in 36.4 s of verification time. All three reachability checks succeeded
(acceptance, rejection at equal levels and rejection at overflow).

Without `-Z unstable-options --cbmc-args --paths lifo`, this same harness timed out after 180 s. The separate run uses CBMC's last-in-first-out path exploration so the default command
keeps its existing behavior. In separate copies, making universe equality always false, always true
or letting the successor wrap at overflow each failed the new assertion (`wrong universe judgment`,
exit 1). This covers universe terms only. The remaining depth-three properties are open.

Three more experiments with `--paths lifo` and the same memory limit each timed out after 120 s
amid other test runs. No result is claimed for these direct runs.

| Experiment | Unwind |
|---|---:|
| Reject `infer(Succ³(Var n))` with n ∈ {x, y} and empty context | 4 |
| Rename `Lam x Nat (Lam x x (Succ x))` so the inner domain refers to the outer x and the body to the inner x | 6 |
| Reject `Refl Nat 0` as a proof of `Eq Nat 0 1` | 3 |

The release binary passed 22 direct CLI examples in this follow-up. Eight checked unbound
`Succⁿ(Var x)` and `Succⁿ(Var y)` for n = 0…3. Six checked `Refl Nat (Succⁿ Zero)` for n = 0…2
against the matching equality and against `Eq Nat 0 1`. Eight used the triple lambda in
`shadowed_binder_cannot_coerce_types` at universe 0 or 1 with the names x and y in either order,
checking both the genuine type and the attempted coercion. These sample checks do not establish
soundness for every AST through depth three.

### Unbound successor terms (#37)

The direct depth-three run above timed out. Splitting at the call to `check` gives two
small proofs. Run both, with the usual CBMC exploration mode.

```sh
cd xiryu-kernel
(ulimit -v 14000000
 for h in prove_unbound_leaf prove_unbound_succ; do
   cargo kani --features kani-unbound-succ --bin xiryu-tt --exact \
     --harness "kani_proofs::$h" --output-format terse || exit 1
 done)
```

* `prove_unbound_leaf` (unwind 2) runs the real `check(Var v, Nat)` and `infer` for
  v ∈ {x, y}, empty context and definitions, and fresh counter 0. It proves the result
  is `Err` with the empty message produced by the existing formatting stub, and the
  counter stays at 0. Both names reached the rejection (2/2 covers).
* `prove_unbound_succ` (unwind 3) runs `infer(Succⁿ(Var v))` for n ∈ {1, 2, 3} and
  the same two names and initial state. It replaces `check` with a stub that asserts
  every leaf precondition and returns that same error without changing the counter.
  Inference rejects all six inputs and leaves the counter at 0. Each name reached
  the stub and each depth reached rejection (5/5 covers).

Kani 0.68.0 with CBMC 6.11.0 reported 7.64 s for the leaf and 11.83 s for the caller.
Kani verifies each harness independently. The correspondence between the stub and
the leaf proof was checked by hand. The cover checks show reachability only. They
give no guarantee about call counts. The map and display limitations above still
apply. This establishes no general result for other terms of depth three.

Calibration in separate copies failed as expected (exit 1) when the caller ignored
the check result or passed `Zero` in place of `Nat`, and when the leaf checker accepted
a variable or inferred `Nat` for an unbound variable.

### Reflexivity, shadowing and a nonempty context (#37)

The `kani-bounded-terms` feature enables five independent checks. Run them one at a time
with the default CBMC exploration mode.

```sh
cd xiryu-kernel
(ulimit -v 14000000
 for h in prove_infer_refl_zero prove_refl_components prove_whnf_zero_one prove_pi_shadowing prove_unbound_nonempty; do
   cargo kani --features kani-bounded-terms --bin xiryu-tt --exact \
     --harness "kani_proofs::$h" --output-format terse || exit 1
 done)
```

| Harness | Property | Unwind |
|---|---|---|
| `prove_infer_refl_zero` | `infer(Refl Nat 0)` returns `Eq Nat 0 0` | 3 |
| `prove_refl_components` | `def_eq` accepts Nat vs Nat and 0 vs 0, rejects 0 vs 1 | 2 |
| `prove_whnf_zero_one` | `whnf(Eq Nat 0 1)` preserves the entire goal, including the successor | 3 |
| `prove_pi_shadowing` | For v ∈ {x, y}, `rename_binders(Pi v v v)` under v → `v;1` returns `Pi v;2 v;1 v;2` | 4 |
| `prove_unbound_nonempty` | With `x : Nat = 0` in scope, both `infer(y)` and `check(y, Nat)` reject, and likewise with x and y exchanged | 2 |

The first three checks use empty contexts and definitions and leave the fresh counter at 0.
The fourth starts with the scope of an enclosing binder and advances the counter from 1 to 2.
The existing Kani map, formatting and fresh-name models apply. The checker operations above
run directly. Kani 0.68.0 and CBMC 6.11.0 satisfied all five cover checks in these four harnesses.

The fifth harness checks that the context contains the bound name at type `Nat` and the
definitions map contains its value 0. It then calls `infer` and `check` on the other name
and asserts rejection and an unchanged fresh counter (0) after each call. Both choices of
name reached their cover checks. To avoid expanding recursive clones, this harness replaces
`Term::clone` with an unconditional panic. Any reachable clone fails verification. A failed
lookup has no type to clone. This proves neither successful lookup nor rejection under
arbitrary contexts. A direct attempt with up to three surrounding `Succ` constructors in
the nonempty context reached a 50 s limit.

Four separate mutations each failed verification. Looking up the other name triggered the
clone guard. Returning `Nat` on a miss, accepting a variable in `check`, and incrementing the
counter in `check` each failed the corresponding assertion.

The three operations on reflexivity do not prove that the `Eq` branch of `def_eq` checks
both endpoints. The direct comparison of `Eq Nat 0 0` and `Eq Nat 0 1` timed out after
145 s at unwind 3. A retry with `--paths lifo` at the same bound reached its 90 s limit.
The scope supplied to the `Pi` check also leaves the outer binder outside that proof.
General soundness for terms through depth three remains open.

The CLI regressions in `xiryu-kernel/tests/tt_cli.rs` run the complete checker. For n = 0, 1, 2,
`Refl Nat n` proves the matching equality and fails against `Eq Nat 0 1`. For both names,
the inner lambda's domain must refer to the outer type, and applying a shadowing pair
of lambdas to 0 and 1 must yield the successor of the inner argument (2).

Calibration used separate mutations. Each harness failed its assertion (exit 1) when
`infer` returned 1 as the right endpoint of reflexivity at 0, `def_eq` equated 0 with a
successor, `whnf` copied the left endpoint over the right, or `rename_binders` used the
outer scope for the body, respectively. The CLI tests caught a skipped right-endpoint
comparison in the `Eq` branch and capture of the variable inside `Succ`. On the 12 shared
programs alone, those faults produced one and four Rust–Lean verdict mismatches respectively.
The first allowed `Refl Nat 0` to prove `Eq Nat 0 1`. The second reversed the verdict for
both application results for each binder name.

### Earlier split bounded-soundness experiments (#37)

Each was run alone (`cargo kani --bin xiryu-tt --exact --harness kani_proofs::<name>`, `ulimit -v 20000000`,
`timeout`), with the same stubs as the harnesses above. Peak RSS is the process tree sampled once a second.

| Attempted harness | Terms | Result |
|---|---|---|
| `check(Type u, Type u)` rejected, symbolic `u < usize::MAX` | depth 1 | no result in 900 s (timeout); CBMC at 6.8 GB after 9 min |
| `check(Type u, Type v)` ok iff `v = u + 1`, symbolic `u`, `v` | depth 1 | not run (same shape as the previous row) |
| ctx `{x : Nat}`: `infer(Var y)` fails, `infer(Var x)` = `Nat` | concrete | stopped by hand after 567 s at 13.5 GB, still growing |
| `check(Refl Nat 0, Eq Nat 0 1)` rejected, `Eq Nat 0 0` accepted | concrete, depth 2 | stopped by hand after 189 s at 5.6 GB; with `-Z unstable-options --cbmc-args --paths lifo`: no result in 1500 s (4.1 GB, 1029 SAT calls) |
| `(Lam x Nat (Lam x x x))` via `rename_binders`, empty scope, unwind 6 | concrete, depth 3 | no result in 300 s (5.6 GB) |
| `check(Pi A (Type 0) A, Type 0)` rejected / `Type 1` accepted; `Lam x Nat (Var n)`, `n` ∈ {x, y}; `EqRec` along `Refl Nat 0` as a proof of `0 = 1` | concrete, depth 2–3 | not run (they take the slow paths of the previous rows) |

What the logs show [R, from the "Unwinding recursion" lines, not from a profiler]: the time goes into `Term::clone`
unrolled over every `Term` variant. A value read from a context (`Map<Term>`), or a `Result` merged from an `Ok` and
an `Err` path, has a shape CBMC does not know, even when the input term is concrete. The 4 concrete `check` calls of
`prove_type_not_in_itself` finish because `Type w` needs neither. Ways forward, not tried: a path-merging-free
symbolic execution with a larger budget, a harness-specific `Term` with a fixed depth, or proving `infer`'s cases
separately against a stubbed `def_eq`. Until then the "no proof of `Eq Nat 0 1`", "no unbound variable" and "no
capture at depth 3" properties of the Rust code rest on the tests and on the Lean model (§1, Part 3), not on Kani.

Fault injection (after the exit-code change): `fresh` changed back to `exit(1)` → `prove_fresh_never_wraps`
`VERIFICATION:- FAILED` (`fail-closed internal-error exit must use code 2`); with `exit(2)` it passes (0.07 s).

### Compositional Kani proofs for nonempty contexts, `Refl`/`Eq` and 32-case shadowing (#37)

Replacing the derived recursive `Term::clone` with a **non-recursive, checked** clone stub
(`stub_clone_bounded`, which panics on any unhandled constructor so no reachable path can be
silently skipped), keeping the root `Term` constructor concrete per harness, and splitting
`check` into verified `infer` + `def_eq` leaves removes the `Term::clone` / `Ok`–`Err` merge
blow-up without touching production checker code or `kani_map::VecMap`. Twelve additional
harnesses under `--features kani-bounded-terms` now verify cleanly with default CBMC exploration:

```sh
cd xiryu-kernel
(ulimit -v 14000000
 for h in \
   prove_infer_var_nonempty prove_def_eq_nat_nonempty prove_check_bound_var_nonempty prove_succ_nonempty \
   prove_whnf_eq_sym prove_expect_type_nat prove_check_zero_nat prove_infer_succ_zero \
   prove_check_nat_bounded prove_infer_refl_bounded \
   prove_rename_lam_shadowing_16 prove_rename_pi_shadowing_16; do
   cargo kani --features kani-bounded-terms --bin xiryu-tt --exact \
     --harness "kani_proofs::$h" --output-format terse || exit 1
 done)
```

Kani 0.68.0 with CBMC 6.11.0 verified all 12 harnesses with 0 failures and every cover property
satisfied (77.9 s verification time total; 115 s wall):

| Harness | Property | Unwind | Covers | Time |
|---|---|---:|---:|---:|
| `prove_infer_var_nonempty` | Real `infer(Var v)` in `{b : Nat}`, `{b := 0}` for all symbolic `b, v ∈ {x, y}` returns `Ok(Nat)` iff `v = b`, else `Err("")`, `c = 0` | 3 | 4/4 | 8.8 s |
| `prove_def_eq_nat_nonempty` | Real `def_eq(Nat, Nat)` in `{b := 0}` for symbolic `b ∈ {x, y}` returns `true`, `c = 0` | 3 | 2/2 | 0.8 s |
| `prove_check_bound_var_nonempty` | Real `check(Var b, Nat)` in `{b : Nat}`, `{b := 0}` (symbolic `b ∈ {x, y}`, using verified `infer` + `def_eq` contracts) returns `Ok(())`, `c = 0`; combined with `prove_unbound_nonempty` covers all 4 `(b, v) ∈ {x, y}²` | 3 | 2/2 | 3.6 s |
| `prove_succ_nonempty` | Real `infer(Succⁿ(Var v))` for `n ∈ {1, 2, 3}` and all symbolic `b, v ∈ {x, y}` in `{b : Nat}`, `{b := 0}` (using the combined verified `check(Var v, Nat)` contract) succeeds with `Ok(Nat)` iff `v = b`, `c = 0` | 3 | 3/3 | 8.3 s |
| `prove_whnf_eq_sym` | Real `whnf(Eq Nat x y)` for all symbolic `x, y ∈ {0, 1}` (empty defs) preserves head, type and both endpoints, `c = 0` | 2 | 4/4 | 2.2 s |
| `prove_expect_type_nat` | Real `expect_type(Nat)` (empty ctx/defs) returns `Ok(0)`, `c = 0` | 2 | 1/1 | 0.9 s |
| `prove_check_zero_nat` | Real `infer(Zero) = Ok(Nat)` and `check(Zero, Nat) = Ok(())` (empty ctx/defs), `c = 0` | 2 | 1/1 | 1.3 s |
| `prove_infer_succ_zero` | Real `infer(Succⁿ(Zero))` for symbolic `n ∈ {1, 2}` (using verified `check(Zero, Nat)`) returns `Ok(Nat)`, `c = 0` | 3 | 2/2 | 2.2 s |
| `prove_check_nat_bounded` | Real `check(n, Nat)` for symbolic `n ∈ {0, 1, 2}` (using verified `infer(n)` + `def_eq(Nat, Nat)`) returns `Ok(())`, `c = 0` | 4 | 3/3 | 0.5 s |
| `prove_infer_refl_bounded` | Real `infer(Refl Nat n)` for symbolic `n ∈ {0, 1, 2}` (depth ≤ 3, using verified `expect_type(Nat)` + `check(n, Nat)`) returns `Ok(Eq Nat n n)`, `c = 0` | 4 | 3/3 | 10.2 s |
| `prove_rename_lam_shadowing_16` | Real `rename_binders(Lam n2 (Var d) (Var b))` under symbolic enclosing `{n1 → n1;1}`, `c = 1`, for all 16 `(n1, n2, d, b) ∈ {x, y}⁴`: domain uses outer scope, body uses innermost binder, inner binder equals exact fresh `n2;2` (distinct from outer), `c = 2` | 4 | 3/3 | 18.8 s |
| `prove_rename_pi_shadowing_16` | Same 16 combinations for `Pi n2 (Var d) (Var b)` | 4 | 3/3 | 20.3 s |

Calibration (6 separate mutations on temporary copies of `xiryu-tt.rs`; all returned
`VERIFICATION:- FAILED`, exit 1): `infer(Var)` returning `Nat` on a lookup miss
(`prove_infer_var_nonempty`), `infer(Succ)` skipping `check` (`prove_succ_nonempty`),
`whnf` copying the left endpoint of `Eq` over the right (`prove_whnf_eq_sym`), `infer(Refl)`
returning `Zero` as the right endpoint (`prove_infer_refl_bounded`), `rename_binders`
renaming a binder's domain in the inner scope (`prove_rename_lam_shadowing_16`), and
`rename_binders` renaming a binder's body in the outer scope (`prove_rename_pi_shadowing_16`).
As with `prove_unbound_succ`, Kani verifies each harness independently and stub–leaf
correspondence is checked by hand.

End-to-end Rust CLI tests in `xiryu-kernel/tests/tt_bounded_soundness.rs` complement these
Kani proofs by running the compiled `xiryu-tt` binary across: the 7 × 7 universe-level grid
`{0, 1, 2, 3, MAX−2, MAX−1, MAX}²` plus depth 2–3 beta/impredicative `Pi` attempts; 130 distinct
closed depth ≤ 3 candidate proofs against both `Eq Nat 0 1` and `Pi (A : Type 0), A`; unbound
variables in `{x, y}` at every AST position (`Var`, `Succ¹..³`, `Lam`, `Pi`, `App`, `Eq`,
`Refl`, `NatRec`, `EqRec`) under empty and nonempty contexts; and all 16 two-binder
`(n1, n2, d, b) ∈ {x, y}⁴` plus all 8 three-binder `(n1, n2, n3) ∈ {x, y}³` shadowing
combinations and global-def shadowing.

### Still not Kani-checked: whole `Eq` comparison and direct 2-level nested binders (#37)

The compositional proofs above close the nonempty-context successor chain, symbolic
`whnf(Eq Nat x y)`, bounded `infer(Refl Nat n)` (n ≤ 2), and all 32 single-inner-binder
shadowing cases under a symbolic outer scope. Two direct properties remain **not** Kani-checked
(covered instead by the Lean consistency proof in §1, the differential test in §3, and the
Rust CLI tests in `tt_cli.rs` and `tt_bounded_soundness.rs`):
* Direct `def_eq(Eq Nat x1 y1, Eq Nat x2 y2)` (and end-to-end `check(Refl Nat n, Eq Nat 0 1)`):
  even with `whnf` stubbed, `def_eq` creates and drops depth-3 local `Term`s (`w1`, `w2`), so
  CBMC unwinds `drop_glue::<Box<Term>>` across all 12 `Term` variants.
* Direct 2-level nested `rename_binders(Lam n1 Nat (Lam n2 (Var d) (Var b)))` from an empty
  scope: `rename_binders` is self-recursive across all 17 recursive subterm calls per level.

The historical direct attempts recorded below remain unfinished (none added to the code):

| Property | Harness shape | Bound | Result |
|---|---|---|---|
| Whole `Eq` | Symbolic x1, y1, x2, y2 ∈ {0, 1}: `def_eq(Eq Nat x1 y1, Eq Nat x2 y2)` holds exactly when x1 = x2 and y1 = y2 | unwind 3 | no result in 600 s; with `--paths lifo`, none in 900 s |
| Whole `Eq`, split (leaf) | Real `whnf` returns each term of the finite set {Nat, 0, 1, `Eq Nat a b` with a, b ∈ {0, 1}} unchanged (symbolic choice) | unwind 3, then 2 | CBMC exit status 6 after 413 s and 376 s. With a smaller clone stub, no result in 900 s, and a `--paths lifo` run was stopped by hand without a result |
| Whole `Eq`, split (caller) | Real `def_eq` with `whnf` replaced by a stub limited to that set, same property as the first row | unwind 4 | no result in 900 s |
| Nested binders | Symbolic n1, n2, d, b ∈ {x, y}: `rename_binders(Lam n1 Nat (Lam n2 (Var d) (Var b)))` from an empty scope, counter 0, binds every occurrence to its innermost binder or leaves it free | unwind 4, then 3 | unwind 4: no result in 600 s, and none in 900 s with `--paths lifo`. Unwind 3 (names compared byte by byte without loops): `VERIFICATION:- FAILED` with no failed check after 157 s. A rerun with regular output showed "Solver ran out of memory during propositional reduction" (symbolic execution 123 s, 1.43 M steps) and `Status: ERROR` on all three cover checks. At a 25 GB limit, the same terse result after 199 s (cause not shown in that output) |
| Successors, direct | Context `{b : Nat}`, definitions `{b := 0}`, symbolic b, v ∈ {x, y} and n ∈ {0, …, 3}: `infer` and `check` of `Succⁿ(Var v)` against `Nat` succeed exactly when v = b | unwind 4 | no result in 600 s |
| Successors, split (leaf) | Real `check(Var v, Nat)` in the same scope is `Ok` exactly when v = b. First symbolic, then one harness per concrete pair | unwind 2 | symbolic: CBMC exit status 6 after 882 s; a `--paths lifo` run was stopped by hand without a result. Concrete b = v = x: no result in 900 s, peak CBMC RSS 13.5 GB. The other three pairs were not run |
| Successors, split (caller) | Real `infer(Succⁿ(Var v))` for n ∈ {1, 2, 3}, with `check` replaced by a stub that asserts the leaf's domain and returns its result | unwind 3 | SUCCESSFUL in 7.4 s with 3/3 cover checks. **Not evidence:** the leaf it relies on never finished |

Likely cause [R, from the "Unwinding recursion" lines, not from a profiler]: symbolic `Term` shapes,
and the drop glue for temporary `Term`s created inside the checker. `mem::forget` in a harness only
covers terms that the harness owns. In the concrete leaf run, CBMC had unwound
`drop_glue::<Box<Term>>` 8,953 times, `drop_glue::<Term>` 1,041 times and `whnf` 11 times when it
was stopped, and it had not reached the solver. Even with concrete inputs, the drop glue unrolls
every constructor. This guess would be wrong if the solver turned out to dominate once symbolic
execution finishes, which was not observed. Of the ways forward listed in the previous section,
LIFO path exploration and splits with stubbed callees have now been tried, within the limits
above. Still untried: splits that never call a checker function that creates and drops a
`Term` (for example the map lookup and `def_eq(Nat, Nat)` proved separately), and higher memory
and time limits.

Reading results: with `--output-format terse`, a run whose solver ran out of memory printed
`** 0 of 1018 failed` and then `VERIFICATION:- FAILED`. The regular output showed every cover check
with `Status: ERROR`. Judge a run by the `VERIFICATION:` line and by the cover check lines, not by
the failed-check count.

## 5. What the Lean proof does NOT guarantee about the Rust binary

* The Rust ↔ Lean correspondence (rows 2–6) is argued in §2 and tested in §3. It is not proved.
* Parsing, the `(def …)` loop's name handling, and `main`'s I/O are outside the model.
* Consistency is proved for the model (§1, Part 3), not for the binary: it transfers to `xiryu-tt` only as far as
  the correspondence above holds.
* Stack exhaustion and termination are outside the model. Only the fact that an abort is not `VERIFIED` is relied on.
