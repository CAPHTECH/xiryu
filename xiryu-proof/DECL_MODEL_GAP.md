# Declarative DSFL Semantics to CNF: Assurance Boundary and Gap Analysis

Scope: `XiryuDeclSoundness.lean`, `XiryuDeclBMC.lean` and `XiryuDeclFinite.lean` (Lean 4.36.0) against the Rust declarative DSFL pipeline
in `xiryu-forge-rs/` (`crates/xiryu-decl-ir/`, `crates/xiryu-decl-xry/`, `crates/xiryu-decl-semantics/`,
`src/decl.rs`, `src/tv.rs`, `src/xry_parser.rs`, `src/cnf.rs`) and the proof checker in `xiryu-kernel/`.

This document addresses Issues #165 and #200: mapping what is **proved in Lean**, what is **checked per run by
`xiryu-kernel`**, what is **corroborated by Rust correspondence tests**, and what remains **assumed or
out of scope**. Labels follow `xiryu-proof/MODEL_GAP.md`: **[R]** = reasoning/inference (with the
condition under which it would be wrong); **[U]** = not verified. Everything else is directly observed
by the commands recorded in §6.

> **Do not overclaim.** This work proves semantics preservation in Lean for a minimal Bool
> safety fragment starting *after* the shared `xiryu-decl-ir` frontend, separately proves finite value representations, and links that Lean model to
> the Rust implementation via finite correspondence and fault-injection tests. It does **not** prove
> "full declarative DSFL", does **not** prove the `.dsl`/`.toml` parser or macro expander, and does
> **not** establish a machine-checked refinement proof of the Rust compiler or binaries.

---

## 1. End-to-End Pipeline and Assurance Boundary

```
  .dsl spec + .toml schema (+ included files)
                  │
                  ▼
  [Stage 1] Shared frontend: xiryu-decl-ir
            (TOML schema load, include resolution, [exprs.*]/[effects.*]/[properties.*]
             macro expansion, [defaults], `flags` implicit `init not <f>`, container
             desugaring, .dsl lexer & parser -> DeclarativeSpec IR)
                  │
        ┌─────────┴─────────────────────────────┐
        ▼                                       ▼
  [Stage 2: Path A]                       [Stage 3: Path B]
  xiryu-decl-xry::emit_xry (.xry text)    xiryu-decl-semantics::build_semantics
        │                                       │
        ▼                                       ├──▶ tv.rs (1-step DRAT TV: Path A ↔ Path B,
  xry_parser::parse_xry_spec                    │     UNSAT certified by xiryu-kernel)
    - neg_raw (not-literal/const folding)       └──▶ explore.rs (explicit BFS / LTL search)
    - make_unchanged_bool_ast (implicit frame)
        │
        ▼
  cnf.rs::to_nnf + CnfEmitter + build_safety(_, 1, true, false)
        │  (DIMACS CNF)
        ▼
  [Stage 4] CaDiCaL SAT solver (UNTRUSTED)
        │  (DRAT proof on UNSAT; assignment on SAT)
        ▼
  [Stage 5] xiryu-kernel (isolated DRAT/RUP proof checker)
```

### Comparison with `docs/proposals/translator-proof.md` (Legacy Python DSFL vs Declarative DSFL)

`docs/proposals/translator-proof.md` analyzed the legacy Python `domains/approval_flow/` plugin, where
`translator.py` and `reference.py` had **separate parsers** over the raw `.dsl` text. Declarative TOML
DSFLs have a fundamentally different architecture:

