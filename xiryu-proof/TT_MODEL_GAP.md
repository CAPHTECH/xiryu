# Lean model vs `xiryu-tt` (Rust): gap analysis

Scope: `xiryu-proof/XiryuTTSoundness.lean` (Lean) against `xiryu-kernel/src/bin/xiryu-tt.rs` (Rust) on branch
`feat/issue2-tt-verification` (parent `8b23c29`). Labels: **[R]** = my inference (with the condition under which it
would be wrong); **[U]** = not verified. Everything else was observed (command + result given).

## 0. What is checked, and how

| Item | Evidence |
|---|---|
| Toolchain | `leanprover/lean4:v4.36.0`, pinned in `xiryu-proof/lean-toolchain` |
| Check | `cd xiryu-proof && lean XiryuTTSoundness.lean` → exit 0 (about 2.4 s) |
| Axioms | every audited theorem: `[propext, Classical.choice, Quot.sound]` (`open_env_not_confluent`: `[propext]`). No `sorryAx`, no custom axiom |
| Enforcement | `set_option warningAsError true` + `#assert_std_axioms` for the 14 main theorems (end of file) |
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

Non-vacuity: six `decide` examples. The model accepts `add` + `0 + n = n` and `Pi A:Type 0. A → A`, and rejects
`n + 0 = n` by `Refl`, `Type 0 : Type 0`, `Refl` as a proof of `0 = 1`, and `λA. A` as a proof of `Pi A:Type 0. A`.
Flipping one expected verdict makes `lean` fail (exit 1).

### What is NOT proved (theoretical boundary)

* **Consistency is conditional on normalization.** The theorems above say that a closed proof of `0 = 1` (or of
  `Pi A:Type 0. A`) has no normal form. They do not say that no such term exists. That needs (strong or weak)
  normalization of well-typed terms, which is **not proved**. With `NatRec` into any `Type u`, normalization is a
  logical-relations / model construction. Gödel's second incompleteness theorem rules out proving it in Lean for the
  whole universe hierarchy `∀ u, Type u`. Even for a fixed bound `u ≤ K`, which the issue allows, it was not attempted.
  No set-theoretic model at a fixed universe bound is constructed either.
* **The universe rules are not checked by any theorem.** A copy of the file with `HasType.type` changed to
  `type u : type u`, `inferImpl (type u)` changed to return `type u`, and the `decide` example for `Type 0 : Type 0`
  flipped to `= true`, passes `lean` with exit 0 and the same axioms for all 14 audited theorems (run once by an
  independent review, then once more by us). `Type : Type` is inconsistent (Girard/Hurkens), so closed proofs of
  `Pi A:Type 0. A` exist there; they just have no normal form. The "modulo normalization" theorems therefore say
  nothing about the universe check. What guards it: that one `decide` example, the requirement that the algorithm match
  `HasType` (mutant M1 below only shows that the algorithm and `HasType` disagree when one side alone is changed), and
  Kani's `prove_type_not_in_itself`. A consistency proof at a fixed universe bound, which would close this gap, is not
  done. The elimination rules, by contrast, are constrained: dropping the `Eq` premise of `EqRec` would make a normal
  closed proof of `0 = 1` typable [R, by reading; not run].
* **Untyped conversion.** The conversion rule has no premise that the target type is well-typed (the convention of
  reduction-based kernels). The equivalence with the typed-conversion presentation is not proved [U]. For a target
  that is itself well-typed, e.g. `Eq Nat 0 1`, this does not matter for the statements above.
* **Termination of the checker** (fuel is universally quantified; nothing is claimed about the Rust stack).

### Calibration (mutants of the Lean file)

Each mutant is the full file with one textual change; expected result exit 1.

| Mutant | Result |
|---|---|
| `inferImpl (type u)` returns `type u` (type in type) | exit 1 (Part 2 proof fails, because the algorithm no longer matches `HasType`). Changing `HasType.type` the same way and flipping one example gives exit 0: see "The universe rules are not checked" above |
| `defEqImpl` treats any two universes as equal | exit 1 |
| `motiveOk` drops the motive-domain check (`EqRec`/`NatRec` motive) | exit 1 |
| `upSub` forgets to lift under a binder (capture) | exit 1 (fails in the substitution algebra of Part 1). **Part 2 alone does not detect it** (exit 0 on Part 2 only), because the declarative rules and the algorithm share `inst`; only Part 1 (subject reduction and its lemmas) makes the substitution meaningful |
| `upRen` forgets to shift | exit 1 |
| J rule reduces `EqRec … (Refl …)` to `y` instead of `px` | exit 1 (subject reduction fails) |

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
| 9 | `check` error branch: `pretty_single`, `reduction_hint` (display only, budgeted by `NORMALIZE_FUEL`/`HINT_MAX_NODES`) | not modeled | [R] They cannot affect the verdict: they run only after `def_eq` has returned `false`, and the `Err` propagates with `?` up to `main`, which exits 1. No caller recovers from an `Err` (no `or_else`/`is_err` on this path). The hint does advance the counter, but only on a path that rejects |
| 10 | duplicate `(def name …)` rejected; a name sees only earlier defs | definitions are indices, so no names | Handled by the converter in §3 (duplicates rejected in the front end; forward and self references become unbound variables) |
| 11 | fresh-name counter `usize` | none | **Changed on this branch**: every increment goes through `fresh`, which uses `checked_add`, and overflow ends the run with exit 1 (`REJECTED: internal error: fresh-name counter overflow`). Before, `*c += 1` wrapped in release builds, so two binders could share a name. Not reachable in practice on 64-bit [R] |
| 12 | unbounded recursion in `whnf`/`def_eq`/`infer`/`subst` | fuel | Deep terms can overflow the Rust stack. The process then aborts (SIGABRT, exit 134). That is a rejection, never `VERIFIED`; `xiryu.py prove` treats any exit code other than 0/1 as `ERROR` (exit 2). Lean's out-of-fuel is a rejection |
| 13 | `MAX_NAT_LITERAL = 1024` (parser) | not modeled | Literals above 1024 are parse errors (front end) |
| 14 | `HashMap` contexts | `List` | Same lookup/insert semantics for the operations used [R] |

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

Final run, on this branch's release binary (fresh-counter change included) and the final `XiryuTTSoundness.lean`:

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

## 4. Kani (bounded checks of the Rust code)

Command: `cd xiryu-kernel && (ulimit -v 25000000; cargo kani)` → `12 successfully verified harnesses, 0 failures`,
exit 0, 819 s wall (Kani 0.68.0 / CBMC 6.11.0; the 3 DRAT harnesses of `main.rs` included). `Cargo.toml` enables
Kani's `stubbing` feature under `[package.metadata.kani]` (metadata only; no dependency).

| Harness (`kani_proofs::`) | Checks | Bounds | Time |
|---|---|---|---|
| `prove_fresh_never_wraps` | below `usize::MAX` the counter advances by exactly 1; at `MAX` it exits with code 1 and never returns | any `usize` | 0.07 s |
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

## 5. What the Lean proof does NOT guarantee about the Rust binary

* The Rust ↔ Lean correspondence (rows 2–6) is argued in §2 and tested in §3. It is not proved.
* Parsing, the `(def …)` loop's name handling, and `main`'s I/O are outside the model.
* Unconditional consistency is not proved (§1): an accepted proof of `0 = 1` would have no normal form, but the
  absence of such a term rests on normalization, which is not proved.
* Stack exhaustion and termination are outside the model. Only the fact that an abort is not `VERIFIED` is relied on.