* Both Path A (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`) depend on and consume the **same**
  `DeclarativeSpec` produced by `xiryu-decl-ir::parser::parse_declarative_spec`.
* Consequently, runtime 1-step DRAT translation validation (`tv.rs`) and Path B explicit-state
  exploration (`explore.rs`) can catch divergence *between* Path A and Path B after `xiryu-decl-ir`,
  but **cannot** catch bugs inside `xiryu-decl-ir` itself (such as schema loading, `include` resolution,
  macro expansion, `flags` implicit `init not <f>` desugaring, or `.dsl` parsing).
* For this reason, the formal semantic starting point in `XiryuDeclSoundness.lean` is explicitly the
  post-`xiryu-decl-ir` structured AST (`FragSpec`), and the entire `xiryu-decl-ir` frontend is recorded
  as **assumed / outside the proved scope**.

### Stage-by-Stage Assurance Table

| Stage | Rust / TCB component | Assurance status | What is established | What remains assumed / unproved |
| :--- | :--- | :--- | :--- | :--- |
| **0. Input & modeling** | User `.dsl`, `.toml` schema, `include`d files | **Assumed** | Nothing formally checked about real-world fidelity | Whether the spec and schema accurately capture the user's intent |
| **1. Shared frontend** | `crates/xiryu-decl-ir/` (`schema.rs`, `parser.rs`, `expr.rs`) | **Assumed (not proved)** | Unit/integration tests & runtime parser error checks | TOML schema loading, `include` resolution, `[exprs.*]`/`[effects.*]`/`[properties.*]` macros, `[defaults]`, `flags` implicit `init not <f>`, container desugaring, `.dsl` lexing/parsing, syntactic `modified` collection |
| **2a. Path A `.xry` round-trip** | `crates/xiryu-decl-xry/src/lib.rs` + `src/xry_parser.rs` | **Partially modeled in Lean** (minimal fragment) | Lean models `xry_parser::neg_raw` (`foldNot`) and `make_unchanged_bool_ast` (`makeUnchanged`) and proves both preserve semantics (`evalBExpr_foldNot`, `evalBExpr_actionEffectWithFrame`); tested by 35-spec Lean↔Rust exact CNF match | Text printing in `emit_xry` and text parsing in `parse_xry_spec` (parenthesization, precedence, identifier escaping, `ActionSpec` framing outside Bool vars) |
| **2b. Path A CNF compilation** | `src/cnf.rs` (`to_nnf`, `make_and`, `make_or`, `CnfEmitter`, `build_safety`) | **Proved in Lean model** (minimal fragment) + **Rust correspondence tests** | Both directions proved in `XiryuDeclSoundness.lean` (`compileDeclStep1_sem_iff`, `compileStep1_sem_iff`, `compileStep0Shifted_sem_iff`); 35/35 exact CNF matches & 3,008 exhaustive state pairs in Rust | Rust-to-Lean correspondence is empirical (not machine-checked refinement); §§2a–2b describe the additional composition and domain proofs |
| **3. Path B reference & 1-step TV** | `crates/xiryu-decl-semantics/` + `src/tv.rs` + `src/explore.rs` | **Frame equivalence proved in Lean** (minimal fragment) + **per-run kernel TV** | `pathB_actionRel_iff` proves `(cur ∧ next) ∨ (¬cur ∧ ¬next)` equals Path A's `makeUnchanged` and direct `FrameHolds`; 1-step DRAT TV certifies Path A ↔ Path B per run via `xiryu-kernel` | Shares `xiryu-decl-ir` with Path A; `explore.rs` BFS/LTL engine is not formally proved |
| **4. SAT solver** | CaDiCaL | **Untrusted** | UNSAT claims must carry a DRAT proof verified by `xiryu-kernel`; SAT witnesses are checked against every clause and replayed concretely | Completeness/termination/performance; solver bugs can only cause rejection or timeout, not unsound UNSAT |
| **5. Proof checker (TCB)** | `xiryu-kernel/src/main.rs` | **Proved in Lean model** (`XiryuSoundness.lean`) | `verifyImpl_sound` / `xiryu_kernel_sound` / `watchedRup_sound`: accepted DRAT proof implies `∀ v, evalCNF v f = false` | Documented in `xiryu-proof/MODEL_GAP.md` (DIMACS/DRAT parsers, `i32` bounds, informal Rust↔Lean gap, Kani bounds) |

---

## 2. What Is Formally Proved in `xiryu-proof/XiryuDeclSoundness.lean`

### Reused Interface from `XiryuSoundness.lean`

The files use Lean 4.36.0 without a Lake project. Both extensions import
`XiryuDeclSoundness`. Its `DeclSoundness.Lit` and the kernel model's `Lit`
are separate structures with matching fields. The UNSAT proposition in
`verifyImpl_sound` has the mathematical form needed by the safety theorems.
A machine-checked bridge between these two Lean types remains open.

### Proved Minimal Fragment (`FragSpec`)

A `FragSpec` consists of:
* `numVars : Nat` — finite number of Boolean state variables (`0 .. numVars - 1`), corresponding to
  `VarKind::Var | VarKind::Flag` declarations in `DeclarativeSpec`.
* `inits : List BExpr` — initial-state Boolean constraints (no `next.` references).
* `assumes : List BExpr` — static Boolean assumptions enforced at every state (no `next.` references).
* `actions : List Action` (non-empty) — each `Action` has a 1-state `guard : BExpr` (no `next.`),
  a 2-state `effect : BExpr` (may reference current and `next.` variables), and `modified : List Nat`
  (all other variables `< numVars` are implicitly framed: `s1 i = s0 i`).
* `forbid : BExpr` — a single 1-state safety violation condition (no `next.` references).

Boolean expressions `BExpr` cover all propositional connectives of the fragment:
`const`, `lit (pos, isNext, idx)`, `not`, `and`, `or`, `imp`, `iff`.

### Modeled Compiler Pipeline (`compileDeclStep1`)

`compileDeclStep1 spec := compileStep1 (xryNormalizeSpec spec)` mirrors the exact Rust Path A
compilation (`xiryu-decl-xry` → `xry_parser` → `cnf::build_safety(_, 1, true, false)`):

1. **`xryNormalizeSpec` / `foldNot`**: mirrors `xry_parser.rs::neg_raw` (folds `not const`, `not lit`, `not (not e)`).
2. **`actionEffectWithFrame` / `makeUnchanged`**: mirrors `xry_parser.rs::make_unchanged_bool_ast`
   (for each `i < numVars` with `i ∉ modified`, appends `(cur_i -> next_i) ∧ (¬cur_i -> ¬next_i)`).
3. **`toNNF` / `makeAnd` / `makeOr`**: mirrors `cnf.rs::to_nnf`, `make_and`, `make_or`
   (including simple-operand `Iff` expansion vs compound `Iff` retention).
4. **`emitImplies` / `tseitinBool`**: mirrors `cnf.rs::CnfEmitter` including:
   * `And`-guard factoring (`guards.length > 1 && items.length > 1`),
   * `Or` tautology short-circuit (`Const(true)`),
   * `Or` distribution over a single simple `And` child when `guards.length + simpleLits.length ≤ 4`,
   * fresh Tseitin allocation for compound `Or` children (`emitOrComps`) and compound `Iff` operands (`tseitinBool`).
5. **`compileStep1State`**: mirrors `cnf.rs::build_safety(spec, 1, true, false)`:
   * state 0 vars `1 .. n`, state 1 vars `n+1 .. 2n`, action selectors `2n+1 .. 2n+m`,
   * emits `inits@0`, `assumes@0`, `assumes@1`, `oneHotClauses` on action selectors,
     guarded `actions@0` (`[-av] → guard`, `[-av] → effect_with_frame`),
   * allocates `bv`, emits `[-bv] → forbid@1`, and pushes `[bv]`.

### Main Theorems (all verified with `set_option warningAsError true` and `#assert_std_axioms`)

Every theorem below depends ONLY on Lean standard axioms `{propext, Quot.sound, Classical.choice}`
(zero `sorry`, zero `Lean.ofReduceBool` / `native_decide`):

| Theorem | Statement (informal) |
| :--- | :--- |
| `evalNnf_toNNF` | `evalNnf s0 s1 (toNNF e neg) = if neg then !(evalBExpr s0 s1 e) else evalBExpr s0 s1 e` |
| `evalBExpr_actionEffectWithFrame` | `evalBExpr s0 s1 (actionEffectWithFrame n a) = true ↔ evalBExpr s0 s1 a.effect = true ∧ FrameHolds n a.modified s0 s1` |
| `pathB_actionRel_iff` | Path B's `(cur ∧ next) ∨ (¬cur ∧ ¬next)` frame encoding is equivalent to `Action.StepSem` (and Path A's `makeUnchanged`) |
| `emitImplies_spec` / `tseitinBool_spec` | **Both directions** (soundness + auxiliary-variable extension completeness) for `CnfEmitter` (`emitImplies`, `emitAndList`, `emitOrComps`, `tseitinBool`) |
| `compileStep1_sem_iff` | **Both directions** on `BoolAst`: `spec.Step1Violation s0 s1 ↔ ∃ v, AgreesState spec.numVars s0 s1 v ∧ evalCNF v (compileStep1 spec) = true` |
| `compileDeclStep1_sem_iff` | **Both directions** on post-`xiryu-decl-ir` `FragSpec`: `spec.Step1Violation s0 s1 ↔ ∃ v, AgreesState spec.numVars s0 s1 v ∧ evalCNF v (compileDeclStep1 spec) = true` |
| `compileDeclStep1_unsat_implies_safe` / `compileStep1_unsat_implies_safe` | **UNSAT bridge to `XiryuSoundness`**: `(∀ v, evalCNF v (compileDeclStep1 spec) = false) → ∀ s0 s1, ¬ spec.Step1Violation s0 s1` |
| `compileStep1_sat_implies_violation` | **SAT soundness**: any satisfying valuation `v` decodes directly via `decodeState` to a concrete violating state pair `(s0, s1)` |
| `compileStep0Shifted_sem_iff` | **Both directions** for step-0 safety with auxiliary IDs shifted to `2*n + 1` (`compileStep0Shifted`, vs `cnf.rs::build_safety(_, 0, true, false)` which starts at `n + 1`): `spec.Step0Violation s0 ↔ ∃ v, AgreesState spec.numVars s0 s0 v ∧ evalCNF v (compileStep0Shifted spec) = true` |
| `exViolSpec_sat` / `exSafeSpec_unsat` | Pure kernel-checked non-vacuity: `exViolSpec` is well-formed and SAT (`s0=(F,T), s1=(T,T)`), while `exSafeSpec` is well-formed and UNSAT for every valuation `v` |

---

## 2a. Bounded Boolean composition (#200)

`XiryuDeclBMC.lean` proves `compileBMC_sem_iff` for every well-formed Boolean
`FragSpec`, starting state and natural depth k. The initial constraints apply
only at time 0. Each of k guarded, framed edges connects consecutive states,
assumptions hold at times 0 through k, and the single forbidden expression
holds at k. At zero there is no edge. `badRun_iff_sat` existentially quantifies
the starting state. `bounded_bad_iff_sat` ranges over separate queries for
0 ≤ k ≤ bound, including deadlocks that cannot be extended.

The proof composes the shifted zero-step and one-step encoders. It shares
the boundary state, separates auxiliary IDs, and repeats boundary assumptions.
Its sparse variable numbers are for the proof model only. Rust emits a dense
layout and checks rules once per time. The Rust test
`bounded_bool_traces_and_shifted_bad_time` exhausts 5,456 fixed traces across
two models, both initial values of the toggled bit and depths 0 through 4.
It moves the final property to each earlier time. A strict toggle makes
even shifts equivalent. Allowing a true bit to stay true exposes every
shift in this corpus. In `bounded_violation_can_end_in_deadlock`
the only violation ends at depth one. Queries at zero, two and three are
unsatisfiable, so checking only the maximum depth would miss it.
The exact clause comparison in §6 is still restricted to depth one.

Run from `xiryu-proof/` with the pinned toolchain.

```sh
export LEAN_PATH="$(mktemp -d)"
lean -o "$LEAN_PATH/XiryuDeclSoundness.olean" XiryuDeclSoundness.lean
lean XiryuDeclBMC.lean
lean XiryuDeclFinite.lean
```

## 2b. Finite value representation (#200)

`XiryuDeclFinite.lean` proves `domainCNF_iff` for a block of consecutive
atoms at any base. One positive clause and pairwise negative clauses accept
exactly the codes with one selected index. `enum_iff` associates each such
index with a label in a duplicate-free list in declaration order. `int_iff`
associates index j with lo + j in the inclusive interval [lo, hi]. The proof
uses mathematical integers. A singleton requires its sole bit, and an empty
domain has no satisfying code.

The Rust test `finite_codes_bounds_and_missing_range_constraints` fixes every
code for singleton and three-label enums and integers -2..-2 and -2..1.
It checks the unconditional query and equality to each value at depth zero.
Removing the positive clause admits the all-zero code. Removing pairwise
exclusions admits a two-bit code for each non-singleton domain.

`finite_blocks_at_each_time` enumerates all 32,768 bit patterns for a mixed
integer and enum model at times 0, 1 and 2. Of the 216 legal traces, an
injected cross-field exclusion removes exactly the 36 with level 0 and
color green in the middle state. The test checks the complete query with
`havoc` and a second query with the actions removed. The latter isolates the
domain constraints because the lowered action can independently exclude an
empty next-state code. Only the isolated query is mutated. Removing one
positive or negative clause per block and time exposes 12 invalid assignments.

The proof
does not establish Rust integer conversion, typed expression lowering,
arithmetic operations, or composition of typed transitions across time.

## 3. Explicitly Out-of-Scope Syntax, Preprocessing, and Modes

The Lean proof does **not** cover any of the following (all remain outside the proved fragment):

* **Frontend & preprocessing (`xiryu-decl-ir`)**:
  * `.toml` schema parsing and validation, `include` file loading, `[defaults]` injection;
  * `[exprs.*]`, `[effects.*]`, `[properties.*]` macro expansion;
  * `flags` implicit `init not <flag>` injection (happens inside `xiryu-decl-ir` before `FragSpec`);
  * `#:` annotations, `domain extract`, `domain sql-extract`;
  * `.dsl` text lexing/parsing and `.xry` text pretty-printing/parsing (`emit_xry`, `parse_xry_spec` beyond `neg_raw` and Bool `make_unchanged_bool_ast`).
* **State & expression features**:
  * `enum` and bounded `int` beyond §2b, `counter`, `role` / `user` / `record` / `deny`;
  * containers (`pool`, `queue`, `bag`) and container desugaring;
  * `havoc(...)`, explicit `unchanged(...)`, `action_taken(...)`, raw `trans` directives;
  * multiple `forbid` / `invariant` clauses combined in one safety query (the Lean theorem models a single `forbid`; in `cnf.rs` multiple `forbid`s emit a disjunction `[bv_0, ..., bv_{k-1}]`).
* **Verification modes & commands**:
  * the exact Rust multi-step allocation and emission order (see §2a);
  * `induction` (`k-induction`), `ltl`, `ltl_complete`, fairness (`fair`, `weak_fair`, `strong_fair`), `stutter`;
  * `refine`, `diff`, `structure`, `meta`, `trace`, `conformance`, `guard`.

---

## 4. Distinguishing the Four Assurance Layers

When reporting verification results for declarative DSFL specs, keep these four layers distinct:

1. **Lean model theorems** (`XiryuDeclSoundness.lean`, `XiryuDeclBMC.lean`, `XiryuDeclFinite.lean`, `XiryuSoundness.lean`):
   Universal mathematical statements over the Lean data structures (`FragSpec`, `CNF`, `ProofStep`),
   checked once by the Lean 4 kernel under standard axioms. They rule out logical/algorithmic bugs in
   the *modeled* lowering, framing, Tseitin encoding, and RUP checker for all inputs in the fragment.
2. **Rust implementation correspondence & fault-injection checks** (`decl_soundness_correspondence.rs`,
   `decl_correspondence.py`):
   Reproducible *finite* tests linking the real Rust crates to the Lean model. They demonstrate exact
   clause-for-clause and variable-count-for-variable-count equality on 35 tested specs (10 hand-crafted
   corpus + 25 seeded random specs, 3,008 exhaustive state pairs), three-way agreement with Path B,
   and reliable detection of injected translator faults (`guard-inversion`, `missing-frame`, `drop-init`,
   `negate-forbid`, `drop-onehot`). They are strong empirical evidence, **not** a formal proof of the
   Rust source code.
3. **Kernel-accepted individual proofs** (`xiryu-kernel` at runtime):
   Per-spec, per-run certificates. On a given `.dsl` run, `xiryu-kernel` certifies that:
   * the specific emitted verification CNF is UNSAT, and
   * (via 1-step DRAT TV) Path A's 1-step CNF agrees with Path B's `BSemantics` on that specific
     post-`xiryu-decl-ir` IR.
   A kernel-accepted proof covers only that specific run and CNF—not other specs or `xiryu-decl-ir`.
4. **Remaining assumptions**:
   * `xiryu-decl-ir` parsing, schema loading, macro expansion, and desugaring;
   * Rust code paths not exercised by the correspondence corpus (and the informal Rust↔Lean gap for
     both `xiryu-forge-rs` and `xiryu-kernel`, see `xiryu-proof/MODEL_GAP.md`);
   * Rust compiler (`rustc`), Lean runtime, OS, and hardware;
   * Fidelity of the user's `.dsl` and `.toml` model to their real-world system.

---

## 5. Known Structural Gap Items (Rust vs Lean Model)

| # | Area | Rust (`xiryu-forge-rs`) | Lean (`XiryuDeclSoundness.lean`) | Risk / Status |
| :--- | :--- | :--- | :--- | :--- |
| G1 | Text `.xry` round-trip | `emit_xry` prints `.xry` text; `parse_xry_spec` lexes/parses it back with operator precedence and `neg_raw` | Models `neg_raw` (`foldNot`) structurally on `BExpr`; does not model string formatting/lexing/parsing | **[R]** `emit_xry` parenthesizes every compound expression, so `parse_xry_spec` recovers the same tree modulo `neg_raw`. Wrong if a precedence/escaping bug exists in `emit_xry` or `parse_xry_spec`; checked on 35 specs by `decl_correspondence.py` (35/35 exact match). |
| G2 | `modified` set computation | `xiryu-decl-ir` collects `next.*` variables syntactically from `effect` (and `xry_parser` re-collects `next.*` from parsed `BoolAst`) | `Action.modified` is an explicit field of `FragSpec` | **[R]** On the minimal Bool fragment without `havoc` or macros, `xiryu-decl-ir` and `xry_parser` collect the same `next.*` variable set. Wrong if `neg_raw` or `emit_xry` ever drops a `next.*` occurrence (none possible on `BExpr` since `neg_raw` never eliminates a `Lit`). Note: syntactic collection means `next.c` inside one branch of an `or` removes `c` from the frame of the whole action (observed in `compound_or_general_tseitin`). |
| G3 | Integer variable IDs | `i32` literals in `cnf.rs` (`1..i32::MAX`) | Unbounded `Nat` variable IDs (`Var := Nat`) | **[R]** Identical whenever `num_vars < 2^31 - 1`: `make_base_env`, `build_base_system`, and `lit_id` check `i32` bounds via `checked_add` / `checked_vid`, while `CnfEmitter::fresh` does unchecked `self.next_id += 1` and relies on upstream parser node budgets rather than checking `next_id` overflow directly. |
| G4 | `flags` vs `var` | `xiryu-decl-ir` lowers `flags a, b` to `VarKind::Flag` plus implicit `init not a`, `init not b` | Sees the already-emitted `inits` list in `FragSpec` | Implicit `init not <flag>` is part of Stage 1 (`xiryu-decl-ir`), therefore **assumed**, not proved in Lean. Tested in `decl_soundness_correspondence.rs` and `decl_correspondence.py`. |
| G5 | Fault-injection harness | `examples/decl_cnf_dump.rs` injects faults on parsed `Spec` after `parse_xry_spec` | N/A (clean model only) | Calibrates that both exact Lean↔Rust CNF diff and exhaustive state-pair equisatisfiability detect real translator bugs (`guard-inversion`, `missing-frame`, `drop-init`, `negate-forbid`, `drop-onehot`). |
| G6 | Named `sequence` blocks (#422) | `DeclarativeSpec::sequences` (`SequenceDef`) is kept explicit in `xiryu-decl-ir` and lowered independently by Path A (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`) into step-name `enum` PCs (`seq_<len>_<name>_pc`) and step actions (`sq_<len>_<name>__<label>`) | **Outside the minimal Bool `FragSpec` proof fragment** | Runtime 1-step DRAT TV (`Assurance: declarative+tv+explore`) certifies Path A ↔ Path B equivalence per run via `xiryu-kernel` (and `tests/sequence_tv.rs` fault-injection tests confirm PC mismatch fails TV), while `xiryu-decl-ir` parsing/validation and `SequenceDef` lowering itself are not formally proved in Lean. |

---

## 6. Reproducible Verification Commands and Recorded Results

All commands are run from the repository root (with Lean 4.36.0 from `xiryu-proof/lean-toolchain`).

### 6.1 Lean proof check & axiom audit

```sh
(cd xiryu-proof && lean XiryuSoundness.lean && lean XiryuTTSoundness.lean && lean XiryuDeclSoundness.lean)
```

Observed: exit `0`; every theorem in `XiryuDeclSoundness.lean` prints only standard axioms
`[propext, Classical.choice, Quot.sound]`:
* `DeclSoundness.evalNnf_toNNF`
* `DeclSoundness.evalBExpr_actionEffectWithFrame`
* `DeclSoundness.pathB_actionRel_iff`
* `DeclSoundness.emitImplies_spec`, `emitAndList_spec`, `emitOrComps_spec`, `tseitinBool_spec`
* `DeclSoundness.compileStep1_sem_iff`, `compileStep1_unsat_implies_safe`, `compileStep1_sat_implies_violation`
* `DeclSoundness.compileStep0Shifted_sem_iff`
* `DeclSoundness.compileDeclStep1_sem_iff`, `compileDeclStep1_unsat_implies_safe`
* `DeclSoundness.exViolSpec_sat`, `DeclSoundness.exSafeSpec_unsat`

### 6.2 Rust correspondence & fault-injection integration tests

```sh
(cd xiryu-forge-rs && cargo test --test decl_soundness_correspondence)
```

Observed: exit `0`, `10 passed; 0 failed`:
* `bounded_bool_traces_and_shifted_bad_time` and `bounded_violation_can_end_in_deadlock` (§2a)
* `finite_codes_bounds_and_missing_range_constraints` and `finite_blocks_at_each_time` (§2b)
* `minimal_fragment_exhaustive_three_way_correspondence` — 10 minimal-fragment `.dsl` specs, exhaustive
  three-way agreement (direct fragment semantics ↔ Path B `SemObject` ↔ Path A CNF auxiliary extension)
  across all `2^(2n)` state pairs;
* `fault_guard_inversion_is_caught` — caught at `s0=[false, false], s1=[false, true]`;
* `fault_missing_frame_is_caught` — caught at `s0=[false, false], s1=[true, true]`;
* `fault_drop_init_is_caught` — caught at `s0=[false, true], s1=[true, true]`;
* `fault_negate_forbid_is_caught` — caught at `s0=[false, false], s1=[true, false]`;
* `fault_drop_onehot_at_least_one_is_caught` — caught at `s0=[false, false], s1=[true, true]`.

### 6.3 Cross-language Lean ↔ Rust exact CNF correspondence & fault-injection calibration

```sh
(cd xiryu-forge-rs && cargo build --release --example decl_cnf_dump)
python3 xiryu-proof/decl_correspondence.py --dump-bin xiryu-forge-rs/target/release/examples/decl_cnf_dump
```

Observed: exit `0`:
```text
[decl_correspondence] OK: corpus=10, random=25 (seed=165), total_specs=35, exhaustive_state_pairs=3008, lean_exact_cnf_matches=35/35, faults_caught_sem=4/4, faults_caught_lean_diff=4/4
  - fault=guard-inversion (unlock_guard_safe): CAUGHT at s0=[False, False], s1=[False, True] (clean_sem=False, faulty_rust_cnf=True)
  - fault=missing-frame (frame_preserves_b): CAUGHT at s0=[False, False], s1=[True, True] (clean_sem=False, faulty_rust_cnf=True)
  - fault=drop-init (init_blocks_violation): CAUGHT at s0=[False, True], s1=[True, True] (clean_sem=False, faulty_rust_cnf=True)
  - fault=negate-forbid (forbid_negated): CAUGHT at s0=[False, False], s1=[True, False] (clean_sem=False, faulty_rust_cnf=True)
```
