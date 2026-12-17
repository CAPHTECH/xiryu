/-
  Formal Semantics Preservation Proof for a Minimal Declarative DSFL Fragment -> CNF
  Zero external dependencies (Lean 4 core only, no sorry)

  Pinned toolchain: leanprover/lean4:v4.36.0 (`xiryu-proof/lean-toolchain`).
  Verify with:
      cd xiryu-proof && lean XiryuDeclSoundness.lean
  or from the repository root:
      lean +leanprover/lean4:v4.36.0 xiryu-proof/XiryuDeclSoundness.lean

  `warningAsError` turns "declaration uses `sorry`" into an error, and
  `#assert_std_axioms` (end of file) fails if any proved theorem depends on
  any axiom outside `{propext, Quot.sound, Classical.choice}`.

  Scope (see `DECL_MODEL_GAP.md` for full assurance boundary & unproved assumptions):
    - Starting point: structured minimal declarative DSFL fragment AST (`FragSpec`),
      strictly AFTER TOML schema loading, `include` resolution, macro expansion,
      and surface `.dsl` parsing (`xiryu-decl-ir`).
    - Fragment: finite Bool state variables (`0 .. numVars - 1`), initial conditions
      (`inits`), static assumptions (`assumes`), non-empty guarded 1-step actions
      with implicit frame constraints on unmodified variables (`actions`), and a
      single safety violation condition (`forbid`).
    - Lowering & CNF encoding modeled faithfully after `xiryu-forge-rs`:
      `makeUnchanged` (`xry_parser.rs::make_unchanged_bool_ast`),
      `foldNot` (`xry_parser.rs::neg_raw`),
      `toNNF` / `makeAnd` / `makeOr` (`cnf.rs`),
      polarity-aware guarded Tseitin `emitImplies` / `tseitinBool` (`cnf.rs::CnfEmitter`),
      one-hot action selector encoding (`cnf.rs::build_base_system`),
      and `compileStep1` / `compileDeclStep1` / `compileStep0Shifted` (`cnf.rs::build_safety`).
    - Main theorems (both directions):
      * `compileStep1_sem_iff` and `compileDeclStep1_sem_iff`: concrete state pair
        `(s0, s1)` satisfies 1-step fragment violation semantics <-> fixing the state
        variables to `(s0, s1)` yields a satisfying assignment to all auxiliary CNF
        variables (action selectors and Tseitin variables).
      * `compileStep0Shifted_sem_iff`: analogous biconditional for 0-step violation
        with auxiliary variable IDs shifted to start at `2 * numVars + 1`.
      * `compileDeclStep1_unsat_implies_safe` / `compileStep1_unsat_implies_safe` /
        `compileStep1_sat_implies_violation`:
        bridge to `XiryuSoundness.lean` (`∀ v, evalCNF v cnf = false` implies no
        1-step violation; any satisfying CNF assignment decodes to a valid 1-step
        violation trace).
      * `pathB_actionRel_iff`: semantic equivalence between Path B's explicit
        frame formula (`xiryu-decl-semantics`) and Path A's `makeUnchanged` frame.

  NOT proved here:
    - Full declarative DSFL (enums, ints, counters, roles/users/records, pools,
      queues, bags, k-induction, LTL/fairness, `havoc`, multi-step `k > 1`).
    - Shared frontend (`xiryu-decl-ir`: TOML loading, `include`, macros, parsing).
    - Textual `.xry` round-trip (`xiryu-decl-xry` -> `xry_parser.rs`) or Rust
      compilation/runtime; correspondence with the Rust implementation is checked
      reproducibly by `xiryu-forge-rs/tests/decl_soundness_correspondence.rs` and
      `xiryu-proof/decl_correspondence.py`.
-/
import Lean

set_option warningAsError true

namespace DeclSoundness

/-! ## 1. CNF Interface (identical to `XiryuSoundness.lean`) -/

abbrev Var := Nat

structure Lit where
  var : Var
  pos : Bool
  deriving DecidableEq, Repr

def Lit.neg (l : Lit) : Lit :=
  { l with pos := !l.pos }

abbrev Clause := List Lit
abbrev CNF := List Clause
abbrev Valuation := Var → Bool

def evalLit (v : Valuation) (l : Lit) : Bool :=
  v l.var == l.pos

def evalClause (v : Valuation) (c : Clause) : Bool :=
  c.any (evalLit v)

def evalCNF (v : Valuation) (f : CNF) : Bool :=
  f.all (evalClause v)

theorem evalLit_neg (v : Valuation) (l : Lit) :
    evalLit v l.neg = !evalLit v l := by
  unfold evalLit Lit.neg
  cases v l.var <;> cases l.pos <;> rfl

theorem evalCNF_append (v : Valuation) (f g : CNF) :
    evalCNF v (f ++ g) = (evalCNF v f && evalCNF v g) := by
  simp [evalCNF, List.all_append]

theorem evalClause_append (v : Valuation) (c1 c2 : Clause) :
    evalClause v (c1 ++ c2) = (evalClause v c1 || evalClause v c2) := by
  simp [evalClause, List.any_append]

/-- All literals in a clause have variable ID strictly below `bound`. -/
def ClauseBounded (bound : Nat) (c : Clause) : Prop :=
  ∀ l ∈ c, l.var < bound

/-- All clauses in a CNF have every literal variable strictly below `bound`. -/
def CNFBounded (bound : Nat) (f : CNF) : Prop :=
  ∀ c ∈ f, ClauseBounded bound c

theorem clauseBounded_mono {b1 b2 : Nat} {c : Clause} (hle : b1 ≤ b2)
    (h : ClauseBounded b1 c) : ClauseBounded b2 c :=
  fun l hl => Nat.lt_of_lt_of_le (h l hl) hle

theorem cnfBounded_mono {b1 b2 : Nat} {f : CNF} (hle : b1 ≤ b2)
    (h : CNFBounded b1 f) : CNFBounded b2 f :=
  fun c hc => clauseBounded_mono hle (h c hc)

theorem evalClause_congr {v1 v2 : Valuation} {bound : Nat} {c : Clause}
    (hb : ClauseBounded bound c) (hag : ∀ x < bound, v1 x = v2 x) :
    evalClause v1 c = evalClause v2 c := by
  induction c with
  | nil => rfl
  | cons l ls ih =>
    have hl : l.var < bound := hb l List.mem_cons_self
    have hls : ClauseBounded bound ls := fun x hx => hb x (List.mem_cons_of_mem l hx)
    simp only [evalClause, List.any_cons, evalLit, hag l.var hl]
    congr 1
    exact ih hls

theorem evalCNF_congr {v1 v2 : Valuation} {bound : Nat} {f : CNF}
    (hb : CNFBounded bound f) (hag : ∀ x < bound, v1 x = v2 x) :
    evalCNF v1 f = evalCNF v2 f := by
  induction f with
  | nil => rfl
  | cons c cs ih =>
    have hc : ClauseBounded bound c := hb c List.mem_cons_self
    have hcs : CNFBounded bound cs := fun d hd => hb d (List.mem_cons_of_mem c hd)
    simp only [evalCNF, List.all_cons, evalClause_congr hc hag]
    congr 1
    exact ih hcs

def updateVal (v : Valuation) (x : Var) (b : Bool) : Valuation :=
  fun y => if y == x then b else v y

theorem updateVal_self (v : Valuation) (x : Var) (b : Bool) :
    updateVal v x b x = b := by
  simp [updateVal]

theorem updateVal_ne (v : Valuation) (x y : Var) (b : Bool) (hne : y ≠ x) :
    updateVal v x b y = v y := by
  simp [updateVal, hne]

/-! ## 2. Minimal Declarative DSFL Fragment AST and Direct Semantics -/

abbrev State := Nat → Bool

/-- Propositional boolean expressions over current/next boolean state variables. -/
inductive BExpr where
  | const (b : Bool)
  | lit (pos : Bool) (isNext : Bool) (idx : Nat)
  | not (e : BExpr)
  | and (es : List BExpr)
  | or (es : List BExpr)
  | imp (a b : BExpr)
  | iff (a b : BExpr)
  deriving Repr

/-- NNF expressions produced by `toNNF` (mirrors `cnf.rs::to_nnf`). -/
inductive NnfExpr where
  | const (b : Bool)
  | lit (pos : Bool) (isNext : Bool) (idx : Nat)
  | and (es : List NnfExpr)
  | or (es : List NnfExpr)
  | iff (lhs rhs : BExpr) (negated : Bool)
  deriving Repr

/-- Direct evaluation of a `BExpr` on a concrete state pair `(s0, s1)`. -/
def evalBExpr (s0 s1 : State) : BExpr → Bool
  | .const b => b
  | .lit pos isNext idx => (if isNext then s1 idx else s0 idx) == pos
  | .not e => !evalBExpr s0 s1 e
  | .and es => es.all (evalBExpr s0 s1)
  | .or es => es.any (evalBExpr s0 s1)
  | .imp a b => !evalBExpr s0 s1 a || evalBExpr s0 s1 b
  | .iff a b => evalBExpr s0 s1 a == evalBExpr s0 s1 b

/-- Evaluation of an `NnfExpr` on `(s0, s1)`. -/
def evalNnf (s0 s1 : State) : NnfExpr → Bool
  | .const b => b
  | .lit pos isNext idx => (if isNext then s1 idx else s0 idx) == pos
  | .and es => es.all (evalNnf s0 s1)
  | .or es => es.any (evalNnf s0 s1)
  | .iff a b neg =>
    let eq := evalBExpr s0 s1 a == evalBExpr s0 s1 b
    if neg then !eq else eq

/-- Step-indexed evaluation: at step 0 `(s0, s1)`; at step 1 `(s1, s1)` (for 1-state `NoNext` formulas). -/
def evalBExprAt (s0 s1 : State) (t : Nat) (e : BExpr) : Bool :=
  if t == 0 then evalBExpr s0 s1 e else evalBExpr s1 s1 e

def evalNnfAt (s0 s1 : State) (t : Nat) (e : NnfExpr) : Bool :=
  if t == 0 then evalNnf s0 s1 e else evalNnf s1 s1 e

theorem evalNnfAt_and (s0 s1 : State) (t : Nat) (items : List NnfExpr) :
    evalNnfAt s0 s1 t (.and items) = items.all (evalNnfAt s0 s1 t) := by
  unfold evalNnfAt
  cases ht : (t == 0) <;> simp [evalNnf]

theorem evalNnfAt_or (s0 s1 : State) (t : Nat) (items : List NnfExpr) :
    evalNnfAt s0 s1 t (.or items) = items.any (evalNnfAt s0 s1 t) := by
  unfold evalNnfAt
  cases ht : (t == 0) <;> simp [evalNnf]

/-- Every variable index referenced by `e` is `< numVars`. -/
@[simp] def BExpr.InBounds (n : Nat) : BExpr → Prop
  | .const _ => True
  | .lit _ _ idx => idx < n
  | .not e => e.InBounds n
  | .and es => ∀ e ∈ es, e.InBounds n
  | .or es => ∀ e ∈ es, e.InBounds n
  | .imp a b => a.InBounds n ∧ b.InBounds n
  | .iff a b => a.InBounds n ∧ b.InBounds n

@[simp] def NnfExpr.InBounds (n : Nat) : NnfExpr → Prop
  | .const _ => True
  | .lit _ _ idx => idx < n
  | .and es => ∀ e ∈ es, e.InBounds n
  | .or es => ∀ e ∈ es, e.InBounds n
  | .iff a b _ => a.InBounds n ∧ b.InBounds n

/-- `e` is a 1-state expression (contains no `next.` references). -/
@[simp] def BExpr.NoNext : BExpr → Prop
  | .const _ => True
  | .lit _ isNext _ => isNext = false
  | .not e => e.NoNext
  | .and es => ∀ e ∈ es, e.NoNext
  | .or es => ∀ e ∈ es, e.NoNext
  | .imp a b => a.NoNext ∧ b.NoNext
  | .iff a b => a.NoNext ∧ b.NoNext

@[simp] def NnfExpr.NoNext : NnfExpr → Prop
  | .const _ => True
  | .lit _ isNext _ => isNext = false
  | .and es => ∀ e ∈ es, e.NoNext
  | .or es => ∀ e ∈ es, e.NoNext
  | .iff a b _ => a.NoNext ∧ b.NoNext

/-- Well-formedness of an expression evaluated at step `t` in a 1-step (`k = 1`) system:
    at `t = 0`, `next.` references step `1`; at `t = 1`, `NoNext` forbids `next.`. -/
def BExpr.ValidAt (n t : Nat) (e : BExpr) : Prop :=
  e.InBounds n ∧ (t = 0 ∨ (t = 1 ∧ e.NoNext))

def NnfExpr.ValidAt (n t : Nat) (e : NnfExpr) : Prop :=
  e.InBounds n ∧ (t = 0 ∨ (t = 1 ∧ e.NoNext))

theorem evalBExpr_noNext_irrel : ∀ {e : BExpr}, e.NoNext → ∀ (s0 s1 s2 : State),
    evalBExpr s0 s1 e = evalBExpr s0 s2 e
  | .const _, _, _, _, _ => by simp [evalBExpr]
  | .lit _ false _, _, _, _, _ => by simp [evalBExpr]
  | .lit _ true _, h, _, _, _ => by simp at h
  | .not sub, h, s0, s1, s2 => by
    simp only [BExpr.NoNext] at h
    simp only [evalBExpr]
    rw [evalBExpr_noNext_irrel h s0 s1 s2]
  | .and es, h, s0, s1, s2 => by
    simp only [BExpr.NoNext] at h
    simp only [evalBExpr]
    have hlist : ∀ (xs : List BExpr),
        (∀ x ∈ xs, evalBExpr s0 s1 x = evalBExpr s0 s2 x) →
        xs.all (evalBExpr s0 s1) = xs.all (evalBExpr s0 s2) := by
      intro xs ih
      induction xs with
      | nil => rfl
      | cons x xs' ihxs =>
        simp only [List.all_cons, ih x List.mem_cons_self,
          ihxs (fun y hy => ih y (List.mem_cons_of_mem x hy))]
    exact hlist es (fun x hx => evalBExpr_noNext_irrel (h x hx) s0 s1 s2)
  | .or es, h, s0, s1, s2 => by
    simp only [BExpr.NoNext] at h
    simp only [evalBExpr]
    have hlist : ∀ (xs : List BExpr),
        (∀ x ∈ xs, evalBExpr s0 s1 x = evalBExpr s0 s2 x) →
        xs.any (evalBExpr s0 s1) = xs.any (evalBExpr s0 s2) := by
      intro xs ih
      induction xs with
      | nil => rfl
      | cons x xs' ihxs =>
        simp only [List.any_cons, ih x List.mem_cons_self,
          ihxs (fun y hy => ih y (List.mem_cons_of_mem x hy))]
    exact hlist es (fun x hx => evalBExpr_noNext_irrel (h x hx) s0 s1 s2)
  | .imp a b, h, s0, s1, s2 => by
    simp only [BExpr.NoNext] at h
    simp only [evalBExpr]
    rw [evalBExpr_noNext_irrel h.1 s0 s1 s2, evalBExpr_noNext_irrel h.2 s0 s1 s2]
  | .iff a b, h, s0, s1, s2 => by
    simp only [BExpr.NoNext] at h
    simp only [evalBExpr]
    rw [evalBExpr_noNext_irrel h.1 s0 s1 s2, evalBExpr_noNext_irrel h.2 s0 s1 s2]

/-- Guarded 1-step action with explicit `modified` variable list (all other variables `< numVars`
    are preserved by the implicit frame constraint). -/
structure Action where
  guard : BExpr
  effect : BExpr
  modified : List Nat
  deriving Repr

/-- Minimal declarative DSFL fragment specification. -/
structure FragSpec where
  numVars : Nat
  inits : List BExpr
  assumes : List BExpr
  actions : List Action
  forbid : BExpr
  deriving Repr

def FragSpec.WF (spec : FragSpec) : Prop :=
  spec.actions ≠ [] ∧
  (∀ e ∈ spec.inits, e.InBounds spec.numVars ∧ e.NoNext) ∧
  (∀ e ∈ spec.assumes, e.InBounds spec.numVars ∧ e.NoNext) ∧
  (∀ a ∈ spec.actions, a.guard.InBounds spec.numVars ∧ a.guard.NoNext ∧ a.effect.InBounds spec.numVars) ∧
  (spec.forbid.InBounds spec.numVars ∧ spec.forbid.NoNext)

/-- Direct semantic frame condition: every variable `< numVars` not in `modified` is unchanged. -/
def FrameHolds (numVars : Nat) (modified : List Nat) (s0 s1 : State) : Prop :=
  ∀ i < numVars, i ∉ modified → s1 i = s0 i

/-- Direct 1-step transition semantics of a single guarded action with implicit framing. -/
def Action.StepSem (numVars : Nat) (a : Action) (s0 s1 : State) : Prop :=
  evalBExpr s0 s1 a.guard = true ∧
  evalBExpr s0 s1 a.effect = true ∧
  FrameHolds numVars a.modified s0 s1

/-- Direct initial-state validity (`inits` and `assumes` hold on `s0`). -/
def FragSpec.InitValid (spec : FragSpec) (s0 : State) : Prop :=
  spec.inits.all (evalBExpr s0 s0) = true ∧
  spec.assumes.all (evalBExpr s0 s0) = true

/-- Direct 0-step safety violation semantics at state `s0`. -/
def FragSpec.Step0Violation (spec : FragSpec) (s0 : State) : Prop :=
  spec.InitValid s0 ∧
  evalBExpr s0 s0 spec.forbid = true

/-- Direct 1-step safety violation semantics on concrete state pair `(s0, s1)`. -/
def FragSpec.Step1Violation (spec : FragSpec) (s0 s1 : State) : Prop :=
  spec.InitValid s0 ∧
  spec.assumes.all (evalBExpr s1 s1) = true ∧
  (∃ a ∈ spec.actions, a.StepSem spec.numVars s0 s1) ∧
  evalBExpr s1 s1 spec.forbid = true

/-! ## 3. Path A Lowering (`makeUnchanged` + `toNNF`) & Path B Equivalence -/

/-- Exact mirror of `xry_parser.rs::make_unchanged_bool_ast` for Bool variables. -/
def frameVars (numVars : Nat) (modified : List Nat) : List Nat :=
  (List.range numVars).filter (fun i => !modified.contains i)

def unchangedParts (vars : List Nat) : List BExpr :=
  vars.flatMap fun i =>
    [ BExpr.imp (.lit true false i) (.lit true true i),
      BExpr.imp (.lit false false i) (.lit false true i) ]

def makeUnchanged (vars : List Nat) : BExpr :=
  BExpr.and (unchangedParts vars)

def actionEffectWithFrame (numVars : Nat) (a : Action) : BExpr :=
  let fv := frameVars numVars a.modified
  if fv.isEmpty then a.effect
  else BExpr.and [a.effect, makeUnchanged fv]

theorem evalBExpr_makeUnchanged (vars : List Nat) (s0 s1 : State) :
    evalBExpr s0 s1 (makeUnchanged vars) = true ↔ ∀ i ∈ vars, s1 i = s0 i := by
  induction vars with
  | nil =>
    simp [makeUnchanged, unchangedParts, evalBExpr]
  | cons i rest ih =>
    simp only [makeUnchanged, unchangedParts, List.flatMap_cons, List.cons_append,
      List.nil_append, evalBExpr, List.all_cons, Bool.and_eq_true] at ih ⊢
    constructor
    · intro ⟨h1, h2, hrest⟩ j hj
      cases hj with
      | head =>
        cases hs0 : s0 i <;> cases hs1 : s1 i <;> simp_all
      | tail _ hmem =>
        exact ih.mp hrest j hmem
    · intro hall
      refine ⟨?_, ?_, ih.mpr (fun j hj => hall j (List.mem_cons_of_mem i hj))⟩
      · have hi := hall i List.mem_cons_self
        cases hs0 : s0 i <;> simp [hi, hs0]
      · have hi := hall i List.mem_cons_self
        cases hs0 : s0 i <;> simp [hi, hs0]

theorem mem_frameVars_iff (numVars : Nat) (modified : List Nat) (i : Nat) :
    i ∈ frameVars numVars modified ↔ i < numVars ∧ i ∉ modified := by
  simp [frameVars]

theorem evalBExpr_actionEffectWithFrame (numVars : Nat) (a : Action) (s0 s1 : State) :
    evalBExpr s0 s1 (actionEffectWithFrame numVars a) = true ↔
      evalBExpr s0 s1 a.effect = true ∧ FrameHolds numVars a.modified s0 s1 := by
  unfold actionEffectWithFrame FrameHolds
  dsimp only
  cases hemp : (frameVars numVars a.modified).isEmpty with
  | true =>
    simp only [↓reduceIte]
    have hnil : frameVars numVars a.modified = [] := List.isEmpty_iff.mp hemp
    constructor
    · intro heff
      refine ⟨heff, fun i hi hnm => ?_⟩
      have hmem : i ∈ frameVars numVars a.modified :=
        (mem_frameVars_iff numVars a.modified i).mpr ⟨hi, hnm⟩
      rw [hnil] at hmem
      cases hmem
    · exact fun h => h.1
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte, evalBExpr, List.all_cons, List.all_nil,
      Bool.and_true, Bool.and_eq_true, evalBExpr_makeUnchanged]
    constructor
    · intro ⟨heff, hfr⟩
      exact ⟨heff, fun i hi hnm => hfr i ((mem_frameVars_iff numVars a.modified i).mpr ⟨hi, hnm⟩)⟩
    · intro ⟨heff, hfr⟩
      exact ⟨heff, fun i hi =>
        let ⟨hlt, hnm⟩ := (mem_frameVars_iff numVars a.modified i).mp hi
        hfr i hlt hnm⟩

theorem makeUnchanged_inBounds {n : Nat} {vars : List Nat} (h : ∀ i ∈ vars, i < n) :
    (makeUnchanged vars).InBounds n := by
  simp only [makeUnchanged, unchangedParts, BExpr.InBounds]
  intro e he
  obtain ⟨i, hi, hmem⟩ := List.mem_flatMap.mp he
  have hlt := h i hi
  simp only [List.mem_cons, List.not_mem_nil, or_false] at hmem
  rcases hmem with rfl | rfl <;> simp [hlt]

theorem actionEffectWithFrame_inBounds {n : Nat} {a : Action} (h : a.effect.InBounds n) :
    (actionEffectWithFrame n a).InBounds n := by
  unfold actionEffectWithFrame
  dsimp only
  split
  · exact h
  · simp only [BExpr.InBounds]
    intro e he
    simp only [List.mem_cons, List.not_mem_nil, or_false] at he
    rcases he with rfl | rfl
    · exact h
    · exact makeUnchanged_inBounds fun i hi => ((mem_frameVars_iff n a.modified i).mp hi).1

/-- Path B explicit frame encoding (`xiryu-decl-semantics/src/lib.rs::unchanged_var_b`):
    `(cur_i ∧ next_i) ∨ (¬cur_i ∧ ¬next_i)`. -/
def pathBUnchangedVar (i : Nat) : BExpr :=
  BExpr.or [
    BExpr.and [.lit true false i, .lit true true i],
    BExpr.and [.lit false false i, .lit false true i]
  ]

def pathBActionRel (numVars : Nat) (a : Action) : BExpr :=
  BExpr.and ([a.guard, a.effect] ++ (frameVars numVars a.modified).map pathBUnchangedVar)

/-- Path B's lowered transition relation matches both direct fragment semantics
    and Path A's `guard ∧ actionEffectWithFrame`. -/
theorem pathB_actionRel_iff (numVars : Nat) (a : Action) (s0 s1 : State) :
    evalBExpr s0 s1 (pathBActionRel numVars a) = true ↔ a.StepSem numVars s0 s1 := by
  unfold pathBActionRel Action.StepSem FrameHolds
  simp only [evalBExpr, List.cons_append, List.nil_append, List.all_cons, List.all_map,
    Bool.and_eq_true, List.all_eq_true, Function.comp_apply]
  have hvar : ∀ i, evalBExpr s0 s1 (pathBUnchangedVar i) = true ↔ s1 i = s0 i := by
    intro i
    simp only [pathBUnchangedVar, evalBExpr, List.any_cons, List.any_nil, List.all_cons,
      List.all_nil, Bool.and_true, Bool.or_false]
    cases hs0 : s0 i <;> cases hs1 : s1 i <;> decide
  constructor
  · intro ⟨hg, heff, hfr⟩
    refine ⟨hg, heff, fun i hi hnm => ?_⟩
    exact (hvar i).mp (hfr i ((mem_frameVars_iff numVars a.modified i).mpr ⟨hi, hnm⟩))
  · intro ⟨hg, heff, hfr⟩
    refine ⟨hg, heff, fun i hi => ?_⟩
    have ⟨hlt, hnm⟩ := (mem_frameVars_iff numVars a.modified i).mp hi
    exact (hvar i).mpr (hfr i hlt hnm)

/-! ## 4. Exact `make_and` / `make_or` / `to_nnf` (`xiryu-forge-rs/src/cnf.rs`) -/

def flattenAnd : List NnfExpr → Option (List NnfExpr)
  | [] => some []
  | .const false :: _ => none
  | .const true :: rest => flattenAnd rest
  | .and sub :: rest =>
    match flattenAnd rest with
    | none => none
    | some tail => some (sub ++ tail)
  | x :: rest =>
    match flattenAnd rest with
    | none => none
    | some tail => some (x :: tail)

def makeAnd (items : List NnfExpr) : NnfExpr :=
  match flattenAnd items with
  | none => .const false
  | some [] => .const true
  | some [x] => x
  | some flat => .and flat

def flattenOr : List NnfExpr → Option (List NnfExpr)
  | [] => some []
  | .const true :: _ => none
  | .const false :: rest => flattenOr rest
  | .or sub :: rest =>
    match flattenOr rest with
    | none => none
    | some tail => some (sub ++ tail)
  | x :: rest =>
    match flattenOr rest with
    | none => none
    | some tail => some (x :: tail)

def makeOr (items : List NnfExpr) : NnfExpr :=
  match flattenOr items with
  | none => .const true
  | some [] => .const false
  | some [x] => x
  | some flat => .or flat

def isSimpleBExpr : BExpr → Bool
  | .lit _ _ _ => true
  | _ => false

def isSimpleNnf : NnfExpr → Bool
  | .lit _ _ _ => true
  | _ => false

def toNNF : BExpr → Bool → NnfExpr
  | .const v, neg => .const (if neg then !v else v)
  | .lit pos isNext idx, neg => .lit (if neg then !pos else pos) isNext idx
  | .not sub, neg => toNNF sub (!neg)
  | .imp lhs rhs, neg =>
    if !neg then makeOr [toNNF lhs true, toNNF rhs false]
    else makeAnd [toNNF lhs false, toNNF rhs true]
  | .and items, neg =>
    let conv := items.map (fun x => toNNF x neg)
    if neg then makeOr conv else makeAnd conv
  | .or items, neg =>
    let conv := items.map (fun x => toNNF x neg)
    if neg then makeAnd conv else makeOr conv
  | .iff lhs rhs, neg =>
    if isSimpleBExpr lhs && isSimpleBExpr rhs then
      let aPos := toNNF lhs false
      let aNeg := toNNF lhs true
      let bPos := toNNF rhs false
      let bNeg := toNNF rhs true
      if !neg then
        makeAnd [makeOr [aNeg, bPos], makeOr [aPos, bNeg]]
      else
        makeAnd [makeOr [aPos, bPos], makeOr [aNeg, bNeg]]
    else
      .iff lhs rhs neg

/-! ### Semantic preservation, bounds preservation, and weights for `toNNF` -/

theorem flattenAnd_eval (s0 s1 : State) (items : List NnfExpr) :
    match flattenAnd items with
    | none => items.all (evalNnf s0 s1) = false
    | some flat => flat.all (evalNnf s0 s1) = items.all (evalNnf s0 s1) := by
  induction items with
  | nil => simp [flattenAnd]
  | cons x xs ih =>
    cases x with
    | const b =>
      cases b
      · simp [flattenAnd, evalNnf]
      · simpa [flattenAnd, evalNnf] using ih
    | and sub =>
      simp only [flattenAnd]
      cases hf : flattenAnd xs with
      | none =>
        rw [hf] at ih
        simp [evalNnf, ih]
      | some tail =>
        rw [hf] at ih
        simp [evalNnf, List.all_append, ih]
    | lit pos isNext idx =>
      simp only [flattenAnd]
      cases hf : flattenAnd xs with
      | none =>
        rw [hf] at ih
        simp [ih]
      | some tail =>
        rw [hf] at ih
        simp [ih]
    | or es =>
      simp only [flattenAnd]
      cases hf : flattenAnd xs with
      | none =>
        rw [hf] at ih
        simp [ih]
      | some tail =>
        rw [hf] at ih
        simp [ih]
    | iff l r neg =>
      simp only [flattenAnd]
      cases hf : flattenAnd xs with
      | none =>
        rw [hf] at ih
        simp [ih]
      | some tail =>
        rw [hf] at ih
        simp [ih]

theorem evalNnf_makeAnd (s0 s1 : State) (items : List NnfExpr) :
    evalNnf s0 s1 (makeAnd items) = items.all (evalNnf s0 s1) := by
  have h := flattenAnd_eval s0 s1 items
  unfold makeAnd
  cases hf : flattenAnd items with
  | none =>
    rw [hf] at h
    simpa [evalNnf] using h.symm
  | some flat =>
    rw [hf] at h
    cases flat with
    | nil => simpa [evalNnf] using h
    | cons x xs =>
      cases xs with
      | nil => simpa [evalNnf] using h
      | cons y ys => simpa [evalNnf] using h

theorem flattenOr_eval (s0 s1 : State) (items : List NnfExpr) :
    match flattenOr items with
    | none => items.any (evalNnf s0 s1) = true
    | some flat => flat.any (evalNnf s0 s1) = items.any (evalNnf s0 s1) := by
  induction items with
  | nil => simp [flattenOr]
  | cons x xs ih =>
    cases x with
    | const b =>
      cases b
      · simpa [flattenOr, evalNnf] using ih
      · simp [flattenOr, evalNnf]
    | or sub =>
      simp only [flattenOr]
      cases hf : flattenOr xs with
      | none =>
        rw [hf] at ih
        simp [evalNnf, ih]
      | some tail =>
        rw [hf] at ih
        simp [evalNnf, List.any_append, ih]
    | lit pos isNext idx =>
      simp only [flattenOr]
      cases hf : flattenOr xs with
      | none =>
        rw [hf] at ih
        simp [ih]
      | some tail =>
        rw [hf] at ih
        simp [ih]
    | and es =>
      simp only [flattenOr]
      cases hf : flattenOr xs with
      | none =>
        rw [hf] at ih
        simp [ih]
      | some tail =>
        rw [hf] at ih
        simp [ih]
    | iff l r neg =>
      simp only [flattenOr]
      cases hf : flattenOr xs with
      | none =>
        rw [hf] at ih
        simp [ih]
      | some tail =>
        rw [hf] at ih
        simp [ih]

theorem evalNnf_makeOr (s0 s1 : State) (items : List NnfExpr) :
    evalNnf s0 s1 (makeOr items) = items.any (evalNnf s0 s1) := by
  have h := flattenOr_eval s0 s1 items
  unfold makeOr
  cases hf : flattenOr items with
  | none =>
    rw [hf] at h
    simpa [evalNnf] using h.symm
  | some flat =>
    rw [hf] at h
    cases flat with
    | nil => simpa [evalNnf] using h
    | cons x xs =>
      cases xs with
      | nil => simpa [evalNnf] using h
      | cons y ys => simpa [evalNnf] using h

theorem evalNnf_toNNF (s0 s1 : State) : ∀ (e : BExpr) (neg : Bool),
    evalNnf s0 s1 (toNNF e neg) = (if neg then !evalBExpr s0 s1 e else evalBExpr s0 s1 e)
  | .const v, neg => by
    cases neg <;> cases v <;> simp [toNNF, evalNnf, evalBExpr]
  | .lit pos isNext idx, neg => by
    simp only [toNNF, evalNnf, evalBExpr]
    cases neg <;> cases (if isNext then s1 idx else s0 idx) <;> cases pos <;> rfl
  | .not sub, neg => by
    simp only [toNNF, evalBExpr]
    rw [evalNnf_toNNF s0 s1 sub (!neg)]
    cases neg <;> cases evalBExpr s0 s1 sub <;> rfl
  | .imp lhs rhs, neg => by
    have hl0 := evalNnf_toNNF s0 s1 lhs false
    have hl1 := evalNnf_toNNF s0 s1 lhs true
    have hr0 := evalNnf_toNNF s0 s1 rhs false
    have hr1 := evalNnf_toNNF s0 s1 rhs true
    simp only [toNNF, evalBExpr]
    cases neg with
    | false =>
      simp only [Bool.not_false, ite_true, Bool.false_eq_true, ite_false, evalNnf_makeOr,
        List.any_cons, List.any_nil, Bool.or_false]
      rw [hl1, hr0]
      simp
    | true =>
      simp only [Bool.not_true, Bool.false_eq_true, ite_false, ite_true, evalNnf_makeAnd,
        List.all_cons, List.all_nil, Bool.and_true]
      rw [hl0, hr1]
      cases evalBExpr s0 s1 lhs <;> cases evalBExpr s0 s1 rhs <;> rfl
  | .and items, neg => by
    have hmap : ∀ (xs : List BExpr), (∀ x ∈ xs, evalNnf s0 s1 (toNNF x neg) =
        (if neg then !evalBExpr s0 s1 x else evalBExpr s0 s1 x)) →
        (if neg then (xs.map (fun x => toNNF x neg)).any (evalNnf s0 s1)
         else (xs.map (fun x => toNNF x neg)).all (evalNnf s0 s1)) =
        (if neg then !xs.all (evalBExpr s0 s1) else xs.all (evalBExpr s0 s1)) := by
      intro xs ih
      induction xs with
      | nil => cases neg <;> rfl
      | cons x xs' ihxs =>
        have hx := ih x List.mem_cons_self
        have hxs := ihxs (fun y hy => ih y (List.mem_cons_of_mem x hy))
        cases neg with
        | false =>
          simp only [List.map_cons, List.all_cons, Bool.false_eq_true, ite_false] at hx hxs ⊢
          rw [hx, hxs]
        | true =>
          simp only [List.map_cons, List.any_cons, List.all_cons, ite_true] at hx hxs ⊢
          rw [hx, hxs]
          cases evalBExpr s0 s1 x <;> cases xs'.all (evalBExpr s0 s1) <;> rfl
    simp only [toNNF, evalBExpr]
    cases neg with
    | false =>
      simp only [Bool.false_eq_true, ite_false, evalNnf_makeAnd]
      have := hmap items (fun x hx => evalNnf_toNNF s0 s1 x false)
      simpa using this
    | true =>
      simp only [ite_true, evalNnf_makeOr]
      have := hmap items (fun x hx => evalNnf_toNNF s0 s1 x true)
      simpa using this
  | .or items, neg => by
    have hmap : ∀ (xs : List BExpr), (∀ x ∈ xs, evalNnf s0 s1 (toNNF x neg) =
        (if neg then !evalBExpr s0 s1 x else evalBExpr s0 s1 x)) →
        (if neg then (xs.map (fun x => toNNF x neg)).all (evalNnf s0 s1)
         else (xs.map (fun x => toNNF x neg)).any (evalNnf s0 s1)) =
        (if neg then !xs.any (evalBExpr s0 s1) else xs.any (evalBExpr s0 s1)) := by
      intro xs ih
      induction xs with
      | nil => cases neg <;> rfl
      | cons x xs' ihxs =>
        have hx := ih x List.mem_cons_self
        have hxs := ihxs (fun y hy => ih y (List.mem_cons_of_mem x hy))
        cases neg with
        | false =>
          simp only [List.map_cons, List.any_cons, Bool.false_eq_true, ite_false] at hx hxs ⊢
          rw [hx, hxs]
        | true =>
          simp only [List.map_cons, List.any_cons, List.all_cons, ite_true] at hx hxs ⊢
          rw [hx, hxs]
          cases evalBExpr s0 s1 x <;> cases xs'.any (evalBExpr s0 s1) <;> rfl
    simp only [toNNF, evalBExpr]
    cases neg with
    | false =>
      simp only [Bool.false_eq_true, ite_false, evalNnf_makeOr]
      have := hmap items (fun x hx => evalNnf_toNNF s0 s1 x false)
      simpa using this
    | true =>
      simp only [ite_true, evalNnf_makeAnd]
      have := hmap items (fun x hx => evalNnf_toNNF s0 s1 x true)
      simpa using this
  | .iff lhs rhs, neg => by
    have hl0 := evalNnf_toNNF s0 s1 lhs false
    have hl1 := evalNnf_toNNF s0 s1 lhs true
    have hr0 := evalNnf_toNNF s0 s1 rhs false
    have hr1 := evalNnf_toNNF s0 s1 rhs true
    simp only [toNNF, evalBExpr]
    split
    · cases neg with
      | false =>
        simp only [Bool.not_false, ite_true, Bool.false_eq_true, ite_false, evalNnf_makeAnd,
          evalNnf_makeOr, List.all_cons, List.all_nil, List.any_cons, List.any_nil,
          Bool.and_true, Bool.or_false]
        rw [hl0, hl1, hr0, hr1]
        cases evalBExpr s0 s1 lhs <;> cases evalBExpr s0 s1 rhs <;> rfl
      | true =>
        simp only [Bool.not_true, Bool.false_eq_true, ite_false, ite_true, evalNnf_makeAnd,
          evalNnf_makeOr, List.all_cons, List.all_nil, List.any_cons, List.any_nil,
          Bool.and_true, Bool.or_false]
        rw [hl0, hl1, hr0, hr1]
        cases evalBExpr s0 s1 lhs <;> cases evalBExpr s0 s1 rhs <;> rfl
    · simp only [evalNnf]

theorem evalNnfAt_toNNF (s0 s1 : State) (t : Nat) (e : BExpr) (neg : Bool) :
    evalNnfAt s0 s1 t (toNNF e neg) = (if neg then !evalBExprAt s0 s1 t e else evalBExprAt s0 s1 t e) := by
  unfold evalNnfAt evalBExprAt
  split <;> exact evalNnf_toNNF _ _ e neg

/-! ### Bounds and `NoNext` preservation for `makeAnd`, `makeOr`, `toNNF` -/

theorem flattenAnd_inBounds {n : Nat} {items flat : List NnfExpr}
    (hb : ∀ e ∈ items, e.InBounds n) (hf : flattenAnd items = some flat) :
    ∀ e ∈ flat, e.InBounds n := by
  induction items generalizing flat with
  | nil =>
    simp only [flattenAnd, Option.some.injEq] at hf
    subst hf; intro _ h; cases h
  | cons x xs ih =>
    have hx : x.InBounds n := hb x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.InBounds n := fun e he => hb e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · simp [flattenAnd] at hf
      · exact ih hxs hf
    | and sub =>
      simp only [NnfExpr.InBounds] at hx
      simp only [flattenAnd] at hf
      cases hfs : flattenAnd xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases List.mem_append.mp he with
        | inl h => exact hx e h
        | inr h => exact ih hxs hfs e h
    | lit _ _ _ | or _ | iff _ _ _ =>
      simp only [flattenAnd] at hf
      cases hfs : flattenAnd xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases he with
        | head => exact hx
        | tail _ h => exact ih hxs hfs e h

theorem makeAnd_inBounds {n : Nat} {items : List NnfExpr} (hb : ∀ e ∈ items, e.InBounds n) :
    (makeAnd items).InBounds n := by
  unfold makeAnd
  cases hf : flattenAnd items with
  | none => simp
  | some flat =>
    have hfl := flattenAnd_inBounds hb hf
    cases flat with
    | nil => simp
    | cons x xs =>
      cases xs with
      | nil => exact hfl x List.mem_cons_self
      | cons y ys => simpa [NnfExpr.InBounds] using hfl

theorem flattenOr_inBounds {n : Nat} {items flat : List NnfExpr}
    (hb : ∀ e ∈ items, e.InBounds n) (hf : flattenOr items = some flat) :
    ∀ e ∈ flat, e.InBounds n := by
  induction items generalizing flat with
  | nil =>
    simp only [flattenOr, Option.some.injEq] at hf
    subst hf; intro _ h; cases h
  | cons x xs ih =>
    have hx : x.InBounds n := hb x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.InBounds n := fun e he => hb e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · exact ih hxs hf
      · simp [flattenOr] at hf
    | or sub =>
      simp only [NnfExpr.InBounds] at hx
      simp only [flattenOr] at hf
      cases hfs : flattenOr xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases List.mem_append.mp he with
        | inl h => exact hx e h
        | inr h => exact ih hxs hfs e h
    | lit _ _ _ | and _ | iff _ _ _ =>
      simp only [flattenOr] at hf
      cases hfs : flattenOr xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases he with
        | head => exact hx
        | tail _ h => exact ih hxs hfs e h

theorem makeOr_inBounds {n : Nat} {items : List NnfExpr} (hb : ∀ e ∈ items, e.InBounds n) :
    (makeOr items).InBounds n := by
  unfold makeOr
  cases hf : flattenOr items with
  | none => simp
  | some flat =>
    have hfl := flattenOr_inBounds hb hf
    cases flat with
    | nil => simp
    | cons x xs =>
      cases xs with
      | nil => exact hfl x List.mem_cons_self
      | cons y ys => simpa [NnfExpr.InBounds] using hfl

theorem toNNF_inBounds {n : Nat} : ∀ {e : BExpr}, e.InBounds n → ∀ (neg : Bool),
    (toNNF e neg).InBounds n
  | .const _, _, _ => by simp [toNNF]
  | .lit _ _ _, hb, _ => by simpa [toNNF] using hb
  | .not sub, hb, neg => by
    simp only [BExpr.InBounds] at hb
    simp only [toNNF]
    exact toNNF_inBounds hb (!neg)
  | .imp lhs rhs, hb, neg => by
    simp only [BExpr.InBounds] at hb
    simp only [toNNF]
    cases neg
    · simp only [Bool.not_false, ite_true]
      apply makeOr_inBounds
      intro x hx
      simp only [List.mem_cons, List.not_mem_nil, or_false] at hx
      rcases hx with rfl | rfl
      · exact toNNF_inBounds hb.1 true
      · exact toNNF_inBounds hb.2 false
    · simp only [Bool.not_true, Bool.false_eq_true, ite_false]
      apply makeAnd_inBounds
      intro x hx
      simp only [List.mem_cons, List.not_mem_nil, or_false] at hx
      rcases hx with rfl | rfl
      · exact toNNF_inBounds hb.1 false
      · exact toNNF_inBounds hb.2 true
  | .and items, hb, neg => by
    simp only [BExpr.InBounds] at hb
    have hall : ∀ x ∈ items.map (fun y => toNNF y neg), x.InBounds n := by
      intro x hx
      obtain ⟨y, hy, rfl⟩ := List.mem_map.mp hx
      exact toNNF_inBounds (hb y hy) neg
    simp only [toNNF]
    cases neg
    · simp only [Bool.false_eq_true, ite_false]; exact makeAnd_inBounds hall
    · simp only [ite_true]; exact makeOr_inBounds hall
  | .or items, hb, neg => by
    simp only [BExpr.InBounds] at hb
    have hall : ∀ x ∈ items.map (fun y => toNNF y neg), x.InBounds n := by
      intro x hx
      obtain ⟨y, hy, rfl⟩ := List.mem_map.mp hx
      exact toNNF_inBounds (hb y hy) neg
    simp only [toNNF]
    cases neg
    · simp only [Bool.false_eq_true, ite_false]; exact makeOr_inBounds hall
    · simp only [ite_true]; exact makeAnd_inBounds hall
  | .iff lhs rhs, hb, neg => by
    simp only [BExpr.InBounds] at hb
    simp only [toNNF]
    split
    · have hl0 := toNNF_inBounds hb.1 false
      have hl1 := toNNF_inBounds hb.1 true
      have hr0 := toNNF_inBounds hb.2 false
      have hr1 := toNNF_inBounds hb.2 true
      cases neg <;> simp only [Bool.not_false, Bool.not_true, ite_true, Bool.false_eq_true, ite_false] <;>
        apply makeAnd_inBounds <;> intro x hx <;>
        simp only [List.mem_cons, List.not_mem_nil, or_false] at hx <;>
        (rcases hx with rfl | rfl <;> apply makeOr_inBounds <;> intro y hy <;>
          simp only [List.mem_cons, List.not_mem_nil, or_false] at hy <;>
          rcases hy with rfl | rfl <;> assumption)
    · simpa [NnfExpr.InBounds] using hb

theorem flattenAnd_noNext {items flat : List NnfExpr}
    (hb : ∀ e ∈ items, e.NoNext) (hf : flattenAnd items = some flat) :
    ∀ e ∈ flat, e.NoNext := by
  induction items generalizing flat with
  | nil =>
    simp only [flattenAnd, Option.some.injEq] at hf
    subst hf; intro _ h; cases h
  | cons x xs ih =>
    have hx : x.NoNext := hb x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.NoNext := fun e he => hb e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · simp [flattenAnd] at hf
      · exact ih hxs hf
    | and sub =>
      simp only [NnfExpr.NoNext] at hx
      simp only [flattenAnd] at hf
      cases hfs : flattenAnd xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases List.mem_append.mp he with
        | inl h => exact hx e h
        | inr h => exact ih hxs hfs e h
    | lit _ _ _ | or _ | iff _ _ _ =>
      simp only [flattenAnd] at hf
      cases hfs : flattenAnd xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases he with
        | head => exact hx
        | tail _ h => exact ih hxs hfs e h

theorem makeAnd_noNext {items : List NnfExpr} (hb : ∀ e ∈ items, e.NoNext) :
    (makeAnd items).NoNext := by
  unfold makeAnd
  cases hf : flattenAnd items with
  | none => simp
  | some flat =>
    have hfl := flattenAnd_noNext hb hf
    cases flat with
    | nil => simp
    | cons x xs =>
      cases xs with
      | nil => exact hfl x List.mem_cons_self
      | cons y ys => simpa [NnfExpr.NoNext] using hfl

theorem flattenOr_noNext {items flat : List NnfExpr}
    (hb : ∀ e ∈ items, e.NoNext) (hf : flattenOr items = some flat) :
    ∀ e ∈ flat, e.NoNext := by
  induction items generalizing flat with
  | nil =>
    simp only [flattenOr, Option.some.injEq] at hf
    subst hf; intro _ h; cases h
  | cons x xs ih =>
    have hx : x.NoNext := hb x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.NoNext := fun e he => hb e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · exact ih hxs hf
      · simp [flattenOr] at hf
    | or sub =>
      simp only [NnfExpr.NoNext] at hx
      simp only [flattenOr] at hf
      cases hfs : flattenOr xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases List.mem_append.mp he with
        | inl h => exact hx e h
        | inr h => exact ih hxs hfs e h
    | lit _ _ _ | and _ | iff _ _ _ =>
      simp only [flattenOr] at hf
      cases hfs : flattenOr xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        intro e he
        cases he with
        | head => exact hx
        | tail _ h => exact ih hxs hfs e h

theorem makeOr_noNext {items : List NnfExpr} (hb : ∀ e ∈ items, e.NoNext) :
    (makeOr items).NoNext := by
  unfold makeOr
  cases hf : flattenOr items with
  | none => simp
  | some flat =>
    have hfl := flattenOr_noNext hb hf
    cases flat with
    | nil => simp
    | cons x xs =>
      cases xs with
      | nil => exact hfl x List.mem_cons_self
      | cons y ys => simpa [NnfExpr.NoNext] using hfl

theorem toNNF_noNext : ∀ {e : BExpr}, e.NoNext → ∀ (neg : Bool),
    (toNNF e neg).NoNext
  | .const _, _, _ => by simp [toNNF]
  | .lit _ _ _, hb, _ => by simpa [toNNF] using hb
  | .not sub, hb, neg => by
    simp only [BExpr.NoNext] at hb
    simp only [toNNF]
    exact toNNF_noNext hb (!neg)
  | .imp lhs rhs, hb, neg => by
    simp only [BExpr.NoNext] at hb
    simp only [toNNF]
    cases neg
    · simp only [Bool.not_false, ite_true]
      apply makeOr_noNext
      intro x hx
      simp only [List.mem_cons, List.not_mem_nil, or_false] at hx
      rcases hx with rfl | rfl
      · exact toNNF_noNext hb.1 true
      · exact toNNF_noNext hb.2 false
    · simp only [Bool.not_true, Bool.false_eq_true, ite_false]
      apply makeAnd_noNext
      intro x hx
      simp only [List.mem_cons, List.not_mem_nil, or_false] at hx
      rcases hx with rfl | rfl
      · exact toNNF_noNext hb.1 false
      · exact toNNF_noNext hb.2 true
  | .and items, hb, neg => by
    simp only [BExpr.NoNext] at hb
    have hall : ∀ x ∈ items.map (fun y => toNNF y neg), x.NoNext := by
      intro x hx
      obtain ⟨y, hy, rfl⟩ := List.mem_map.mp hx
      exact toNNF_noNext (hb y hy) neg
    simp only [toNNF]
    cases neg
    · simp only [Bool.false_eq_true, ite_false]; exact makeAnd_noNext hall
    · simp only [ite_true]; exact makeOr_noNext hall
  | .or items, hb, neg => by
    simp only [BExpr.NoNext] at hb
    have hall : ∀ x ∈ items.map (fun y => toNNF y neg), x.NoNext := by
      intro x hx
      obtain ⟨y, hy, rfl⟩ := List.mem_map.mp hx
      exact toNNF_noNext (hb y hy) neg
    simp only [toNNF]
    cases neg
    · simp only [Bool.false_eq_true, ite_false]; exact makeOr_noNext hall
    · simp only [ite_true]; exact makeAnd_noNext hall
  | .iff lhs rhs, hb, neg => by
    simp only [BExpr.NoNext] at hb
    simp only [toNNF]
    split
    · have hl0 := toNNF_noNext hb.1 false
      have hl1 := toNNF_noNext hb.1 true
      have hr0 := toNNF_noNext hb.2 false
      have hr1 := toNNF_noNext hb.2 true
      cases neg <;> simp only [Bool.not_false, Bool.not_true, ite_true, Bool.false_eq_true, ite_false] <;>
        apply makeAnd_noNext <;> intro x hx <;>
        simp only [List.mem_cons, List.not_mem_nil, or_false] at hx <;>
        (rcases hx with rfl | rfl <;> apply makeOr_noNext <;> intro y hy <;>
          simp only [List.mem_cons, List.not_mem_nil, or_false] at hy <;>
          rcases hy with rfl | rfl <;> assumption)
    · simpa [NnfExpr.NoNext] using hb

theorem toNNF_validAt {n t : Nat} {e : BExpr} (h : e.ValidAt n t) (neg : Bool) :
    (toNNF e neg).ValidAt n t := by
  refine ⟨toNNF_inBounds h.1 neg, ?_⟩
  rcases h.2 with rfl | ⟨rfl, hnn⟩
  · exact Or.inl rfl
  · exact Or.inr ⟨rfl, toNNF_noNext hnn neg⟩

/-! ### Termination weights for total `emitImplies` / `tseitinBool` -/

mutual
def BExpr.weight : BExpr → Nat
  | .const _ => 1
  | .lit _ _ _ => 1
  | .not e => e.weight + 1
  | .and es => 1 + bexprListWeight es
  | .or es => 1 + bexprListWeight es
  | .imp a b => a.weight + b.weight + 4
  | .iff a b => 2 * (a.weight + b.weight) + 12

def bexprListWeight : List BExpr → Nat
  | [] => 0
  | x :: xs => x.weight + 1 + bexprListWeight xs
end

mutual
def NnfExpr.weight : NnfExpr → Nat
  | .const _ => 1
  | .lit _ _ _ => 1
  | .and es => 1 + nnfListWeight es
  | .or es => 1 + nnfListWeight es
  | .iff a b _ => 2 * (a.weight + b.weight) + 10

def nnfListWeight : List NnfExpr → Nat
  | [] => 0
  | x :: xs => x.weight + 1 + nnfListWeight xs
end

theorem nnfListWeight_append (a b : List NnfExpr) :
    nnfListWeight (a ++ b) = nnfListWeight a + nnfListWeight b := by
  induction a with
  | nil => simp [nnfListWeight]
  | cons x xs ih =>
    simp only [List.cons_append, nnfListWeight, ih]
    omega

theorem flattenAnd_weight {items flat : List NnfExpr} (hf : flattenAnd items = some flat) :
    nnfListWeight flat ≤ nnfListWeight items := by
  induction items generalizing flat with
  | nil =>
    simp only [flattenAnd, Option.some.injEq] at hf
    subst hf; exact Nat.le_refl _
  | cons x xs ih =>
    cases x with
    | const b =>
      cases b
      · simp [flattenAnd] at hf
      · have h := ih hf
        simp only [nnfListWeight, NnfExpr.weight]
        omega
    | and sub =>
      simp only [flattenAnd] at hf
      cases hfs : flattenAnd xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        have h := ih hfs
        simp only [nnfListWeight_append, nnfListWeight, NnfExpr.weight]
        omega
    | lit _ _ _ | or _ | iff _ _ _ =>
      simp only [flattenAnd] at hf
      cases hfs : flattenAnd xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        have h := ih hfs
        simp only [nnfListWeight]
        omega

theorem makeAnd_weight (items : List NnfExpr) :
    (makeAnd items).weight ≤ 1 + nnfListWeight items := by
  unfold makeAnd
  cases hf : flattenAnd items with
  | none => simp [NnfExpr.weight]
  | some flat =>
    have hfl := flattenAnd_weight hf
    cases flat with
    | nil => simp [NnfExpr.weight]
    | cons x xs =>
      cases xs with
      | nil =>
        simp only [nnfListWeight] at hfl
        dsimp only
        omega
      | cons y ys =>
        dsimp only
        simp only [NnfExpr.weight]
        omega

theorem flattenOr_weight {items flat : List NnfExpr} (hf : flattenOr items = some flat) :
    nnfListWeight flat ≤ nnfListWeight items := by
  induction items generalizing flat with
  | nil =>
    simp only [flattenOr, Option.some.injEq] at hf
    subst hf; exact Nat.le_refl _
  | cons x xs ih =>
    cases x with
    | const b =>
      cases b
      · have h := ih hf
        simp only [nnfListWeight, NnfExpr.weight]
        omega
      · simp [flattenOr] at hf
    | or sub =>
      simp only [flattenOr] at hf
      cases hfs : flattenOr xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        have h := ih hfs
        simp only [nnfListWeight_append, nnfListWeight, NnfExpr.weight]
        omega
    | lit _ _ _ | and _ | iff _ _ _ =>
      simp only [flattenOr] at hf
      cases hfs : flattenOr xs with
      | none => rw [hfs] at hf; cases hf
      | some tail =>
        rw [hfs] at hf; cases hf
        have h := ih hfs
        simp only [nnfListWeight]
        omega

theorem makeOr_weight (items : List NnfExpr) :
    (makeOr items).weight ≤ 1 + nnfListWeight items := by
  unfold makeOr
  cases hf : flattenOr items with
  | none => simp [NnfExpr.weight]
  | some flat =>
    have hfl := flattenOr_weight hf
    cases flat with
    | nil => simp [NnfExpr.weight]
    | cons x xs =>
      cases xs with
      | nil =>
        simp only [nnfListWeight] at hfl
        dsimp only
        omega
      | cons y ys =>
        dsimp only
        simp only [NnfExpr.weight]
        omega

theorem toNNF_weight_le : ∀ (e : BExpr) (neg : Bool),
    (toNNF e neg).weight ≤ e.weight
  | .const _, _ => by simp [toNNF, NnfExpr.weight, BExpr.weight]
  | .lit _ _ _, _ => by simp [toNNF, NnfExpr.weight, BExpr.weight]
  | .not sub, neg => by
    have h := toNNF_weight_le sub (!neg)
    simp only [toNNF, BExpr.weight]
    omega
  | .imp lhs rhs, neg => by
    have hl0 := toNNF_weight_le lhs false
    have hl1 := toNNF_weight_le lhs true
    have hr0 := toNNF_weight_le rhs false
    have hr1 := toNNF_weight_le rhs true
    simp only [toNNF, BExpr.weight]
    cases neg
    · simp only [Bool.not_false, ite_true]
      have hm := makeOr_weight [toNNF lhs true, toNNF rhs false]
      simp only [nnfListWeight] at hm
      omega
    · simp only [Bool.not_true, Bool.false_eq_true, ite_false]
      have hm := makeAnd_weight [toNNF lhs false, toNNF rhs true]
      simp only [nnfListWeight] at hm
      omega
  | .and items, neg => by
    have hlist : ∀ (xs : List BExpr),
        (∀ x ∈ xs, (toNNF x neg).weight ≤ x.weight) →
        nnfListWeight (xs.map (fun x => toNNF x neg)) ≤ bexprListWeight xs := by
      intro xs ih
      induction xs with
      | nil => simp [nnfListWeight, bexprListWeight]
      | cons x xs' ihxs =>
        have hx := ih x List.mem_cons_self
        have hxs := ihxs (fun y hy => ih y (List.mem_cons_of_mem x hy))
        simp only [List.map_cons, nnfListWeight, bexprListWeight]
        omega
    have hl := hlist items (fun x _ => toNNF_weight_le x neg)
    simp only [toNNF, BExpr.weight]
    cases neg
    · simp only [Bool.false_eq_true, ite_false]
      have hm := makeAnd_weight (items.map (fun x => toNNF x false))
      omega
    · simp only [ite_true]
      have hm := makeOr_weight (items.map (fun x => toNNF x true))
      omega
  | .or items, neg => by
    have hlist : ∀ (xs : List BExpr),
        (∀ x ∈ xs, (toNNF x neg).weight ≤ x.weight) →
        nnfListWeight (xs.map (fun x => toNNF x neg)) ≤ bexprListWeight xs := by
      intro xs ih
      induction xs with
      | nil => simp [nnfListWeight, bexprListWeight]
      | cons x xs' ihxs =>
        have hx := ih x List.mem_cons_self
        have hxs := ihxs (fun y hy => ih y (List.mem_cons_of_mem x hy))
        simp only [List.map_cons, nnfListWeight, bexprListWeight]
        omega
    have hl := hlist items (fun x _ => toNNF_weight_le x neg)
    simp only [toNNF, BExpr.weight]
    cases neg
    · simp only [Bool.false_eq_true, ite_false]
      have hm := makeOr_weight (items.map (fun x => toNNF x false))
      omega
    · simp only [ite_true]
      have hm := makeAnd_weight (items.map (fun x => toNNF x true))
      omega
  | .iff lhs rhs, neg => by
    simp only [toNNF, BExpr.weight]
    cases hs : isSimpleBExpr lhs && isSimpleBExpr rhs with
    | false =>
      simp only [Bool.false_eq_true, ite_false, NnfExpr.weight]
      omega
    | true =>
      simp only [ite_true]
      have ⟨hsl, hsr⟩ := Bool.and_eq_true_iff.mp hs
      have hlw : lhs.weight = 1 := by
        cases lhs <;> simp [isSimpleBExpr, BExpr.weight] at hsl ⊢
      have hrw : rhs.weight = 1 := by
        cases rhs <;> simp [isSimpleBExpr, BExpr.weight] at hsr ⊢
      have hl0 := toNNF_weight_le lhs false
      have hl1 := toNNF_weight_le lhs true
      have hr0 := toNNF_weight_le rhs false
      have hr1 := toNNF_weight_le rhs true
      cases neg with
      | false =>
        simp only [Bool.not_false, ite_true]
        have hm := makeAnd_weight [makeOr [toNNF lhs true, toNNF rhs false],
                                   makeOr [toNNF lhs false, toNNF rhs true]]
        have hm1 := makeOr_weight [toNNF lhs true, toNNF rhs false]
        have hm2 := makeOr_weight [toNNF lhs false, toNNF rhs true]
        simp only [nnfListWeight] at hm hm1 hm2
        omega
      | true =>
        simp only [Bool.not_true, Bool.false_eq_true, ite_false]
        have hm := makeAnd_weight [makeOr [toNNF lhs false, toNNF rhs false],
                                   makeOr [toNNF lhs true, toNNF rhs true]]
        have hm1 := makeOr_weight [toNNF lhs false, toNNF rhs false]
        have hm2 := makeOr_weight [toNNF lhs true, toNNF rhs true]
        simp only [nnfListWeight] at hm hm1 hm2
        omega

/-! ## 5. Exact `CnfEmitter` Model (`xiryu-forge-rs/src/cnf.rs`) -/

/-- State-variable DIMACS literal (`BaseEnv::lit_id` in `cnf.rs`):
    step `t` (or `t + 1` when `isNext`), variable `atomIdx` -> DIMACS var `step * width + atomIdx + 1`. -/
def stateLit (width t : Nat) (pos : Bool) (isNext : Bool) (idx : Nat) : Lit :=
  let step := if isNext then t + 1 else t
  ⟨step * width + idx + 1, pos⟩

structure EmitterState where
  nextId : Nat
  clauses : CNF
  deriving DecidableEq, Repr

/-- Partition `Or` children exactly like `cnf.rs::emit_implies` (`BoolAst::Or`). -/
inductive OrScan where
  | tautology
  | parts (simpleLits : List Lit) (compounds : List NnfExpr)

def scanOrItems (width t : Nat) : List NnfExpr → OrScan
  | [] => .parts [] []
  | .const true :: _ => .tautology
  | .const false :: rest => scanOrItems width t rest
  | .lit pos isNext idx :: rest =>
    match scanOrItems width t rest with
    | .tautology => .tautology
    | .parts sls comps => .parts (stateLit width t pos isNext idx :: sls) comps
  | other :: rest =>
    match scanOrItems width t rest with
    | .tautology => .tautology
    | .parts sls comps => .parts sls (other :: comps)

theorem scanOrItems_weight {width t : Nat} {items : List NnfExpr} {sls : List Lit}
    {comps : List NnfExpr} (h : scanOrItems width t items = .parts sls comps) :
    nnfListWeight comps ≤ nnfListWeight items := by
  induction items generalizing sls comps with
  | nil =>
    simp only [scanOrItems, OrScan.parts.injEq] at h
    rcases h with ⟨rfl, rfl⟩
    exact Nat.le_refl _
  | cons x xs ih =>
    cases x with
    | const b =>
      cases b
      · have h' := ih h
        simp only [nnfListWeight, NnfExpr.weight]; omega
      · simp [scanOrItems] at h
    | lit _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems width t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        have h' := ih hs
        simp only [nnfListWeight, NnfExpr.weight]; omega
    | and _ | or _ | iff _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems width t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        have h' := ih hs
        simp only [nnfListWeight]; omega

theorem scanOrItems_validAt {n width t : Nat} {items : List NnfExpr} {sls : List Lit}
    {comps : List NnfExpr} (hv : ∀ e ∈ items, e.ValidAt n t)
    (h : scanOrItems width t items = .parts sls comps) :
    ∀ e ∈ comps, e.ValidAt n t := by
  induction items generalizing sls comps with
  | nil =>
    simp only [scanOrItems, OrScan.parts.injEq] at h
    rcases h with ⟨rfl, rfl⟩; intro _ hm; cases hm
  | cons x xs ih =>
    have hx := hv x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · exact ih hxs h
      · simp [scanOrItems] at h
    | lit _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems width t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        exact ih hxs hs
    | and _ | or _ | iff _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems width t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        intro e he
        cases he with
        | head => exact hx
        | tail _ hm => exact ih hxs hs e hm

/-- Extract literals from a list of simple `NnfExpr.lit` nodes. -/
def simpleNnfLits (width t : Nat) : List NnfExpr → List Lit
  | [] => []
  | .lit pos isNext idx :: rest => stateLit width t pos isNext idx :: simpleNnfLits width t rest
  | _ :: rest => simpleNnfLits width t rest

mutual
def emitImplies (width t : Nat) (guards : Clause) (node : NnfExpr) (st : EmitterState) :
    EmitterState :=
  match node with
  | .const true => st
  | .const false => { st with clauses := st.clauses ++ [guards] }
  | .lit pos isNext idx =>
    { st with clauses := st.clauses ++ [guards ++ [stateLit width t pos isNext idx]] }
  | .and items =>
    if guards.length > 1 && items.length > 1 then
      let g := st.nextId
      let st1 : EmitterState :=
        { nextId := g + 1, clauses := st.clauses ++ [guards ++ [⟨g, true⟩]] }
      emitAndList width t [⟨g, false⟩] items st1
    else
      emitAndList width t guards items st
  | .or items =>
    match hscan : scanOrItems width t items with
    | .tautology => st
    | .parts simpleLits compounds =>
      match compounds with
      | [] =>
        { st with clauses := st.clauses ++ [guards ++ simpleLits] }
      | [.and children] =>
        if children.all isSimpleNnf && guards.length + simpleLits.length ≤ 4 then
          let base := guards ++ simpleLits
          let extra := (simpleNnfLits width t children).map (fun l => base ++ [l])
          { st with clauses := st.clauses ++ extra }
        else
          have _ := scanOrItems_weight hscan
          let (zVars, st1) := emitOrComps width t [.and children] st
          { st1 with clauses := st1.clauses ++ [guards ++ simpleLits ++ zVars] }
      | comps =>
        have _ := scanOrItems_weight hscan
        let (zVars, st1) := emitOrComps width t comps st
        { st1 with clauses := st1.clauses ++ [guards ++ simpleLits ++ zVars] }
  | .iff lhs rhs negated =>
    let (za, st1) := tseitinBool width t lhs st
    let (zb, st2) := tseitinBool width t rhs st1
    let (p1, p2) :=
      if !negated then
        ([⟨za, false⟩, ⟨zb, true⟩], [⟨za, true⟩, ⟨zb, false⟩])
      else
        ([⟨za, true⟩, ⟨zb, true⟩], [⟨za, false⟩, ⟨zb, false⟩])
    { st2 with clauses := st2.clauses ++ [guards ++ p1, guards ++ p2] }
termination_by 2 * node.weight
decreasing_by
  all_goals simp_wf
  all_goals simp only [NnfExpr.weight] at *
  all_goals omega

def emitAndList (width t : Nat) (guards : Clause) (items : List NnfExpr) (st : EmitterState) :
    EmitterState :=
  match items with
  | [] => st
  | x :: xs =>
    let st1 := emitImplies width t guards x st
    emitAndList width t guards xs st1
termination_by 2 * nnfListWeight items + 1
decreasing_by
  all_goals simp_wf
  all_goals simp only [nnfListWeight]
  all_goals omega

def emitOrComps (width t : Nat) (comps : List NnfExpr) (st : EmitterState) :
    List Lit × EmitterState :=
  match comps with
  | [] => ([], st)
  | comp :: rest =>
    let z := st.nextId
    let st1 : EmitterState := { st with nextId := z + 1 }
    let st2 := emitImplies width t [⟨z, false⟩] comp st1
    let (zRest, st3) := emitOrComps width t rest st2
    (⟨z, true⟩ :: zRest, st3)
termination_by 2 * nnfListWeight comps + 1
decreasing_by
  all_goals simp_wf
  all_goals simp only [nnfListWeight]
  all_goals omega

def tseitinBool (width t : Nat) (e : BExpr) (st : EmitterState) : Var × EmitterState :=
  let z := st.nextId
  let st1 : EmitterState := { st with nextId := z + 1 }
  let st2 := emitImplies width t [⟨z, false⟩] (toNNF e false) st1
  let st3 := emitImplies width t [⟨z, true⟩] (toNNF e true) st2
  (z, st3)
termination_by 2 * e.weight + 1
decreasing_by
  all_goals simp_wf
  · have := toNNF_weight_le e false; omega
  · have := toNNF_weight_le e true; omega
end

/-! ### Reduction lemmas for `emitImplies` on `.or` (isolates the dependent `hscan` match) -/

theorem emitImplies_or_taut (width t : Nat) (guards : Clause) (items : List NnfExpr)
    (st : EmitterState) (h : scanOrItems width t items = .tautology) :
    emitImplies width t guards (.or items) st = st := by
  rw [emitImplies]
  split <;> simp_all

theorem emitImplies_or_nil (width t : Nat) (guards : Clause) (items : List NnfExpr)
    (simpleLits : List Lit) (st : EmitterState)
    (h : scanOrItems width t items = .parts simpleLits []) :
    emitImplies width t guards (.or items) st =
      { st with clauses := st.clauses ++ [guards ++ simpleLits] } := by
  rw [emitImplies]
  split
  · simp_all
  · rename_i sls comps hsc
    rw [h] at hsc
    injection hsc with hsl hco
    subst hsl; subst hco
    rfl

theorem emitImplies_or_and (width t : Nat) (guards : Clause) (items children : List NnfExpr)
    (simpleLits : List Lit) (st : EmitterState)
    (h : scanOrItems width t items = .parts simpleLits [.and children]) :
    emitImplies width t guards (.or items) st =
      if children.all isSimpleNnf && guards.length + simpleLits.length ≤ 4 then
        let base := guards ++ simpleLits
        let extra := (simpleNnfLits width t children).map (fun l => base ++ [l])
        { st with clauses := st.clauses ++ extra }
      else
        let (zVars, st1) := emitOrComps width t [.and children] st
        { st1 with clauses := st1.clauses ++ [guards ++ simpleLits ++ zVars] } := by
  rw [emitImplies]
  split
  · simp_all
  · rename_i sls comps hsc
    rw [h] at hsc
    injection hsc with hsl hco
    subst hsl; subst hco
    rfl

theorem emitImplies_or_general (width t : Nat) (guards : Clause) (items comps : List NnfExpr)
    (simpleLits : List Lit) (st : EmitterState)
    (h : scanOrItems width t items = .parts simpleLits comps)
    (h1 : comps ≠ [])
    (h2 : ∀ children, comps ≠ [.and children]) :
    emitImplies width t guards (.or items) st =
      let (zVars, st1) := emitOrComps width t comps st
      { st1 with clauses := st1.clauses ++ [guards ++ simpleLits ++ zVars] } := by
  rw [emitImplies]
  split
  · simp_all
  · rename_i sls comps' hsc
    rw [h] at hsc
    injection hsc with hsl hco
    subst hsl; subst hco
    split
    · exact absurd rfl h1
    · exact absurd rfl (h2 _)
    · rfl

/-! ## 6. Semantics Preservation for `CnfEmitter` (Both Directions!) -/

/-- Agreement between a valuation `v` and concrete state pair `(s0, s1)` on variables `1 .. 2*n`. -/
def AgreesState (n : Nat) (s0 s1 : State) (v : Valuation) : Prop :=
  ∀ i < n, v (i + 1) = s0 i ∧ v (n + i + 1) = s1 i

/-- Agreement on step 0 only (`1 .. n`). -/
def AgreesState0 (n : Nat) (s0 : State) (v : Valuation) : Prop :=
  ∀ i < n, v (i + 1) = s0 i

theorem evalLit_stateLit {n t : Nat} {pos isNext : Bool} {idx : Nat}
    {s0 s1 : State} {v : Valuation}
    (hag : AgreesState n s0 s1 v)
    (hb : idx < n)
    (ht : t = 0 ∨ (t = 1 ∧ isNext = false)) :
    evalLit v (stateLit n t pos isNext idx) =
      evalNnfAt s0 s1 t (.lit pos isNext idx) := by
  unfold evalLit stateLit evalNnfAt evalNnf
  rcases ht with rfl | ⟨rfl, rfl⟩
  · cases isNext
    · simp only [Bool.false_eq_true, ite_false, Nat.zero_mul, Nat.zero_add, beq_self_eq_true,
        ite_true]
      rw [(hag idx hb).1]
    · simp only [ite_true, Nat.zero_add, Nat.one_mul, beq_self_eq_true]
      rw [(hag idx hb).2]
  · simp only [Bool.false_eq_true, ite_false, Nat.one_mul, beq_iff_eq, Nat.one_ne_zero]
    rw [(hag idx hb).2]

theorem stateLit_lt {n t : Nat} {pos isNext : Bool} {idx : Nat}
    (hb : idx < n) (ht : t = 0 ∨ (t = 1 ∧ isNext = false)) :
    (stateLit n t pos isNext idx).var < 2 * n + 1 := by
  unfold stateLit
  rcases ht with rfl | ⟨rfl, rfl⟩
  · cases isNext <;> simp <;> omega
  · simp; omega

theorem scanOrItems_tautology {n t : Nat} {items : List NnfExpr} (s0 s1 : State)
    (h : scanOrItems n t items = .tautology) :
    items.any (evalNnfAt s0 s1 t) = true := by
  induction items with
  | nil => simp [scanOrItems] at h
  | cons x xs ih =>
    cases x with
    | const b =>
      cases b
      · simp only [List.any_cons, Bool.or_eq_true]
        exact Or.inr (ih h)
      · simp [evalNnfAt, evalNnf]
    | lit _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems n t xs with
      | tautology =>
        simp only [List.any_cons, Bool.or_eq_true]
        exact Or.inr (ih hs)
      | parts _ _ => rw [hs] at h; cases h
    | and _ | or _ | iff _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems n t xs with
      | tautology =>
        simp only [List.any_cons, Bool.or_eq_true]
        exact Or.inr (ih hs)
      | parts _ _ => rw [hs] at h; cases h

theorem scanOrItems_parts_eval {n t : Nat} {items : List NnfExpr}
    {sls : List Lit} {comps : List NnfExpr} {s0 s1 : State} {v : Valuation}
    (hag : AgreesState n s0 s1 v)
    (hv : ∀ e ∈ items, e.ValidAt n t)
    (h : scanOrItems n t items = .parts sls comps) :
    items.any (evalNnfAt s0 s1 t) =
      (evalClause v sls || comps.any (evalNnfAt s0 s1 t)) := by
  induction items generalizing sls comps with
  | nil =>
    simp only [scanOrItems, OrScan.parts.injEq] at h
    rcases h with ⟨rfl, rfl⟩
    rfl
  | cons x xs ih =>
    have hx := hv x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · simp only [List.any_cons, evalNnfAt, evalNnf, ite_self, Bool.false_or]
        exact ih hxs h
      · simp [scanOrItems] at h
    | lit pos isNext idx =>
      simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hx
      simp only [scanOrItems] at h
      cases hs : scanOrItems n t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        have hlit := evalLit_stateLit (pos := pos) (isNext := isNext) (idx := idx) hag hx.1 hx.2
        have hrest := ih hxs hs
        simp only [List.any_cons, evalClause, hlit, hrest, Bool.or_assoc]
    | and _ | or _ | iff _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems n t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        have hrest := ih hxs hs
        simp only [List.any_cons, hrest]
        cases evalNnfAt s0 s1 t _ <;> cases evalClause v sls <;> cases comps'.any (evalNnfAt s0 s1 t) <;> rfl

theorem scanOrItems_simpleLits_bounded {n t : Nat} {items : List NnfExpr}
    {sls : List Lit} {comps : List NnfExpr}
    (hv : ∀ e ∈ items, e.ValidAt n t)
    (h : scanOrItems n t items = .parts sls comps) :
    ClauseBounded (2 * n + 1) sls := by
  induction items generalizing sls comps with
  | nil =>
    simp only [scanOrItems, OrScan.parts.injEq] at h
    rcases h with ⟨rfl, rfl⟩
    intro _ hm; cases hm
  | cons x xs ih =>
    have hx := hv x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem x he)
    cases x with
    | const b =>
      cases b
      · exact ih hxs h
      · simp [scanOrItems] at h
    | lit pos isNext idx =>
      simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hx
      simp only [scanOrItems] at h
      cases hs : scanOrItems n t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        intro l hl
        cases hl with
        | head => exact stateLit_lt hx.1 hx.2
        | tail _ hm => exact ih hxs hs l hm
    | and _ | or _ | iff _ _ _ =>
      simp only [scanOrItems] at h
      cases hs : scanOrItems n t xs with
      | tautology => rw [hs] at h; cases h
      | parts sls' comps' =>
        rw [hs] at h; cases h
        exact ih hxs hs

theorem simpleNnfLits_eval {n t : Nat} {children : List NnfExpr} {s0 s1 : State} {v : Valuation}
    (hag : AgreesState n s0 s1 v)
    (hsimp : children.all isSimpleNnf = true)
    (hv : ∀ c ∈ children, c.ValidAt n t) :
    (simpleNnfLits n t children).all (evalLit v) = children.all (evalNnfAt s0 s1 t) := by
  induction children with
  | nil => rfl
  | cons c cs ih =>
    have hc := hv c List.mem_cons_self
    have hcs : ∀ e ∈ cs, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem c he)
    simp only [List.all_cons, Bool.and_eq_true] at hsimp
    cases c with
    | lit pos isNext idx =>
      simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hc
      simp only [simpleNnfLits, List.all_cons]
      rw [evalLit_stateLit hag hc.1 hc.2, ih hsimp.2 hcs]
    | const _ | and _ | or _ | iff _ _ _ =>
      simp [isSimpleNnf] at hsimp

theorem simpleNnfLits_bounded {n t : Nat} {children : List NnfExpr}
    (hsimp : children.all isSimpleNnf = true)
    (hv : ∀ c ∈ children, c.ValidAt n t) :
    ClauseBounded (2 * n + 1) (simpleNnfLits n t children) := by
  induction children with
  | nil => intro _ hm; cases hm
  | cons c cs ih =>
    have hc := hv c List.mem_cons_self
    have hcs : ∀ e ∈ cs, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem c he)
    simp only [List.all_cons, Bool.and_eq_true] at hsimp
    cases c with
    | lit pos isNext idx =>
      simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hc
      intro l hl
      cases hl with
      | head => exact stateLit_lt hc.1 hc.2
      | tail _ hm => exact ih hsimp.2 hcs l hm
    | const _ | and _ | or _ | iff _ _ _ =>
      simp [isSimpleNnf] at hsimp

/-- Specification predicate for `emitImplies`:
    captures monotonicity, clause prefix, variable freshness bound,
    soundness (CNF -> semantics), and completeness (semantics -> fresh-var extension). -/
def EmitSpec (n t : Nat) (guards : Clause) (node : NnfExpr) (st st' : EmitterState) : Prop :=
  st.nextId ≤ st'.nextId ∧
  ∃ emitted : CNF,
    st'.clauses = st.clauses ++ emitted ∧
    CNFBounded st'.nextId emitted ∧
    (∀ (s0 s1 : State) (v : Valuation),
      AgreesState n s0 s1 v →
      evalCNF v emitted = true →
      evalClause v guards = false →
      evalNnfAt s0 s1 t node = true) ∧
    (∀ (s0 s1 : State) (v0 : Valuation),
      AgreesState n s0 s1 v0 →
      (evalClause v0 guards = true ∨ evalNnfAt s0 s1 t node = true) →
      ∃ v1 : Valuation,
        (∀ x < st.nextId, v1 x = v0 x) ∧
        evalCNF v1 emitted = true)

def EmitAndSpec (n t : Nat) (guards : Clause) (items : List NnfExpr) (st st' : EmitterState) : Prop :=
  st.nextId ≤ st'.nextId ∧
  ∃ emitted : CNF,
    st'.clauses = st.clauses ++ emitted ∧
    CNFBounded st'.nextId emitted ∧
    (∀ (s0 s1 : State) (v : Valuation),
      AgreesState n s0 s1 v →
      evalCNF v emitted = true →
      evalClause v guards = false →
      items.all (evalNnfAt s0 s1 t) = true) ∧
    (∀ (s0 s1 : State) (v0 : Valuation),
      AgreesState n s0 s1 v0 →
      (evalClause v0 guards = true ∨ items.all (evalNnfAt s0 s1 t) = true) →
      ∃ v1 : Valuation,
        (∀ x < st.nextId, v1 x = v0 x) ∧
        evalCNF v1 emitted = true)

def EmitOrCompsSpec (n t : Nat) (comps : List NnfExpr) (st : EmitterState)
    (res : List Lit × EmitterState) : Prop :=
  let (zVars, st') := res
  st.nextId ≤ st'.nextId ∧
  ClauseBounded st'.nextId zVars ∧
  ∃ emitted : CNF,
    st'.clauses = st.clauses ++ emitted ∧
    CNFBounded st'.nextId emitted ∧
    (∀ (s0 s1 : State) (v : Valuation),
      AgreesState n s0 s1 v →
      evalCNF v emitted = true →
      evalClause v zVars = true →
      comps.any (evalNnfAt s0 s1 t) = true) ∧
    (∀ (s0 s1 : State) (v0 : Valuation),
      AgreesState n s0 s1 v0 →
      ∃ v1 : Valuation,
        (∀ x < st.nextId, v1 x = v0 x) ∧
        evalCNF v1 emitted = true ∧
        evalClause v1 zVars = comps.any (evalNnfAt s0 s1 t))

def TseitinSpec (n t : Nat) (e : BExpr) (st : EmitterState) (res : Var × EmitterState) : Prop :=
  let (z, st') := res
  st.nextId ≤ z ∧ z < st'.nextId ∧
  ∃ emitted : CNF,
    st'.clauses = st.clauses ++ emitted ∧
    CNFBounded st'.nextId emitted ∧
    (∀ (s0 s1 : State) (v : Valuation),
      AgreesState n s0 s1 v →
      evalCNF v emitted = true →
      v z = evalBExprAt s0 s1 t e) ∧
    (∀ (s0 s1 : State) (v0 : Valuation),
      AgreesState n s0 s1 v0 →
      ∃ v1 : Valuation,
        (∀ x < st.nextId, v1 x = v0 x) ∧
        v1 z = evalBExprAt s0 s1 t e ∧
        evalCNF v1 emitted = true)

theorem agreesState_of_prefix {n bound : Nat} {s0 s1 : State} {v0 v1 : Valuation}
    (hle : 2 * n + 1 ≤ bound)
    (hag : AgreesState n s0 s1 v0)
    (heq : ∀ x < bound, v1 x = v0 x) :
    AgreesState n s0 s1 v1 := by
  intro i hi
  constructor
  · rw [heq (i + 1) (by omega)]; exact (hag i hi).1
  · rw [heq (n + i + 1) (by omega)]; exact (hag i hi).2

/-- Helper lemma for chaining two emitter extensions while preserving agreement below `st0.nextId`. -/
theorem evalClause_extra_map {v : Valuation} {base : Clause} {lits : List Lit} :
    evalCNF v (lits.map (fun l => base ++ [l])) =
      (evalClause v base || lits.all (evalLit v)) := by
  induction lits with
  | nil => simp [evalCNF]
  | cons l ls ih =>
    simp only [List.map_cons, evalCNF, List.all_cons, evalClause_append] at ih ⊢
    rw [ih]
    have h1 : evalClause v [l] = evalLit v l := by simp [evalClause]
    rw [h1]
    cases evalClause v base <;> cases evalLit v l <;> cases ls.all (evalLit v) <;> rfl

theorem cnfBounded_extra_map {bound : Nat} {base : Clause} {lits : List Lit}
    (hb1 : ClauseBounded bound base) (hb2 : ClauseBounded bound lits) :
    CNFBounded bound (lits.map (fun l => base ++ [l])) := by
  intro c hc
  obtain ⟨l, hl, rfl⟩ := List.mem_map.mp hc
  intro x hx
  cases List.mem_append.mp hx with
  | inl h => exact hb1 x h
  | inr h =>
    rw [List.mem_singleton.mp h]
    exact hb2 l hl

mutual
theorem emitImplies_spec (n t : Nat) (guards : Clause) :
    ∀ (node : NnfExpr) (st : EmitterState)
      (_hnext : 2 * n + 1 ≤ st.nextId)
      (_hg : ClauseBounded st.nextId guards)
      (_hv : node.ValidAt n t),
      EmitSpec n t guards node st (emitImplies n t guards node st)
  | .const true, st, _, _, _ => by
      unfold emitImplies
      refine ⟨Nat.le_refl _, [], by simp, (fun _ h => by cases h), ?_, ?_⟩
      · intro _ _ _ _ _ _; simp [evalNnfAt, evalNnf]
      · intro _ _ v0 _ _; exact ⟨v0, fun _ _ => rfl, rfl⟩
  | .const false, st, _, hg, _ => by
      unfold emitImplies
      refine ⟨Nat.le_refl _, [guards], rfl, ?_, ?_, ?_⟩
      · intro c hc; rw [List.mem_singleton.mp hc]; exact hg
      · intro _ _ v _ hcnf hgf
        simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true] at hcnf
        rw [hgf] at hcnf; cases hcnf
      · intro s0 s1 v0 _ hdisj
        rcases hdisj with hgt | hfalse
        · exact ⟨v0, fun _ _ => rfl, by simp [evalCNF, hgt]⟩
        · simp [evalNnfAt, evalNnf] at hfalse
  | .lit pos isNext idx, st, hnext, hg, hv => by
    simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hv
    unfold emitImplies
    have hlitB : (stateLit n t pos isNext idx).var < st.nextId :=
      Nat.lt_of_lt_of_le (stateLit_lt hv.1 hv.2) hnext
    refine ⟨Nat.le_refl _, [guards ++ [stateLit n t pos isNext idx]], rfl, ?_, ?_, ?_⟩
    · intro c hc
      rw [List.mem_singleton.mp hc]
      intro l hl
      cases List.mem_append.mp hl with
      | inl h => exact hg l h
      | inr h => rw [List.mem_singleton.mp h]; exact hlitB
    · intro s0 s1 v hag hcnf hgf
      simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
        hgf, Bool.false_or] at hcnf
      simp only [evalClause, List.any_cons, List.any_nil, Bool.or_false] at hcnf
      rw [← evalLit_stateLit hag hv.1 hv.2]
      exact hcnf
    · intro s0 s1 v0 hag hdisj
      refine ⟨v0, fun _ _ => rfl, ?_⟩
      simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
        Bool.or_eq_true]
      rcases hdisj with hgt | hnt
      · exact Or.inl hgt
      · right
        simp only [evalClause, List.any_cons, List.any_nil, Bool.or_false]
        rw [evalLit_stateLit hag hv.1 hv.2]
        exact hnt
  | .and items, st, hnext, hg, hv => by
    simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hv
    have hitems : ∀ e ∈ items, e.ValidAt n t := by
      intro e he
      refine ⟨hv.1 e he, ?_⟩
      rcases hv.2 with rfl | ⟨rfl, hnn⟩
      · exact Or.inl rfl
      · exact Or.inr ⟨rfl, hnn e he⟩
    unfold emitImplies
    dsimp only
    split
    · -- Factored guard case: fresh g = st.nextId
      let g := st.nextId
      let st1 : EmitterState :=
        { nextId := g + 1, clauses := st.clauses ++ [guards ++ [⟨g, true⟩]] }
      have hsub := emitAndList_spec n t [⟨g, false⟩] items st1
        (by dsimp [st1, g]; omega)
        (fun l hl => by rw [List.mem_singleton.mp hl]; simp [st1, g])
        hitems
      obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := hsub
      have hle_st : st.nextId ≤ (emitAndList n t [⟨g, false⟩] items st1).nextId :=
        Nat.le_trans (Nat.le_succ _) hle1
      refine ⟨hle_st,
        [guards ++ [⟨g, true⟩]] ++ em1,
        by rw [hcl1, List.append_assoc],
        ?_, ?_, ?_⟩
      · intro c hc
        cases List.mem_append.mp hc with
        | inl h =>
          rw [List.mem_singleton.mp h]
          intro l hl
          cases List.mem_append.mp hl with
          | inl hgl => exact Nat.lt_of_lt_of_le (hg l hgl) hle_st
          | inr hgl =>
            rw [List.mem_singleton.mp hgl]
            exact Nat.lt_of_lt_of_le (Nat.lt_succ_self g) hle1
        | inr h => exact hbd1 c h
      · intro s0 s1 v hag hcnf hgf
        rw [evalCNF_append, Bool.and_eq_true] at hcnf
        have hgClause := hcnf.1
        simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
          hgf, Bool.false_or] at hgClause
        simp only [evalClause, List.any_cons, List.any_nil, Bool.or_false, evalLit,
          beq_true] at hgClause
        have hng : evalClause v [⟨g, false⟩] = false := by
          simp [evalClause, evalLit, hgClause]
        rw [evalNnfAt_and]
        exact hsnd1 s0 s1 v hag hcnf.2 hng
      · intro s0 s1 v0 hag hdisj
        let vMid := updateVal v0 g (!evalClause v0 guards)
        have hpreMid : ∀ x < g, vMid x = v0 x := fun x hx =>
          updateVal_ne v0 g x _ (Nat.ne_of_lt hx)
        have hagMid : AgreesState n s0 s1 vMid :=
          agreesState_of_prefix (by dsimp [g]; omega) hag hpreMid
        have harg : evalClause vMid [⟨g, false⟩] = true ∨ items.all (evalNnfAt s0 s1 t) = true := by
          rcases hdisj with hgt | hnt
          · left
            have hvmg : vMid g = false := by simp [vMid, updateVal_self, hgt]
            simp [evalClause, evalLit, hvmg]
          · right
            rw [evalNnfAt_and] at hnt
            exact hnt
        obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 vMid hagMid harg
        refine ⟨v1, fun x hx => ?_, ?_⟩
        · rw [hpre1 x (by dsimp [st1, g]; omega), hpreMid x hx]
        · rw [evalCNF_append, Bool.and_eq_true]
          refine ⟨?_, hcnf1⟩
          have hgv1 : v1 g = !evalClause v0 guards := by
            rw [hpre1 g (by dsimp [st1, g]; omega)]
            simp [vMid, updateVal_self]
          have hguardsEq : evalClause v1 guards = evalClause v0 guards :=
            evalClause_congr hg (fun x hx => by
              rw [hpre1 x (by dsimp [st1, g]; omega), hpreMid x hx])
          have hsingle : evalClause v1 [⟨g, true⟩] = !evalClause v0 guards := by
            simp [evalClause, evalLit, hgv1]
          simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
            hguardsEq, hsingle]
          cases evalClause v0 guards <;> rfl
    · -- Unfactored guard case
      have hsub := emitAndList_spec n t guards items st hnext hg hitems
      obtain ⟨hle, em, hcl, hbd, hsnd, hcmp⟩ := hsub
      refine ⟨hle, em, hcl, hbd, ?_, ?_⟩
      · intro s0 s1 v hag hcnf hgf
        rw [evalNnfAt_and]
        exact hsnd s0 s1 v hag hcnf hgf
      · intro s0 s1 v0 hag hdisj
        apply hcmp s0 s1 v0 hag
        rcases hdisj with hgt | hnt
        · exact Or.inl hgt
        · right
          rw [evalNnfAt_and] at hnt
          exact hnt
  | .or items, st, hnext, hg, hv => by
    simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hv
    have hitems : ∀ e ∈ items, e.ValidAt n t := by
      intro e he
      refine ⟨hv.1 e he, ?_⟩
      rcases hv.2 with rfl | ⟨rfl, hnn⟩
      · exact Or.inl rfl
      · exact Or.inr ⟨rfl, hnn e he⟩
    cases hscan : scanOrItems n t items with
    | tautology =>
      rw [emitImplies_or_taut n t guards items st hscan]
      refine ⟨Nat.le_refl _, [], by simp, (fun _ h => by cases h), ?_, ?_⟩
      · intro s0 s1 _ _ _ _
        rw [evalNnfAt_or]
        exact scanOrItems_tautology s0 s1 hscan
      · intro _ _ v0 _ _; exact ⟨v0, fun _ _ => rfl, rfl⟩
    | parts simpleLits compounds =>
      have hslsB : ClauseBounded st.nextId simpleLits :=
        clauseBounded_mono hnext (scanOrItems_simpleLits_bounded hitems hscan)
      have hcompsV : ∀ e ∈ compounds, e.ValidAt n t :=
        scanOrItems_validAt hitems hscan
      have hEmitComps : ∀ (cs : List NnfExpr),
          scanOrItems n t items = .parts simpleLits cs →
          (EmitOrCompsSpec n t cs st (emitOrComps n t cs st)) →
          EmitSpec n t guards (.or items) st
            (let (zVars, st1) := emitOrComps n t cs st
             { st1 with clauses := st1.clauses ++ [guards ++ simpleLits ++ zVars] }) := by
        intro cs hcs hsub
        generalize hres : emitOrComps n t cs st = res at hsub ⊢
        rcases res with ⟨zVars, st1⟩
        dsimp only [EmitOrCompsSpec] at hsub ⊢
        obtain ⟨hle1, hzB, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := hsub
        refine ⟨hle1, em1 ++ [guards ++ simpleLits ++ zVars],
          by rw [hcl1, List.append_assoc], ?_, ?_, ?_⟩
        · intro c hc
          cases List.mem_append.mp hc with
          | inl h => exact hbd1 c h
          | inr h =>
            rw [List.mem_singleton.mp h]
            intro l hl
            cases List.mem_append.mp hl with
            | inl hgs =>
              cases List.mem_append.mp hgs with
              | inl h1 => exact Nat.lt_of_lt_of_le (hg l h1) hle1
              | inr h2 => exact Nat.lt_of_lt_of_le (hslsB l h2) hle1
            | inr hz => exact hzB l hz
        · intro s0 s1 v hag hcnf hgf
          rw [evalCNF_append, Bool.and_eq_true] at hcnf
          have hfinal := hcnf.2
          simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
            hgf, Bool.false_or, Bool.or_eq_true] at hfinal
          have hev := scanOrItems_parts_eval hag hitems hcs
          rw [evalNnfAt_or]
          rcases hfinal with hsl | hz
          · rw [hsl, Bool.true_or] at hev; exact hev
          · have hct := hsnd1 s0 s1 v hag hcnf.1 hz
            rw [hct, Bool.or_true] at hev; exact hev
        · intro s0 s1 v0 hag hdisj
          obtain ⟨v1, hpre1, hcnf1, hzv1⟩ := hcmp1 s0 s1 v0 hag
          refine ⟨v1, hpre1, ?_⟩
          rw [evalCNF_append, Bool.and_eq_true]
          refine ⟨hcnf1, ?_⟩
          have hge := evalClause_congr hg hpre1
          have hsle := evalClause_congr hslsB hpre1
          simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
            hge, hsle, hzv1]
          rcases hdisj with hgt | hnt
          · simp [hgt]
          · have hev := scanOrItems_parts_eval hag hitems hcs
            rw [evalNnfAt_or] at hnt
            rw [hnt] at hev
            cases evalClause v0 guards <;> simp [← hev]
      cases compounds with
      | nil =>
        rw [emitImplies_or_nil n t guards items simpleLits st hscan]
        refine ⟨Nat.le_refl _, [guards ++ simpleLits], rfl, ?_, ?_, ?_⟩
        · intro c hc
          rw [List.mem_singleton.mp hc]
          intro l hl
          cases List.mem_append.mp hl with
          | inl h => exact hg l h
          | inr h => exact hslsB l h
        · intro s0 s1 v hag hcnf hgf
          simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
            hgf, Bool.false_or] at hcnf
          have hev := scanOrItems_parts_eval hag hitems hscan
          rw [hcnf] at hev
          rw [evalNnfAt_or]
          simpa using hev
        · intro s0 s1 v0 hag hdisj
          refine ⟨v0, fun _ _ => rfl, ?_⟩
          simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause_append,
            Bool.or_eq_true]
          rcases hdisj with hgt | hnt
          · exact Or.inl hgt
          · right
            have hev := scanOrItems_parts_eval hag hitems hscan
            rw [evalNnfAt_or] at hnt
            rw [hnt] at hev
            simpa using hev.symm
      | cons c0 crest =>
        cases crest with
        | nil =>
          cases c0 with
          | and children =>
            rw [emitImplies_or_and n t guards items children simpleLits st hscan]
            split
            · rename_i hcond
              have hsimp : children.all isSimpleNnf = true := (Bool.and_eq_true_iff.mp hcond).1
              have hchV : ∀ c ∈ children, c.ValidAt n t := by
                have handV := hcompsV (.and children) List.mem_cons_self
                simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at handV
                intro c hc
                refine ⟨handV.1 c hc, ?_⟩
                rcases handV.2 with rfl | ⟨rfl, hnn⟩
                · exact Or.inl rfl
                · exact Or.inr ⟨rfl, hnn c hc⟩
              let base := guards ++ simpleLits
              let extra := (simpleNnfLits n t children).map (fun l => base ++ [l])
              have hbaseB : ClauseBounded st.nextId base := by
                intro l hl
                cases List.mem_append.mp hl with
                | inl h => exact hg l h
                | inr h => exact hslsB l h
              have hchB : ClauseBounded st.nextId (simpleNnfLits n t children) :=
                clauseBounded_mono hnext (simpleNnfLits_bounded hsimp hchV)
              refine ⟨Nat.le_refl _, extra, rfl, cnfBounded_extra_map hbaseB hchB, ?_, ?_⟩
              · intro s0 s1 v hag hcnf hgf
                rw [evalClause_extra_map, evalClause_append, hgf, Bool.false_or] at hcnf
                have hev := scanOrItems_parts_eval hag hitems hscan
                have hchl := simpleNnfLits_eval hag hsimp hchV
                rw [hchl] at hcnf
                simp only [List.any_cons, List.any_nil, Bool.or_false, evalNnfAt_and] at hev
                rw [hcnf] at hev
                rw [evalNnfAt_or]
                exact hev
              · intro s0 s1 v0 hag hdisj
                refine ⟨v0, fun _ _ => rfl, ?_⟩
                rw [evalClause_extra_map, evalClause_append]
                rcases hdisj with hgt | hnt
                · simp [hgt]
                · have hev := scanOrItems_parts_eval hag hitems hscan
                  rw [evalNnfAt_or] at hnt
                  simp only [List.any_cons, List.any_nil, Bool.or_false, evalNnfAt_and] at hev
                  rw [hnt] at hev
                  rw [simpleNnfLits_eval hag hsimp hchV]
                  cases evalClause v0 guards <;> simp [← hev]
            · have _ := scanOrItems_weight hscan
              exact hEmitComps [.and children] hscan
                (emitOrComps_spec n t [.and children] st hnext hcompsV)
          | const b =>
            rw [emitImplies_or_general n t guards items [.const b] simpleLits st hscan (by intro h; cases h) (fun _ h => by cases h)]
            have _ := scanOrItems_weight hscan
            exact hEmitComps [.const b] hscan
              (emitOrComps_spec n t [.const b] st hnext hcompsV)
          | lit pos isNext idx =>
            rw [emitImplies_or_general n t guards items [.lit pos isNext idx] simpleLits st hscan (by intro h; cases h) (fun _ h => by cases h)]
            have _ := scanOrItems_weight hscan
            exact hEmitComps [.lit pos isNext idx] hscan
              (emitOrComps_spec n t [.lit pos isNext idx] st hnext hcompsV)
          | or es =>
            rw [emitImplies_or_general n t guards items [.or es] simpleLits st hscan (by intro h; cases h) (fun _ h => by cases h)]
            have _ := scanOrItems_weight hscan
            exact hEmitComps [.or es] hscan
              (emitOrComps_spec n t [.or es] st hnext hcompsV)
          | iff a b neg =>
            rw [emitImplies_or_general n t guards items [.iff a b neg] simpleLits st hscan (by intro h; cases h) (fun _ h => by cases h)]
            have _ := scanOrItems_weight hscan
            exact hEmitComps [.iff a b neg] hscan
              (emitOrComps_spec n t [.iff a b neg] st hnext hcompsV)
        | cons c1 crest2 =>
          rw [emitImplies_or_general n t guards items (c0 :: c1 :: crest2) simpleLits st hscan (by intro h; cases h) (fun _ h => by cases h)]
          have _ := scanOrItems_weight hscan
          exact hEmitComps (c0 :: c1 :: crest2) hscan
            (emitOrComps_spec n t (c0 :: c1 :: crest2) st hnext hcompsV)
  | .iff lhs rhs negated, st, hnext, hg, hv => by
    simp only [NnfExpr.ValidAt, NnfExpr.InBounds, NnfExpr.NoNext] at hv
    have hlV : lhs.ValidAt n t := by
      refine ⟨hv.1.1, ?_⟩
      rcases hv.2 with rfl | ⟨rfl, hnn⟩
      · exact Or.inl rfl
      · exact Or.inr ⟨rfl, hnn.1⟩
    have hrV : rhs.ValidAt n t := by
      refine ⟨hv.1.2, ?_⟩
      rcases hv.2 with rfl | ⟨rfl, hnn⟩
      · exact Or.inl rfl
      · exact Or.inr ⟨rfl, hnn.2⟩
    unfold emitImplies
    dsimp only
    have hta := tseitinBool_spec n t lhs st hnext hlV
    generalize hresa : tseitinBool n t lhs st = resa at hta ⊢
    rcases resa with ⟨za, st1⟩
    dsimp only [TseitinSpec] at hta
    obtain ⟨hzaLo, hzaHi, ema, hcla, hbda, hsnda, hcmpa⟩ := hta
    have hle1 : st.nextId ≤ st1.nextId := Nat.le_trans hzaLo (Nat.le_of_lt hzaHi)
    have htb := tseitinBool_spec n t rhs st1 (Nat.le_trans hnext hle1) hrV
    generalize hresb : tseitinBool n t rhs st1 = resb at htb ⊢
    rcases resb with ⟨zb, st2⟩
    dsimp only [TseitinSpec] at htb
    obtain ⟨hzbLo, hzbHi, emb, hclb, hbdb, hsndb, hcmpb⟩ := htb
    have hle2 : st1.nextId ≤ st2.nextId := Nat.le_trans hzbLo (Nat.le_of_lt hzbHi)
    have hle12 : st.nextId ≤ st2.nextId := Nat.le_trans hle1 hle2
    let p1 : Clause := if !negated then [⟨za, false⟩, ⟨zb, true⟩] else [⟨za, true⟩, ⟨zb, true⟩]
    let p2 : Clause := if !negated then [⟨za, true⟩, ⟨zb, false⟩] else [⟨za, false⟩, ⟨zb, false⟩]
    have hpB : ClauseBounded st2.nextId p1 ∧ ClauseBounded st2.nextId p2 := by
      have hza2 : za < st2.nextId := Nat.lt_of_lt_of_le hzaHi hle2
      cases negated <;> constructor <;> intro l hl <;>
        simp only [p1, p2, Bool.not_false, Bool.not_true, ite_true, Bool.false_eq_true, ite_false,
          List.mem_cons, List.not_mem_nil, or_false] at hl <;>
        (rcases hl with rfl | rfl <;> first | exact hza2 | exact hzbHi)
    have hcl_eq : (st2.clauses ++ [guards ++ p1, guards ++ p2]) =
        st.clauses ++ (ema ++ emb ++ [guards ++ p1, guards ++ p2]) := by
      simp only [hclb, hcla, List.append_assoc]
    refine ⟨hle12, ema ++ emb ++ [guards ++ p1, guards ++ p2], ?_, ?_, ?_, ?_⟩
    · cases negated <;> simpa [p1, p2] using hcl_eq
    · intro c hc
      cases List.mem_append.mp hc with
      | inl hab =>
        cases List.mem_append.mp hab with
        | inl ha => exact clauseBounded_mono hle2 (hbda c ha)
        | inr hb => exact hbdb c hb
      | inr hpair =>
        simp only [List.mem_cons, List.not_mem_nil, or_false] at hpair
        rcases hpair with rfl | rfl
        · intro l hl
          cases List.mem_append.mp hl with
          | inl hgl => exact Nat.lt_of_lt_of_le (hg l hgl) hle12
          | inr hpl => exact hpB.1 l hpl
        · intro l hl
          cases List.mem_append.mp hl with
          | inl hgl => exact Nat.lt_of_lt_of_le (hg l hgl) hle12
          | inr hpl => exact hpB.2 l hpl
    · intro s0 s1 v hag hcnf hgf
      rw [evalCNF_append, evalCNF_append, Bool.and_eq_true, Bool.and_eq_true] at hcnf
      have hvza := hsnda s0 s1 v hag hcnf.1.1
      have hvzb := hsndb s0 s1 v hag hcnf.1.2
      have hpairs := hcnf.2
      simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, Bool.and_eq_true,
        evalClause_append, hgf, Bool.false_or] at hpairs
      have hevIff : evalNnfAt s0 s1 t (.iff lhs rhs negated) =
          (if negated then !(evalBExprAt s0 s1 t lhs == evalBExprAt s0 s1 t rhs)
           else (evalBExprAt s0 s1 t lhs == evalBExprAt s0 s1 t rhs)) := by
        unfold evalNnfAt evalBExprAt evalNnf; split <;> rfl
      rw [hevIff]
      cases negated <;> simp only [p1, p2, Bool.not_false, Bool.not_true, ite_true,
        Bool.false_eq_true, ite_false, evalClause, List.any_cons, List.any_nil,
        Bool.or_false, evalLit, hvza, hvzb] at hpairs ⊢ <;>
        cases hl : evalBExprAt s0 s1 t lhs <;> cases hr : evalBExprAt s0 s1 t rhs <;>
        simp_all
    · intro s0 s1 v0 hag hdisj
      obtain ⟨v1, hpre1, hza1, hcnfa⟩ := hcmpa s0 s1 v0 hag
      have hag1 : AgreesState n s0 s1 v1 :=
        agreesState_of_prefix hnext hag hpre1
      obtain ⟨v2, hpre2, hzb2, hcnfb⟩ := hcmpb s0 s1 v1 hag1
      have hpre12 : ∀ x < st.nextId, v2 x = v0 x := fun x hx => by
        rw [hpre2 x (Nat.lt_of_lt_of_le hx hle1), hpre1 x hx]
      have hza2 : v2 za = evalBExprAt s0 s1 t lhs := by
        rw [hpre2 za hzaHi]; exact hza1
      have hcnfa2 : evalCNF v2 ema = true := by
        rw [evalCNF_congr hbda hpre2]; exact hcnfa
      have hge : evalClause v2 guards = evalClause v0 guards :=
        evalClause_congr hg hpre12
      refine ⟨v2, hpre12, ?_⟩
      rw [evalCNF_append, evalCNF_append, Bool.and_eq_true, Bool.and_eq_true]
      refine ⟨⟨hcnfa2, hcnfb⟩, ?_⟩
      simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, Bool.and_eq_true,
        evalClause_append, hge]
      rcases hdisj with hgt | hnt
      · simp [hgt]
      · have hevIff : evalNnfAt s0 s1 t (.iff lhs rhs negated) =
            (if negated then !(evalBExprAt s0 s1 t lhs == evalBExprAt s0 s1 t rhs)
             else (evalBExprAt s0 s1 t lhs == evalBExprAt s0 s1 t rhs)) := by
          unfold evalNnfAt evalBExprAt evalNnf; split <;> rfl
        rw [hevIff] at hnt
        cases negated <;> simp only [p1, p2, Bool.not_false, Bool.not_true, ite_true,
          Bool.false_eq_true, ite_false, evalClause, List.any_cons, List.any_nil,
          Bool.or_false, evalLit, hza2, hzb2] at hnt ⊢ <;>
          cases hl : evalBExprAt s0 s1 t lhs <;> cases hr : evalBExprAt s0 s1 t rhs <;>
          simp_all
termination_by node => 2 * node.weight
decreasing_by
  all_goals simp_wf
  all_goals simp only [NnfExpr.weight] at *
  all_goals omega

theorem emitAndList_spec (n t : Nat) (guards : Clause) :
    ∀ (items : List NnfExpr) (st : EmitterState)
      (_hnext : 2 * n + 1 ≤ st.nextId)
      (_hg : ClauseBounded st.nextId guards)
      (_hv : ∀ e ∈ items, e.ValidAt n t),
      EmitAndSpec n t guards items st (emitAndList n t guards items st)
  | [], st, _, _, _ => by
    unfold emitAndList
    refine ⟨Nat.le_refl _, [], by simp, (fun _ h => by cases h), ?_, ?_⟩
    · intro _ _ _ _ _ _; rfl
    · intro _ _ v0 _ _; exact ⟨v0, fun _ _ => rfl, rfl⟩
  | x :: xs, st, hnext, hg, hv => by
    unfold emitAndList
    dsimp only
    have hx := hv x List.mem_cons_self
    have hxs : ∀ e ∈ xs, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem x he)
    have h1 := emitImplies_spec n t guards x st hnext hg hx
    obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := h1
    let st1 := emitImplies n t guards x st
    have h2 := emitAndList_spec n t guards xs st1
      (Nat.le_trans hnext hle1) (clauseBounded_mono hle1 hg) hxs
    obtain ⟨hle2, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := h2
    refine ⟨Nat.le_trans hle1 hle2, em1 ++ em2,
      by rw [hcl2]; dsimp only [st1]; rw [hcl1, List.append_assoc], ?_, ?_, ?_⟩
    · intro c hc
      cases List.mem_append.mp hc with
      | inl h => exact clauseBounded_mono hle2 (hbd1 c h)
      | inr h => exact hbd2 c h
    · intro s0 s1 v hag hcnf hgf
      rw [evalCNF_append, Bool.and_eq_true] at hcnf
      simp only [List.all_cons, Bool.and_eq_true]
      exact ⟨hsnd1 s0 s1 v hag hcnf.1 hgf, hsnd2 s0 s1 v hag hcnf.2 hgf⟩
    · intro s0 s1 v0 hag hdisj
      have harg1 : evalClause v0 guards = true ∨ evalNnfAt s0 s1 t x = true := by
        rcases hdisj with hgt | hall
        · exact Or.inl hgt
        · simp only [List.all_cons, Bool.and_eq_true] at hall
          exact Or.inr hall.1
      obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 v0 hag harg1
      have hag1 : AgreesState n s0 s1 v1 := agreesState_of_prefix hnext hag hpre1
      have hge1 : evalClause v1 guards = evalClause v0 guards := evalClause_congr hg hpre1
      have harg2 : evalClause v1 guards = true ∨ xs.all (evalNnfAt s0 s1 t) = true := by
        rcases hdisj with hgt | hall
        · exact Or.inl (by rw [hge1]; exact hgt)
        · simp only [List.all_cons, Bool.and_eq_true] at hall
          exact Or.inr hall.2
      obtain ⟨v2, hpre2, hcnf2⟩ := hcmp2 s0 s1 v1 hag1 harg2
      refine ⟨v2, fun y hy => by rw [hpre2 y (Nat.lt_of_lt_of_le hy hle1), hpre1 y hy], ?_⟩
      rw [evalCNF_append, Bool.and_eq_true]
      exact ⟨by rw [evalCNF_congr hbd1 hpre2]; exact hcnf1, hcnf2⟩
termination_by items => 2 * nnfListWeight items + 1
decreasing_by
  all_goals simp_wf
  all_goals simp only [nnfListWeight]
  all_goals omega

theorem emitOrComps_spec (n t : Nat) :
    ∀ (comps : List NnfExpr) (st : EmitterState)
      (_hnext : 2 * n + 1 ≤ st.nextId)
      (_hv : ∀ e ∈ comps, e.ValidAt n t),
      EmitOrCompsSpec n t comps st (emitOrComps n t comps st)
  | [], st, _, _ => by
    unfold emitOrComps
    refine ⟨Nat.le_refl _, (fun _ h => by cases h), [], by simp, (fun _ h => by cases h), ?_, ?_⟩
    · intro _ _ _ _ _ hz; simp [evalClause] at hz
    · intro _ _ v0 _; exact ⟨v0, fun _ _ => rfl, rfl, rfl⟩
  | comp :: rest, st, hnext, hv => by
    unfold emitOrComps
    dsimp only
    have hcomp := hv comp List.mem_cons_self
    have hrest : ∀ e ∈ rest, e.ValidAt n t := fun e he => hv e (List.mem_cons_of_mem comp he)
    let z := st.nextId
    let st1 : EmitterState := { st with nextId := z + 1 }
    have h1 := emitImplies_spec n t [⟨z, false⟩] comp st1
      (by dsimp [st1, z]; omega)
      (fun l hl => by rw [List.mem_singleton.mp hl]; simp [st1, z])
      hcomp
    let st2 := emitImplies n t [⟨z, false⟩] comp st1
    obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := h1
    have hle02 : st.nextId ≤ st2.nextId := Nat.le_trans (Nat.le_succ _) hle1
    have h2 := emitOrComps_spec n t rest st2 (Nat.le_trans hnext hle02) hrest
    generalize hres2 : emitOrComps n t rest st2 = res2 at h2 ⊢
    rcases res2 with ⟨zRest, st3⟩
    dsimp only [EmitOrCompsSpec] at h2
    obtain ⟨hle2, hzRestB, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := h2
    have hle13 : st.nextId ≤ st3.nextId := Nat.le_trans hle02 hle2
    refine ⟨hle13, ?_, em1 ++ em2,
      by rw [hcl2]; dsimp only [st2]; rw [hcl1]; simp [st1, List.append_assoc], ?_, ?_, ?_⟩
    · intro l hl
      cases hl with
      | head => exact Nat.lt_of_lt_of_le (Nat.lt_succ_self z) (Nat.le_trans hle1 hle2)
      | tail _ hm => exact hzRestB l hm
    · intro c hc
      cases List.mem_append.mp hc with
      | inl h => exact clauseBounded_mono hle2 (hbd1 c h)
      | inr h => exact hbd2 c h
    · intro s0 s1 v hag hcnf hzv
      rw [evalCNF_append, Bool.and_eq_true] at hcnf
      simp only [evalClause, List.any_cons, Bool.or_eq_true] at hzv
      simp only [List.any_cons, Bool.or_eq_true]
      rcases hzv with hzt | hzrest
      · left
        have hng : evalClause v [⟨z, false⟩] = false := by
          simp only [evalLit, beq_true] at hzt
          have hvz : v z = true := hzt
          simp [evalClause, evalLit, hvz]
        exact hsnd1 s0 s1 v hag hcnf.1 hng
      · right
        exact hsnd2 s0 s1 v hag hcnf.2 hzrest
    · intro s0 s1 v0 hag
      let vMid := updateVal v0 z (evalNnfAt s0 s1 t comp)
      have hpreMid : ∀ x < z, vMid x = v0 x := fun x hx =>
        updateVal_ne v0 z x _ (Nat.ne_of_lt hx)
      have hagMid : AgreesState n s0 s1 vMid :=
        agreesState_of_prefix hnext hag hpreMid
      have harg1 : evalClause vMid [⟨z, false⟩] = true ∨ evalNnfAt s0 s1 t comp = true := by
        cases hc : evalNnfAt s0 s1 t comp with
        | true => exact Or.inr rfl
        | false =>
          left
          have hvmz : vMid z = false := by simp [vMid, updateVal_self, hc]
          simp [evalClause, evalLit, hvmz]
      obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 vMid hagMid harg1
      have hag1 : AgreesState n s0 s1 v1 :=
        agreesState_of_prefix (Nat.le_trans hnext (Nat.le_succ _)) hagMid hpre1
      obtain ⟨v2, hpre2, hcnf2, hzr2⟩ := hcmp2 s0 s1 v1 hag1
      refine ⟨v2, fun x hx => ?_, ?_, ?_⟩
      · rw [hpre2 x (Nat.lt_of_lt_of_le (Nat.lt_succ_of_lt hx) hle1),
            hpre1 x (Nat.lt_succ_of_lt hx),
            hpreMid x hx]
      · rw [evalCNF_append, Bool.and_eq_true]
        exact ⟨by rw [evalCNF_congr hbd1 hpre2]; exact hcnf1, hcnf2⟩
      · have hvz2 : v2 z = evalNnfAt s0 s1 t comp := by
          rw [hpre2 z (Nat.lt_of_lt_of_le (Nat.lt_succ_self z) hle1),
              hpre1 z (Nat.lt_succ_self z)]
          simp [vMid, updateVal_self]
        have hclz : evalClause v2 (⟨z, true⟩ :: zRest) = (evalLit v2 ⟨z, true⟩ || evalClause v2 zRest) := rfl
        rw [hclz, hzr2]
        simp [evalLit, hvz2]
termination_by comps => 2 * nnfListWeight comps + 1
decreasing_by
  all_goals simp_wf
  all_goals simp only [nnfListWeight]
  all_goals omega

theorem tseitinBool_spec (n t : Nat) (e : BExpr) (st : EmitterState)
    (hnext : 2 * n + 1 ≤ st.nextId)
    (hv : e.ValidAt n t) :
    TseitinSpec n t e st (tseitinBool n t e st) := by
  unfold tseitinBool
  dsimp only
  let z := st.nextId
  let st1 : EmitterState := { st with nextId := z + 1 }
  have hpos := emitImplies_spec n t [⟨z, false⟩] (toNNF e false) st1
    (Nat.le_trans hnext (Nat.le_succ _))
    (fun l hl => by rw [List.mem_singleton.mp hl]; simp [st1, z])
    (toNNF_validAt hv false)
  let st2 := emitImplies n t [⟨z, false⟩] (toNNF e false) st1
  obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := hpos
  have hle02 : st.nextId ≤ st2.nextId := Nat.le_trans (Nat.le_succ _) hle1
  have hneg := emitImplies_spec n t [⟨z, true⟩] (toNNF e true) st2
    (Nat.le_trans hnext hle02)
    (fun l hl => by rw [List.mem_singleton.mp hl]; exact Nat.lt_of_lt_of_le (Nat.lt_succ_self z) hle1)
    (toNNF_validAt hv true)
  obtain ⟨hle2, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := hneg
  refine ⟨Nat.le_refl _, Nat.lt_of_lt_of_le (Nat.lt_succ_self z) (Nat.le_trans hle1 hle2),
    em1 ++ em2, by rw [hcl2]; dsimp only [st2]; rw [hcl1]; simp [st1, List.append_assoc], ?_, ?_, ?_⟩
  · intro c hc
    cases List.mem_append.mp hc with
    | inl h => exact clauseBounded_mono hle2 (hbd1 c h)
    | inr h => exact hbd2 c h
  · intro s0 s1 v hag hcnf
    rw [evalCNF_append, Bool.and_eq_true] at hcnf
    cases hvz : v z with
    | true =>
      have hng : evalClause v [⟨z, false⟩] = false := by simp [evalClause, evalLit, hvz]
      have hp := hsnd1 s0 s1 v hag hcnf.1 hng
      rw [evalNnfAt_toNNF] at hp
      simpa using hp.symm
    | false =>
      have hng : evalClause v [⟨z, true⟩] = false := by simp [evalClause, evalLit, hvz]
      have hn := hsnd2 s0 s1 v hag hcnf.2 hng
      rw [evalNnfAt_toNNF] at hn
      simp only [ite_true, Bool.not_eq_true'] at hn
      exact hn.symm
  · intro s0 s1 v0 hag
    let vMid := updateVal v0 z (evalBExprAt s0 s1 t e)
    have hpreMid : ∀ x < z, vMid x = v0 x := fun x hx =>
      updateVal_ne v0 z x _ (Nat.ne_of_lt hx)
    have hagMid : AgreesState n s0 s1 vMid :=
      agreesState_of_prefix hnext hag hpreMid
    have harg1 : evalClause vMid [⟨z, false⟩] = true ∨ evalNnfAt s0 s1 t (toNNF e false) = true := by
      rw [evalNnfAt_toNNF]
      cases he : evalBExprAt s0 s1 t e with
      | true => exact Or.inr rfl
      | false =>
        left
        have hvmz : vMid z = false := by simp [vMid, updateVal_self, he]
        simp [evalClause, evalLit, hvmz]
    obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 vMid hagMid harg1
    have hag1 : AgreesState n s0 s1 v1 :=
      agreesState_of_prefix (Nat.le_trans hnext (Nat.le_succ _)) hagMid hpre1
    have hvz1 : v1 z = evalBExprAt s0 s1 t e := by
      rw [hpre1 z (Nat.lt_succ_self z)]
      simp [vMid, updateVal_self]
    have harg2 : evalClause v1 [⟨z, true⟩] = true ∨ evalNnfAt s0 s1 t (toNNF e true) = true := by
      rw [evalNnfAt_toNNF]
      cases he : evalBExprAt s0 s1 t e with
      | true =>
        left
        simp [evalClause, evalLit, hvz1, he]
      | false =>
        right
        simp only [ite_true, Bool.not_eq_true']
    obtain ⟨v2, hpre2, hcnf2⟩ := hcmp2 s0 s1 v1 hag1 harg2
    refine ⟨v2, fun x hx => ?_, ?_, ?_⟩
    · rw [hpre2 x (Nat.lt_of_lt_of_le (Nat.lt_succ_of_lt hx) hle1),
          hpre1 x (Nat.lt_succ_of_lt hx),
          hpreMid x hx]
    · rw [hpre2 z (Nat.lt_of_lt_of_le (Nat.lt_succ_self z) hle1), hvz1]
    · rw [evalCNF_append, Bool.and_eq_true]
      exact ⟨by rw [evalCNF_congr hbd1 hpre2]; exact hcnf1, hcnf2⟩
termination_by 2 * e.weight + 1
decreasing_by
  all_goals simp_wf
  · have := toNNF_weight_le e false; omega
  · have := toNNF_weight_le e true; omega
end

/-! ## 7. Exact Compilers for `sanity`, `k = 0`, and `k = 1` (`cnf.rs::build_safety`) -/

/-- Emit a list of top-level assertions (`guards = []`) at step `t`. -/
def emitTopList (width t : Nat) (es : List BExpr) (st : EmitterState) : EmitterState :=
  match es with
  | [] => st
  | e :: rest =>
    let st1 := emitImplies width t [] (toNNF e false) st
    emitTopList width t rest st1

theorem emitTopList_spec (n t : Nat) (es : List BExpr) (st : EmitterState)
    (hnext : 2 * n + 1 ≤ st.nextId)
    (hv : ∀ e ∈ es, e.ValidAt n t) :
    st.nextId ≤ (emitTopList n t es st).nextId ∧
    ∃ emitted : CNF,
      (emitTopList n t es st).clauses = st.clauses ++ emitted ∧
      CNFBounded (emitTopList n t es st).nextId emitted ∧
      (∀ (s0 s1 : State) (v : Valuation),
        AgreesState n s0 s1 v →
        evalCNF v emitted = true →
        es.all (evalBExprAt s0 s1 t) = true) ∧
      (∀ (s0 s1 : State) (v0 : Valuation),
        AgreesState n s0 s1 v0 →
        es.all (evalBExprAt s0 s1 t) = true →
        ∃ v1 : Valuation,
          (∀ x < st.nextId, v1 x = v0 x) ∧
          evalCNF v1 emitted = true) := by
  induction es generalizing st with
  | nil =>
    unfold emitTopList
    refine ⟨Nat.le_refl _, [], by simp, (fun _ h => by cases h), ?_, ?_⟩
    · intro _ _ _ _ _; rfl
    · intro _ _ v0 _ _; exact ⟨v0, fun _ _ => rfl, rfl⟩
  | cons e rest ih =>
    unfold emitTopList
    have he := hv e List.mem_cons_self
    have hrest : ∀ x ∈ rest, x.ValidAt n t := fun x hx => hv x (List.mem_cons_of_mem e hx)
    have h1 := emitImplies_spec n t [] (toNNF e false) st hnext
      (fun _ h => by cases h) (toNNF_validAt he false)
    let st1 := emitImplies n t [] (toNNF e false) st
    obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := h1
    have h2 := ih st1 (Nat.le_trans hnext hle1) hrest
    obtain ⟨hle2, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := h2
    refine ⟨Nat.le_trans hle1 hle2, em1 ++ em2,
      by rw [hcl2, hcl1, List.append_assoc], ?_, ?_, ?_⟩
    · intro c hc
      cases List.mem_append.mp hc with
      | inl h => exact clauseBounded_mono hle2 (hbd1 c h)
      | inr h => exact hbd2 c h
    · intro s0 s1 v hag hcnf
      rw [evalCNF_append, Bool.and_eq_true] at hcnf
      have he1 := hsnd1 s0 s1 v hag hcnf.1 rfl
      rw [evalNnfAt_toNNF] at he1
      simp only [Bool.false_eq_true, ite_false] at he1
      simp only [List.all_cons, Bool.and_eq_true]
      exact ⟨he1, hsnd2 s0 s1 v hag hcnf.2⟩
    · intro s0 s1 v0 hag hall
      simp only [List.all_cons, Bool.and_eq_true] at hall
      have harg1 : evalClause v0 [] = true ∨ evalNnfAt s0 s1 t (toNNF e false) = true := by
        right; rw [evalNnfAt_toNNF]; exact hall.1
      obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 v0 hag harg1
      have hag1 : AgreesState n s0 s1 v1 := agreesState_of_prefix hnext hag hpre1
      obtain ⟨v2, hpre2, hcnf2⟩ := hcmp2 s0 s1 v1 hag1 hall.2
      refine ⟨v2, fun x hx => by rw [hpre2 x (Nat.lt_of_lt_of_le hx hle1), hpre1 x hx], ?_⟩
      rw [evalCNF_append, Bool.and_eq_true]
      exact ⟨by rw [evalCNF_congr hbd1 hpre2]; exact hcnf1, hcnf2⟩

/-- Pairwise at-most-one clauses for a list of variables (matches `cnf.rs` lines 1246-1250). -/
def atMostOne : List Var → CNF
  | [] => []
  | v :: vs => (vs.map (fun w => [⟨v, false⟩, ⟨w, false⟩])) ++ atMostOne vs

def oneHotClauses (vars : List Var) : CNF :=
  (vars.map (fun v => ⟨v, true⟩)) :: atMostOne vars

theorem atMostOne_eval_unique (v : Valuation) (vars : List Var) (chosen : Var)
    (hnd : vars.Nodup) (honly : ∀ x ∈ vars, v x = true → x = chosen) :
    evalCNF v (atMostOne vars) = true := by
  induction vars with
  | nil => rfl
  | cons a rest ih =>
    rw [List.nodup_cons] at hnd
    simp only [atMostOne, evalCNF_append, Bool.and_eq_true]
    constructor
    · apply List.all_eq_true.mpr
      intro c hc
      obtain ⟨b, hb, rfl⟩ := List.mem_map.mp hc
      simp only [evalClause, List.any_cons, List.any_nil, Bool.or_false, evalLit,
        Bool.or_eq_true, beq_false, Bool.not_eq_true']
      cases hva : v a with
      | false => exact Or.inl rfl
      | true =>
        cases hvb : v b with
        | false => exact Or.inr rfl
        | true =>
          have ha : a = chosen := honly a List.mem_cons_self hva
          have hb' : b = chosen := honly b (List.mem_cons_of_mem a hb) hvb
          subst ha; subst hb'
          exact absurd hb hnd.1
    · exact ih hnd.2 (fun x hx => honly x (List.mem_cons_of_mem a hx))

theorem oneHotClauses_eval_of_chosen (v : Valuation) (vars : List Var) (chosen : Var)
    (hnd : vars.Nodup) (hmem : chosen ∈ vars)
    (hch : v chosen = true)
    (honly : ∀ x ∈ vars, v x = true → x = chosen) :
    evalCNF v (oneHotClauses vars) = true := by
  simp only [oneHotClauses, evalCNF, List.all_cons, Bool.and_eq_true]
  constructor
  · apply List.any_eq_true.mpr
    exact ⟨⟨chosen, true⟩, List.mem_map.mpr ⟨chosen, hmem, rfl⟩, by simp [evalLit, hch]⟩
  · exact atMostOne_eval_unique v vars chosen hnd honly

theorem oneHotClauses_bounded {bound : Nat} {vars : List Var} (hb : ∀ x ∈ vars, x < bound) :
    CNFBounded bound (oneHotClauses vars) := by
  have hamo : ∀ (xs : List Var), (∀ x ∈ xs, x < bound) → CNFBounded bound (atMostOne xs) := by
    intro xs
    induction xs with
    | nil => intro _ _ hc; cases hc
    | cons a rest ih =>
      intro hxs c hc
      cases List.mem_append.mp hc with
      | inl h =>
        obtain ⟨b, hbm, rfl⟩ := List.mem_map.mp h
        intro l hl
        simp only [List.mem_cons, List.not_mem_nil, or_false] at hl
        rcases hl with rfl | rfl
        · exact hxs a List.mem_cons_self
        · exact hxs b (List.mem_cons_of_mem a hbm)
      | inr h => exact ih (fun x hx => hxs x (List.mem_cons_of_mem a hx)) c h
  intro c hc
  cases hc with
  | head =>
    intro l hl
    obtain ⟨x, hx, rfl⟩ := List.mem_map.mp hl
    exact hb x hx
  | tail _ h => exact hamo vars hb c h

/-- Action selector variable IDs: `actBase + 0, ..., actBase + m - 1` (`cnf.rs::BaseEnv::act_vid`). -/
def actionVarIds (actBase m : Nat) : List Var :=
  (List.range m).map (fun ai => actBase + ai)

theorem actionVarIds_nodup (actBase m : Nat) : (actionVarIds actBase m).Nodup := by
  unfold actionVarIds
  exact List.Pairwise.map (f := fun ai => actBase + ai)
    (fun {a b} hne heq => hne (Nat.add_left_cancel heq)) List.nodup_range

/-- Emit guarded action clauses (`[-av] -> guard` and `[-av] -> effect_with_frame`) for all actions. -/
def emitActions (numVars actBase : Nat) : Nat → List Action → EmitterState → EmitterState
  | _, [], st => st
  | idx, a :: rest, st =>
    let av := actBase + idx
    let st1 := emitImplies numVars 0 [⟨av, false⟩] (toNNF a.guard false) st
    let st2 := emitImplies numVars 0 [⟨av, false⟩] (toNNF (actionEffectWithFrame numVars a) false) st1
    emitActions numVars actBase (idx + 1) rest st2

theorem emitActions_spec (numVars actBase : Nat) (idx : Nat) (acts : List Action) (st : EmitterState)
    (hnext : 2 * numVars + 1 ≤ st.nextId)
    (hactB : actBase + idx + acts.length ≤ st.nextId)
    (hv : ∀ a ∈ acts, a.guard.InBounds numVars ∧ a.guard.NoNext ∧ a.effect.InBounds numVars) :
    st.nextId ≤ (emitActions numVars actBase idx acts st).nextId ∧
    ∃ emitted : CNF,
      (emitActions numVars actBase idx acts st).clauses = st.clauses ++ emitted ∧
      CNFBounded (emitActions numVars actBase idx acts st).nextId emitted ∧
      (∀ (s0 s1 : State) (v : Valuation) (offset : Nat) (hlt : offset < acts.length),
        AgreesState numVars s0 s1 v →
        evalCNF v emitted = true →
        v (actBase + idx + offset) = true →
        (acts[offset]'hlt).StepSem numVars s0 s1) ∧
      (∀ (s0 s1 : State) (v0 : Valuation),
        AgreesState numVars s0 s1 v0 →
        (∀ (offset : Nat) (hlt : offset < acts.length),
          v0 (actBase + idx + offset) = true → (acts[offset]'hlt).StepSem numVars s0 s1) →
        ∃ v1 : Valuation,
          (∀ x < st.nextId, v1 x = v0 x) ∧
          evalCNF v1 emitted = true) := by
  induction acts generalizing idx st with
  | nil =>
    unfold emitActions
    refine ⟨Nat.le_refl _, [], by simp, (fun _ h => by cases h), ?_, ?_⟩
    · intro _ _ _ _ hlt; cases hlt
    · intro _ _ v0 _ _; exact ⟨v0, fun _ _ => rfl, rfl⟩
  | cons a rest ih =>
    unfold emitActions
    have ha := hv a List.mem_cons_self
    have hrest : ∀ b ∈ rest, b.guard.InBounds numVars ∧ b.guard.NoNext ∧ b.effect.InBounds numVars :=
      fun b hb => hv b (List.mem_cons_of_mem a hb)
    let av := actBase + idx
    have havLt : av < st.nextId := by simp only [List.length_cons] at hactB; dsimp [av]; omega
    have h1 := emitImplies_spec numVars 0 [⟨av, false⟩] (toNNF a.guard false) st hnext
      (fun l hl => by rw [List.mem_singleton.mp hl]; exact havLt)
      (toNNF_validAt ⟨ha.1, Or.inl rfl⟩ false)
    let st1 := emitImplies numVars 0 [⟨av, false⟩] (toNNF a.guard false) st
    obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := h1
    have h2 := emitImplies_spec numVars 0 [⟨av, false⟩]
      (toNNF (actionEffectWithFrame numVars a) false) st1
      (Nat.le_trans hnext hle1)
      (fun l hl => by rw [List.mem_singleton.mp hl]; exact Nat.lt_of_lt_of_le havLt hle1)
      (toNNF_validAt ⟨actionEffectWithFrame_inBounds ha.2.2, Or.inl rfl⟩ false)
    let st2 := emitImplies numVars 0 [⟨av, false⟩] (toNNF (actionEffectWithFrame numVars a) false) st1
    obtain ⟨hle2, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := h2
    have hle12 : st.nextId ≤ st2.nextId := Nat.le_trans hle1 hle2
    have h3 := ih (idx + 1) st2 (Nat.le_trans hnext hle12)
      (by simp only [List.length_cons] at hactB; omega) hrest
    obtain ⟨hle3, em3, hcl3, hbd3, hsnd3, hcmp3⟩ := h3
    refine ⟨Nat.le_trans hle12 hle3, em1 ++ em2 ++ em3,
      by rw [hcl3]; dsimp only [st2]; rw [hcl2]; dsimp only [st1]; rw [hcl1]; simp only [List.append_assoc], ?_, ?_, ?_⟩
    · intro c hc
      cases List.mem_append.mp hc with
      | inl h12 =>
        cases List.mem_append.mp h12 with
        | inl h => exact clauseBounded_mono (Nat.le_trans hle2 hle3) (hbd1 c h)
        | inr h => exact clauseBounded_mono hle3 (hbd2 c h)
      | inr h => exact hbd3 c h
    · intro s0 s1 v offset hlt hag hcnf hvact
      rw [evalCNF_append, evalCNF_append, Bool.and_eq_true, Bool.and_eq_true] at hcnf
      cases offset with
      | zero =>
        simp only [Nat.add_zero] at hvact
        have hng : evalClause v [⟨av, false⟩] = false := by
          simp [evalClause, evalLit, av, hvact]
        have hg1 := hsnd1 s0 s1 v hag hcnf.1.1 hng
        rw [evalNnfAt_toNNF] at hg1
        simp only [evalBExprAt, beq_self_eq_true, ite_true, Bool.false_eq_true, ite_false] at hg1
        have he1 := hsnd2 s0 s1 v hag hcnf.1.2 hng
        rw [evalNnfAt_toNNF] at he1
        simp only [evalBExprAt, beq_self_eq_true, ite_true, Bool.false_eq_true, ite_false] at he1
        obtain ⟨heff, hfr⟩ := (evalBExpr_actionEffectWithFrame numVars a s0 s1).mp he1
        exact ⟨hg1, heff, hfr⟩
      | succ k =>
        have hlt' : k < rest.length := Nat.lt_of_succ_lt_succ hlt
        have hvact' : v (actBase + (idx + 1) + k) = true := by
          have : actBase + (idx + 1) + k = actBase + idx + (k + 1) := by omega
          rw [this]; exact hvact
        exact hsnd3 s0 s1 v k hlt' hag hcnf.2 hvact'
    · intro s0 s1 v0 hag hacts
      have harg1 : evalClause v0 [⟨av, false⟩] = true ∨
          evalNnfAt s0 s1 0 (toNNF a.guard false) = true := by
        cases hv0 : v0 av with
        | false =>
          left; simp [evalClause, evalLit, hv0]
        | true =>
          right
          have hstep := hacts 0 (Nat.zero_lt_succ _) (by simpa [av] using hv0)
          rw [evalNnfAt_toNNF]
          simpa [evalBExprAt] using hstep.1
      obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 v0 hag harg1
      have hag1 : AgreesState numVars s0 s1 v1 := agreesState_of_prefix hnext hag hpre1
      have hav1 : v1 av = v0 av := hpre1 av havLt
      have harg2 : evalClause v1 [⟨av, false⟩] = true ∨
          evalNnfAt s0 s1 0 (toNNF (actionEffectWithFrame numVars a) false) = true := by
        cases hv0 : v0 av with
        | false =>
          left; simp [evalClause, evalLit, hav1, hv0]
        | true =>
          right
          have hstep := hacts 0 (Nat.zero_lt_succ _) (by simpa [av] using hv0)
          rw [evalNnfAt_toNNF]
          simp only [evalBExprAt, beq_self_eq_true, ite_true, Bool.false_eq_true, ite_false]
          exact (evalBExpr_actionEffectWithFrame numVars a s0 s1).mpr ⟨hstep.2.1, hstep.2.2⟩
      obtain ⟨v2, hpre2, hcnf2⟩ := hcmp2 s0 s1 v1 hag1 harg2
      have hpre12 : ∀ x < st.nextId, v2 x = v0 x := fun x hx => by
        rw [hpre2 x (Nat.lt_of_lt_of_le hx hle1), hpre1 x hx]
      have hag2 : AgreesState numVars s0 s1 v2 := agreesState_of_prefix hnext hag hpre12
      have hacts2 : ∀ (k : Nat) (hlt : k < rest.length),
          v2 (actBase + (idx + 1) + k) = true → (rest[k]'hlt).StepSem numVars s0 s1 := by
        intro k hlt hv2
        have hlt_id : actBase + (idx + 1) + k < st.nextId := by
          simp only [List.length_cons] at hactB; omega
        rw [hpre12 _ hlt_id] at hv2
        have hidx : actBase + idx + (k + 1) = actBase + (idx + 1) + k := by omega
        exact hacts (k + 1) (Nat.succ_lt_succ hlt) (by rw [hidx]; exact hv2)
      obtain ⟨v3, hpre3, hcnf3⟩ := hcmp3 s0 s1 v2 hag2 hacts2
      refine ⟨v3, fun x hx => by rw [hpre3 x (Nat.lt_of_lt_of_le hx hle12), hpre12 x hx], ?_⟩
      rw [evalCNF_append, evalCNF_append, Bool.and_eq_true, Bool.and_eq_true]
      exact ⟨⟨by rw [evalCNF_congr hbd1 (fun x hx => hpre3 x (Nat.lt_of_lt_of_le hx hle2)),
                     evalCNF_congr hbd1 hpre2]; exact hcnf1,
              by rw [evalCNF_congr hbd2 hpre3]; exact hcnf2⟩,
             hcnf3⟩

/-- Exact mirror of `cnf.rs::build_safety(spec, 1, true, false)` for a single `forbid`. -/
def compileStep1State (spec : FragSpec) : EmitterState :=
  let n := spec.numVars
  let m := spec.actions.length
  let actBase := 2 * n + 1
  let st0 : EmitterState := { nextId := actBase + m, clauses := [] }
  let st1 := emitTopList n 0 spec.inits st0
  let st2 := emitTopList n 0 spec.assumes st1
  let st3 := emitTopList n 1 spec.assumes st2
  let st4 : EmitterState :=
    { st3 with clauses := st3.clauses ++ oneHotClauses (actionVarIds actBase m) }
  let st5 := emitActions n actBase 0 spec.actions st4
  let bv := st5.nextId
  let st6 : EmitterState := { st5 with nextId := bv + 1 }
  let st7 := emitImplies n 1 [⟨bv, false⟩] (toNNF spec.forbid false) st6
  { st7 with clauses := st7.clauses ++ [[⟨bv, true⟩]] }

def compileStep1 (spec : FragSpec) : CNF :=
  (compileStep1State spec).clauses

def compileStep1NumVars (spec : FragSpec) : Nat :=
  (compileStep1State spec).nextId - 1

/-- Exact mirror of `cnf.rs::sanity_cnf(spec)` (`steps = 0`, `include_init = true`). -/
def compileSanityState (spec : FragSpec) : EmitterState :=
  let n := spec.numVars
  let st0 : EmitterState := { nextId := n + 1, clauses := [] }
  let st1 := emitTopList n 0 spec.inits st0
  emitTopList n 0 spec.assumes st1

def compileSanity (spec : FragSpec) : CNF :=
  (compileSanityState spec).clauses

/-- Exact mirror of `cnf.rs::build_safety(spec, 0, true, false)` for a single `forbid`. -/
def compileStep0State (spec : FragSpec) : EmitterState :=
  let n := spec.numVars
  let st0 := compileSanityState spec
  let bv := st0.nextId
  let st1 : EmitterState := { st0 with nextId := bv + 1 }
  let st2 := emitImplies n 0 [⟨bv, false⟩] (toNNF spec.forbid false) st1
  { st2 with clauses := st2.clauses ++ [[⟨bv, true⟩]] }

def compileStep0 (spec : FragSpec) : CNF :=
  (compileStep0State spec).clauses

/-! ## 8. Main Semantics Preservation Theorems (Both Directions!) -/

/-- **Main Theorem (1-step safety violation, BOTH directions):**
    For every well-formed minimal declarative DSFL spec `spec` and every concrete
    state pair `(s0, s1)`, `(s0, s1)` violates the 1-step safety property under the
    fragment semantics **if and only if** fixing the state variables `1 .. 2*numVars`
    to `(s0, s1)` yields a satisfying assignment to all auxiliary CNF variables
    (action selectors and Tseitin variables) of `compileStep1 spec`. -/
theorem compileStep1_sem_iff (spec : FragSpec) (hwf : spec.WF) (s0 s1 : State) :
    spec.Step1Violation s0 s1 ↔
      ∃ v : Valuation,
        AgreesState spec.numVars s0 s1 v ∧
        evalCNF v (compileStep1 spec) = true := by
  obtain ⟨hne, hinits, hassumes, hacts, hforbid⟩ := hwf
  let n := spec.numVars
  let m := spec.actions.length
  let actBase := 2 * n + 1
  let st0 : EmitterState := { nextId := actBase + m, clauses := [] }
  have hst0Next : 2 * n + 1 ≤ st0.nextId := by dsimp [st0, actBase]; omega

  have hInit := emitTopList_spec n 0 spec.inits st0 hst0Next
    (fun e he => ⟨(hinits e he).1, Or.inl rfl⟩)
  let st1 := emitTopList n 0 spec.inits st0
  obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := hInit

  have hAss0 := emitTopList_spec n 0 spec.assumes st1 (Nat.le_trans hst0Next hle1)
    (fun e he => ⟨(hassumes e he).1, Or.inl rfl⟩)
  let st2 := emitTopList n 0 spec.assumes st1
  obtain ⟨hle2, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := hAss0

  have hAss1 := emitTopList_spec n 1 spec.assumes st2
    (Nat.le_trans hst0Next (Nat.le_trans hle1 hle2))
    (fun e he => ⟨(hassumes e he).1, Or.inr ⟨rfl, (hassumes e he).2⟩⟩)
  let st3 := emitTopList n 1 spec.assumes st2
  obtain ⟨hle3, em3, hcl3, hbd3, hsnd3, hcmp3⟩ := hAss1

  have hle03 : st0.nextId ≤ st3.nextId := Nat.le_trans hle1 (Nat.le_trans hle2 hle3)
  let oh := oneHotClauses (actionVarIds actBase m)
  let st4 : EmitterState := { st3 with clauses := st3.clauses ++ oh }
  have hactBaseM : actBase + m ≤ st3.nextId := hle03

  have hAct := emitActions_spec n actBase 0 spec.actions st4
    (Nat.le_trans hst0Next hle03)
    (by simpa [st4, m] using hactBaseM)
    hacts
  let st5 := emitActions n actBase 0 spec.actions st4
  obtain ⟨hle5, em5, hcl5, hbd5, hsnd5, hcmp5⟩ := hAct

  let bv := st5.nextId
  let st6 : EmitterState := { st5 with nextId := bv + 1 }
  have hst5Next : 2 * n + 1 ≤ st5.nextId := Nat.le_trans hst0Next (Nat.le_trans hle03 hle5)
  have hForb := emitImplies_spec n 1 [⟨bv, false⟩] (toNNF spec.forbid false) st6
    (Nat.le_trans hst5Next (Nat.le_succ _))
    (fun l hl => by rw [List.mem_singleton.mp hl]; simp [st6, bv])
    (toNNF_validAt ⟨hforbid.1, Or.inr ⟨rfl, hforbid.2⟩⟩ false)
  let st7 := emitImplies n 1 [⟨bv, false⟩] (toNNF spec.forbid false) st6
  obtain ⟨hle7, em7, hcl7, hbd7, hsnd7, hcmp7⟩ := hForb

  have hfinalClauses :
      compileStep1 spec = em1 ++ em2 ++ em3 ++ oh ++ em5 ++ em7 ++ [[⟨bv, true⟩]] := by
    unfold compileStep1 compileStep1State
    change st7.clauses ++ [[⟨bv, true⟩]] = _
    rw [hcl7]
    dsimp [st6]
    rw [hcl5]
    dsimp [st4]
    rw [hcl3, hcl2, hcl1]
    simp [st0, List.append_assoc]

  constructor
  · -- Forward direction: Step1Violation s0 s1 -> ∃ v, AgreesState ∧ evalCNF = true
    intro ⟨⟨hinitSem, hass0Sem⟩, hass1Sem, ⟨a, hamem, hstep⟩, hforbSem⟩
    obtain ⟨ai, haiLt, rfl⟩ := List.getElem_of_mem hamem
    -- Build base valuation fixing state variables (1..2n) and action selectors (2n+1..2n+m)
    let v0 : Valuation := fun x =>
      if x ≤ n then s0 (x - 1)
      else if x ≤ 2 * n then s1 (x - n - 1)
      else decide (x = actBase + ai)
    have hag0 : AgreesState n s0 s1 v0 := by
      intro i hi
      have hle1n : i + 1 ≤ n := hi
      have hgt1n : ¬ (n + i + 1 ≤ n) := Nat.not_le.mpr (Nat.lt_add_of_pos_right (Nat.succ_pos i))
      have hle2n : n + i + 1 ≤ 2 * n := by dsimp [n] at hi ⊢; omega
      have hsub : n + i + 1 - n - 1 = i := by dsimp [n]; omega
      exact ⟨by simp [v0, hle1n], by simp [v0, hgt1n, hle2n, hsub]⟩
    have hinitAll : spec.inits.all (evalBExprAt s0 s1 0) = true := by
      apply List.all_eq_true.mpr
      intro e he
      have := List.all_eq_true.mp hinitSem e he
      simp only [evalBExprAt, beq_self_eq_true, ite_true]
      rw [evalBExpr_noNext_irrel (hinits e he).2 s0 s1 s0]
      exact this
    have hass0All : spec.assumes.all (evalBExprAt s0 s1 0) = true := by
      apply List.all_eq_true.mpr
      intro e he
      have := List.all_eq_true.mp hass0Sem e he
      simp only [evalBExprAt, beq_self_eq_true, ite_true]
      rw [evalBExpr_noNext_irrel (hassumes e he).2 s0 s1 s0]
      exact this
    have hass1All : spec.assumes.all (evalBExprAt s0 s1 1) = true := by
      apply List.all_eq_true.mpr
      intro e he
      have := List.all_eq_true.mp hass1Sem e he
      simpa [evalBExprAt] using this
    obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 s1 v0 hag0 hinitAll
    have hag1 : AgreesState n s0 s1 v1 := agreesState_of_prefix hst0Next hag0 hpre1
    obtain ⟨v2, hpre2, hcnf2⟩ := hcmp2 s0 s1 v1 hag1 hass0All
    have hag2 : AgreesState n s0 s1 v2 :=
      agreesState_of_prefix (Nat.le_trans hst0Next hle1) hag1 hpre2
    obtain ⟨v3, hpre3, hcnf3⟩ := hcmp3 s0 s1 v2 hag2 hass1All
    have hpre03 : ∀ x < st0.nextId, v3 x = v0 x := fun x hx => by
      rw [hpre3 x (Nat.lt_of_lt_of_le hx (Nat.le_trans hle1 hle2)),
          hpre2 x (Nat.lt_of_lt_of_le hx hle1),
          hpre1 x hx]
    have hag3 : AgreesState n s0 s1 v3 := agreesState_of_prefix hst0Next hag0 hpre03
    have hacts3 : ∀ (offset : Nat) (hlt : offset < spec.actions.length),
        v3 (actBase + 0 + offset) = true → (spec.actions[offset]'hlt).StepSem n s0 s1 := by
      intro offset hlt hv3
      have hlt0 : actBase + 0 + offset < st0.nextId := by dsimp [st0, m]; omega
      rw [hpre03 _ hlt0] at hv3
      have hgt2n : ¬ (actBase + 0 + offset ≤ n) ∧ ¬ (actBase + 0 + offset ≤ 2 * n) := by
        dsimp [actBase]; omega
      simp only [v0, hgt2n.1, hgt2n.2, ite_false, decide_eq_true_eq] at hv3
      have hoff : offset = ai := by
        rw [Nat.add_zero] at hv3
        exact Nat.add_left_cancel hv3
      subst hoff
      exact hstep
    obtain ⟨v5, hpre5, hcnf5⟩ := hcmp5 s0 s1 v3 hag3 hacts3
    let v6 := updateVal v5 bv true
    have hpre6 : ∀ x < bv, v6 x = v5 x := fun x hx => updateVal_ne v5 bv x true (Nat.ne_of_lt hx)
    have hag6 : AgreesState n s0 s1 v6 :=
      agreesState_of_prefix hst5Next
        (agreesState_of_prefix (Nat.le_trans hst0Next hle03) hag3 hpre5) hpre6
    have hforbArg : evalClause v6 [⟨bv, false⟩] = true ∨
        evalNnfAt s0 s1 1 (toNNF spec.forbid false) = true := by
      right
      rw [evalNnfAt_toNNF]
      simpa [evalBExprAt] using hforbSem
    obtain ⟨v7, hpre7, hcnf7⟩ := hcmp7 s0 s1 v6 hag6 hforbArg
    have hpre57 : ∀ x < st5.nextId, v7 x = v5 x := fun x hx => by
      rw [hpre7 x (Nat.lt_succ_of_lt hx), hpre6 x hx]
    have hpre37 : ∀ x < st3.nextId, v7 x = v3 x := fun x hx => by
      rw [hpre57 x (Nat.lt_of_lt_of_le hx hle5), hpre5 x hx]
    have hpre27 : ∀ x < st2.nextId, v7 x = v2 x := fun x hx => by
      rw [hpre37 x (Nat.lt_of_lt_of_le hx hle3), hpre3 x hx]
    have hpre17 : ∀ x < st1.nextId, v7 x = v1 x := fun x hx => by
      rw [hpre27 x (Nat.lt_of_lt_of_le hx hle2), hpre2 x hx]
    have hpre07 : ∀ x < st0.nextId, v7 x = v0 x := fun x hx => by
      rw [hpre17 x (Nat.lt_of_lt_of_le hx hle1), hpre1 x hx]
    have hag7 : AgreesState n s0 s1 v7 := agreesState_of_prefix hst0Next hag0 hpre07
    have hohEval : evalCNF v7 oh = true := by
      apply oneHotClauses_eval_of_chosen v7 (actionVarIds actBase m) (actBase + ai)
        (actionVarIds_nodup actBase m)
        (List.mem_map.mpr ⟨ai, List.mem_range.mpr haiLt, rfl⟩)
      · rw [hpre07 (actBase + ai) (Nat.add_lt_add_left haiLt actBase)]
        have hgt2n : ¬ (actBase + ai ≤ n) ∧ ¬ (actBase + ai ≤ 2 * n) := by
          dsimp [actBase]; omega
        simp [v0, hgt2n.1, hgt2n.2]
      · intro x hx hvx
        obtain ⟨aj, haj, rfl⟩ := List.mem_map.mp hx
        have hajLt : aj < m := List.mem_range.mp haj
        rw [hpre07 (actBase + aj) (Nat.add_lt_add_left hajLt actBase)] at hvx
        have hgt2n : ¬ (actBase + aj ≤ n) ∧ ¬ (actBase + aj ≤ 2 * n) := by
          dsimp [actBase]; omega
        simp only [v0, hgt2n.1, hgt2n.2, ite_false, decide_eq_true_eq] at hvx
        exact hvx
    have hbv7 : v7 bv = true := by
      rw [hpre7 bv (Nat.lt_succ_self bv)]
      simp [v6, updateVal_self]
    refine ⟨v7, hag7, ?_⟩
    rw [hfinalClauses]
    simp only [evalCNF_append, Bool.and_eq_true]
    refine ⟨⟨⟨⟨⟨⟨?_, ?_⟩, ?_⟩, hohEval⟩, ?_⟩, hcnf7⟩, ?_⟩
    · rw [evalCNF_congr hbd1 hpre17]; exact hcnf1
    · rw [evalCNF_congr hbd2 hpre27]; exact hcnf2
    · rw [evalCNF_congr hbd3 hpre37]; exact hcnf3
    · rw [evalCNF_congr hbd5 hpre57]; exact hcnf5
    · simp [evalCNF, evalClause, evalLit, hbv7]

  · -- Backward direction: (∃ v, AgreesState ∧ evalCNF = true) -> Step1Violation s0 s1
    intro ⟨v, hag, hcnf⟩
    rw [hfinalClauses] at hcnf
    simp only [evalCNF_append, Bool.and_eq_true] at hcnf
    obtain ⟨⟨⟨⟨⟨⟨hc1, hc2⟩, hc3⟩, hcoh⟩, hc5⟩, hc7⟩, hcbv⟩ := hcnf
    have hinitAll := hsnd1 s0 s1 v hag hc1
    have hass0All := hsnd2 s0 s1 v hag hc2
    have hass1All := hsnd3 s0 s1 v hag hc3
    -- Extract the fired action from the at-least-one clause of `oneHotClauses`
    simp only [oh, oneHotClauses, evalCNF, List.all_cons, Bool.and_eq_true] at hcoh
    obtain ⟨l, hlmem, hleval⟩ := List.any_eq_true.mp hcoh.1
    obtain ⟨x, hxmem, rfl⟩ := List.mem_map.mp hlmem
    obtain ⟨ai, haiMem, rfl⟩ := List.mem_map.mp hxmem
    have haiLt : ai < m := List.mem_range.mp haiMem
    simp only [evalLit, beq_true] at hleval
    have hstep := hsnd5 s0 s1 v ai haiLt hag hc5 (by simpa using hleval)
    -- Extract `forbid` from `[⟨bv, true⟩]` and `em7`
    simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause,
      List.any_cons, List.any_nil, Bool.or_false, evalLit, beq_true] at hcbv
    have hngbv : evalClause v [⟨bv, false⟩] = false := by simp [evalClause, evalLit, hcbv]
    have hforbEv := hsnd7 s0 s1 v hag hc7 hngbv
    rw [evalNnfAt_toNNF] at hforbEv
    simp only [evalBExprAt, beq_iff_eq, Nat.one_ne_zero, ite_false, Bool.false_eq_true] at hforbEv
    refine ⟨⟨?_, ?_⟩, ?_, ⟨spec.actions[ai]'haiLt, List.getElem_mem haiLt, hstep⟩, hforbEv⟩
    · apply List.all_eq_true.mpr
      intro e he
      have h := List.all_eq_true.mp hinitAll e he
      simp only [evalBExprAt, beq_self_eq_true, ite_true] at h
      rw [← evalBExpr_noNext_irrel (hinits e he).2 s0 s1 s0]
      exact h
    · apply List.all_eq_true.mpr
      intro e he
      have h := List.all_eq_true.mp hass0All e he
      simp only [evalBExprAt, beq_self_eq_true, ite_true] at h
      rw [← evalBExpr_noNext_irrel (hassumes e he).2 s0 s1 s0]
      exact h
    · apply List.all_eq_true.mpr
      intro e he
      have h := List.all_eq_true.mp hass1All e he
      simpa [evalBExprAt] using h

/-- Decode concrete state `t ∈ {0, 1}` from a CNF valuation (`CompiledCnf::decode_state`). -/
def decodeState (n t : Nat) (v : Valuation) : State :=
  fun i => v (t * n + i + 1)

theorem agreesState_decode (n : Nat) (v : Valuation) :
    AgreesState n (decodeState n 0 v) (decodeState n 1 v) v := by
  intro i _
  simp [decodeState]

/-- **Bridge to `XiryuSoundness.verifyImpl_sound` / `xiryu_kernel_sound`:**
    If `compileStep1 spec` is UNSAT (e.g. certified by an accepted DRAT proof),
    then NO concrete state pair `(s0, s1)` violates the 1-step safety property. -/
theorem compileStep1_unsat_implies_safe (spec : FragSpec) (hwf : spec.WF)
    (hunsat : ∀ v : Valuation, evalCNF v (compileStep1 spec) = false) :
    ∀ s0 s1 : State, ¬ spec.Step1Violation s0 s1 := by
  intro s0 s1 hviol
  obtain ⟨v, _, hsat⟩ := (compileStep1_sem_iff spec hwf s0 s1).mp hviol
  rw [hunsat v] at hsat
  cases hsat

/-- **Counterexample soundness:**
    Any satisfying valuation `v` of `compileStep1 spec` decodes to a concrete
    state pair `(s0, s1)` satisfying `spec.Step1Violation s0 s1`. -/
theorem compileStep1_sat_implies_violation (spec : FragSpec) (hwf : spec.WF)
    (v : Valuation) (hsat : evalCNF v (compileStep1 spec) = true) :
    spec.Step1Violation (decodeState spec.numVars 0 v) (decodeState spec.numVars 1 v) :=
  (compileStep1_sem_iff spec hwf _ _).mpr ⟨v, agreesState_decode spec.numVars v, hsat⟩

/-! ### 0-step Equivalence (shifted auxiliary IDs `nextId ≥ 2 * n + 1` on `NoNext` formulas) -/

/-- For `NoNext` formulas at step `t = 0`, we reuse `emitTopList_spec` with
    `2 * n + 1 ≤ st.nextId` and `AgreesState n s0 s0 v` (layer 1 is unused when `NoNext` holds). -/
theorem emitTopList_step0_noNext_iff (n : Nat) (es : List BExpr) (st : EmitterState)
    (hnext : 2 * n + 1 ≤ st.nextId)
    (hv : ∀ e ∈ es, e.InBounds n ∧ e.NoNext) :
    st.nextId ≤ (emitTopList n 0 es st).nextId ∧
    ∃ emitted : CNF,
      (emitTopList n 0 es st).clauses = st.clauses ++ emitted ∧
      CNFBounded (emitTopList n 0 es st).nextId emitted ∧
      (∀ (s0 : State) (v : Valuation),
        AgreesState n s0 s0 v →
        evalCNF v emitted = true →
        es.all (evalBExpr s0 s0) = true) ∧
      (∀ (s0 : State) (v0 : Valuation),
        AgreesState n s0 s0 v0 →
        es.all (evalBExpr s0 s0) = true →
        ∃ v1 : Valuation,
          (∀ x < st.nextId, v1 x = v0 x) ∧
          evalCNF v1 emitted = true) := by
  have h := emitTopList_spec n 0 es st hnext (fun e he => ⟨(hv e he).1, Or.inl rfl⟩)
  obtain ⟨hle, em, hcl, hbd, hsnd, hcmp⟩ := h
  refine ⟨hle, em, hcl, hbd, ?_, ?_⟩
  · intro s0 v hag hcnf
    have := hsnd s0 s0 v hag hcnf
    simpa [evalBExprAt] using this
  · intro s0 v0 hag hall
    exact hcmp s0 s0 v0 hag (by simpa [evalBExprAt] using hall)

/-- Variant of `compileStep0` starting auxiliary IDs at `2 * n + 1` (same semantics, reuses
    `AgreesState` directly; note `cnf.rs::build_safety(spec, 0, true, false)` starts at `n + 1`,
    which is equivalent because no step-1 state variables are ever referenced when `k = 0`). -/
def compileStep0Shifted (spec : FragSpec) : CNF :=
  let n := spec.numVars
  let st0 : EmitterState := { nextId := 2 * n + 1, clauses := [] }
  let st1 := emitTopList n 0 spec.inits st0
  let st2 := emitTopList n 0 spec.assumes st1
  let bv := st2.nextId
  let st3 : EmitterState := { st2 with nextId := bv + 1 }
  let st4 := emitImplies n 0 [⟨bv, false⟩] (toNNF spec.forbid false) st3
  st4.clauses ++ [[⟨bv, true⟩]]

theorem compileStep0Shifted_sem_iff (spec : FragSpec) (hwf : spec.WF) (s0 : State) :
    spec.Step0Violation s0 ↔
      ∃ v : Valuation,
        AgreesState spec.numVars s0 s0 v ∧
        evalCNF v (compileStep0Shifted spec) = true := by
  obtain ⟨_, hinits, hassumes, _, hforbid⟩ := hwf
  let n := spec.numVars
  let st0 : EmitterState := { nextId := 2 * n + 1, clauses := [] }
  have hInit := emitTopList_step0_noNext_iff n spec.inits st0 (Nat.le_refl _) hinits
  let st1 := emitTopList n 0 spec.inits st0
  obtain ⟨hle1, em1, hcl1, hbd1, hsnd1, hcmp1⟩ := hInit
  have hAss := emitTopList_step0_noNext_iff n spec.assumes st1 hle1 hassumes
  let st2 := emitTopList n 0 spec.assumes st1
  obtain ⟨hle2, em2, hcl2, hbd2, hsnd2, hcmp2⟩ := hAss
  let bv := st2.nextId
  let st3 : EmitterState := { st2 with nextId := bv + 1 }
  have hst2Next : 2 * n + 1 ≤ st2.nextId := Nat.le_trans hle1 hle2
  have hForb := emitImplies_spec n 0 [⟨bv, false⟩] (toNNF spec.forbid false) st3
    (Nat.le_trans hst2Next (Nat.le_succ _))
    (fun l hl => by rw [List.mem_singleton.mp hl]; simp [st3, bv])
    (toNNF_validAt ⟨hforbid.1, Or.inl rfl⟩ false)
  let st4 := emitImplies n 0 [⟨bv, false⟩] (toNNF spec.forbid false) st3
  obtain ⟨hle4, em4, hcl4, hbd4, hsnd4, hcmp4⟩ := hForb
  have hclAll : compileStep0Shifted spec = em1 ++ em2 ++ em4 ++ [[⟨bv, true⟩]] := by
    unfold compileStep0Shifted
    change st4.clauses ++ [[⟨bv, true⟩]] = _
    rw [hcl4]; dsimp [st3]; rw [hcl2, hcl1]; simp [st0, List.append_assoc]
  constructor
  · intro ⟨⟨hinitSem, hassSem⟩, hforbSem⟩
    let v0 : Valuation := fun x =>
      if x ≤ n then s0 (x - 1) else s0 (x - n - 1)
    have hag0 : AgreesState n s0 s0 v0 := by
      intro i hi
      have hle1n : i + 1 ≤ n := hi
      have hgt1n : ¬ (n + i + 1 ≤ n) := Nat.not_le.mpr (Nat.lt_add_of_pos_right (Nat.succ_pos i))
      have hsub : n + i + 1 - n - 1 = i := by dsimp [n]; omega
      exact ⟨by simp [v0, hle1n], by simp [v0, hgt1n, hsub]⟩
    obtain ⟨v1, hpre1, hcnf1⟩ := hcmp1 s0 v0 hag0 hinitSem
    have hag1 : AgreesState n s0 s0 v1 := agreesState_of_prefix (Nat.le_refl _) hag0 hpre1
    obtain ⟨v2, hpre2, hcnf2⟩ := hcmp2 s0 v1 hag1 hassSem
    let v3 := updateVal v2 bv true
    have hpre3 : ∀ x < bv, v3 x = v2 x := fun x hx => updateVal_ne v2 bv x true (Nat.ne_of_lt hx)
    have hag3 : AgreesState n s0 s0 v3 :=
      agreesState_of_prefix hst2Next
        (agreesState_of_prefix hle1 hag1 hpre2) hpre3
    have harg : evalClause v3 [⟨bv, false⟩] = true ∨
        evalNnfAt s0 s0 0 (toNNF spec.forbid false) = true := by
      right; rw [evalNnfAt_toNNF]; simpa [evalBExprAt] using hforbSem
    obtain ⟨v4, hpre4, hcnf4⟩ := hcmp4 s0 s0 v3 hag3 harg
    have hpre24 : ∀ x < st2.nextId, v4 x = v2 x := fun x hx => by
      rw [hpre4 x (Nat.lt_succ_of_lt hx), hpre3 x hx]
    have hpre14 : ∀ x < st1.nextId, v4 x = v1 x := fun x hx => by
      rw [hpre24 x (Nat.lt_of_lt_of_le hx hle2), hpre2 x hx]
    have hpre04 : ∀ x < st0.nextId, v4 x = v0 x := fun x hx => by
      rw [hpre14 x (Nat.lt_of_lt_of_le hx hle1), hpre1 x hx]
    have hbv4 : v4 bv = true := by
      rw [hpre4 bv (Nat.lt_succ_self bv)]
      simp [v3, updateVal_self]
    refine ⟨v4, agreesState_of_prefix (Nat.le_refl _) hag0 hpre04, ?_⟩
    rw [hclAll]
    simp only [evalCNF_append, Bool.and_eq_true]
    exact ⟨⟨⟨by rw [evalCNF_congr hbd1 hpre14]; exact hcnf1,
             by rw [evalCNF_congr hbd2 hpre24]; exact hcnf2⟩,
            hcnf4⟩,
           by simp [evalCNF, evalClause, evalLit, hbv4]⟩
  · intro ⟨v, hag, hcnf⟩
    rw [hclAll] at hcnf
    simp only [evalCNF_append, Bool.and_eq_true] at hcnf
    obtain ⟨⟨⟨hc1, hc2⟩, hc4⟩, hcbv⟩ := hcnf
    simp only [evalCNF, List.all_cons, List.all_nil, Bool.and_true, evalClause,
      List.any_cons, List.any_nil, Bool.or_false, evalLit, beq_true] at hcbv
    have hforbEv := hsnd4 s0 s0 v hag hc4 (by simp [evalClause, evalLit, hcbv])
    rw [evalNnfAt_toNNF] at hforbEv
    simp only [evalBExprAt, beq_self_eq_true, ite_true, Bool.false_eq_true, ite_false] at hforbEv
    exact ⟨⟨hsnd1 s0 v hag hc1, hsnd2 s0 v hag hc2⟩, hforbEv⟩

/-! ## 8b. Exact `.xry` Parser Negation Folding (`xry_parser.rs::neg_raw`) -/

/-- Models `xry_parser.rs::neg_raw`: when `xiryu-decl-xry` prints a `BoolExpr` to `.xry`
    and `xry_parser.rs` parses it back into `BoolAst`, `not true`/`not false`/`not lit`/`not (not e)`
    are folded immediately. -/
def foldNot : BExpr → BExpr
  | .const b => .const b
  | .lit pos isNext idx => .lit pos isNext idx
  | .not sub =>
    match foldNot sub with
    | .const b => .const (!b)
    | .lit pos isNext idx => .lit (!pos) isNext idx
    | .not inner => inner
    | other => .not other
  | .and es => .and (es.map foldNot)
  | .or es => .or (es.map foldNot)
  | .imp a b => .imp (foldNot a) (foldNot b)
  | .iff a b => .iff (foldNot a) (foldNot b)

theorem evalBExpr_foldNot (s0 s1 : State) : ∀ e : BExpr,
    evalBExpr s0 s1 (foldNot e) = evalBExpr s0 s1 e
  | .const _ => by simp [foldNot]
  | .lit _ _ _ => by simp [foldNot]
  | .not sub => by
    have ih := evalBExpr_foldNot s0 s1 sub
    simp only [foldNot, evalBExpr]
    rw [← ih]
    cases foldNot sub with
    | const b => simp [evalBExpr]
    | lit pos isNext idx => cases pos <;> cases isNext <;> simp [evalBExpr]
    | not inner => simp [evalBExpr]
    | and es => simp [evalBExpr]
    | or es => simp [evalBExpr]
    | imp a b => simp [evalBExpr]
    | iff a b => simp [evalBExpr]
  | .and es => by
    simp only [foldNot, evalBExpr, List.all_map]
    exact evalBExpr_all_congr es (fun x _ => evalBExpr_foldNot s0 s1 x)
  | .or es => by
    simp only [foldNot, evalBExpr, List.any_map]
    exact evalBExpr_any_congr es (fun x _ => evalBExpr_foldNot s0 s1 x)
  | .imp a b => by
    simp only [foldNot, evalBExpr, evalBExpr_foldNot s0 s1 a, evalBExpr_foldNot s0 s1 b]
  | .iff a b => by
    simp only [foldNot, evalBExpr, evalBExpr_foldNot s0 s1 a, evalBExpr_foldNot s0 s1 b]
where
  evalBExpr_all_congr : ∀ (es : List BExpr)
      (_ : ∀ x ∈ es, evalBExpr s0 s1 (foldNot x) = evalBExpr s0 s1 x),
      es.all (fun x => evalBExpr s0 s1 (foldNot x)) = es.all (evalBExpr s0 s1)
    | [], _ => rfl
    | x :: xs, h => by
      simp only [List.all_cons, h x List.mem_cons_self,
        evalBExpr_all_congr xs (fun y hy => h y (List.mem_cons_of_mem x hy))]
  evalBExpr_any_congr : ∀ (es : List BExpr)
      (_ : ∀ x ∈ es, evalBExpr s0 s1 (foldNot x) = evalBExpr s0 s1 x),
      es.any (fun x => evalBExpr s0 s1 (foldNot x)) = es.any (evalBExpr s0 s1)
    | [], _ => rfl
    | x :: xs, h => by
      simp only [List.any_cons, h x List.mem_cons_self,
        evalBExpr_any_congr xs (fun y hy => h y (List.mem_cons_of_mem x hy))]

theorem foldNot_inBounds {n : Nat} : ∀ {e : BExpr}, e.InBounds n → (foldNot e).InBounds n
  | .const _, _ => by simp [foldNot]
  | .lit _ _ _, h => by simpa [foldNot] using h
  | .not sub, h => by
    simp only [BExpr.InBounds] at h
    have ih := foldNot_inBounds (e := sub) h
    simp only [foldNot]
    cases hsub : foldNot sub with
    | const _ => simp
    | lit _ _ _ => rw [hsub] at ih; simpa using ih
    | not inner => rw [hsub] at ih; simpa using ih
    | and es => rw [hsub] at ih; simpa using ih
    | or es => rw [hsub] at ih; simpa using ih
    | imp a b => rw [hsub] at ih; simpa using ih
    | iff a b => rw [hsub] at ih; simpa using ih
  | .and es, h => by
    simp only [BExpr.InBounds] at h
    simp only [foldNot, BExpr.InBounds, List.mem_map]
    intro y hy
    obtain ⟨x, hx, rfl⟩ := hy
    exact foldNot_inBounds (h x hx)
  | .or es, h => by
    simp only [BExpr.InBounds] at h
    simp only [foldNot, BExpr.InBounds, List.mem_map]
    intro y hy
    obtain ⟨x, hx, rfl⟩ := hy
    exact foldNot_inBounds (h x hx)
  | .imp a b, h => by
    simp only [BExpr.InBounds] at h
    simp only [foldNot, BExpr.InBounds]
    exact ⟨foldNot_inBounds h.1, foldNot_inBounds h.2⟩
  | .iff a b, h => by
    simp only [BExpr.InBounds] at h
    simp only [foldNot, BExpr.InBounds]
    exact ⟨foldNot_inBounds h.1, foldNot_inBounds h.2⟩

theorem foldNot_noNext : ∀ {e : BExpr}, e.NoNext → (foldNot e).NoNext
  | .const _, _ => by simp [foldNot]
  | .lit _ _ _, h => by simpa [foldNot] using h
  | .not sub, h => by
    simp only [BExpr.NoNext] at h
    have ih := foldNot_noNext (e := sub) h
    simp only [foldNot]
    cases hsub : foldNot sub with
    | const _ => simp
    | lit _ _ _ => rw [hsub] at ih; simpa using ih
    | not inner => rw [hsub] at ih; simpa using ih
    | and es => rw [hsub] at ih; simpa using ih
    | or es => rw [hsub] at ih; simpa using ih
    | imp a b => rw [hsub] at ih; simpa using ih
    | iff a b => rw [hsub] at ih; simpa using ih
  | .and es, h => by
    simp only [BExpr.NoNext] at h
    simp only [foldNot, BExpr.NoNext, List.mem_map]
    intro y hy
    obtain ⟨x, hx, rfl⟩ := hy
    exact foldNot_noNext (h x hx)
  | .or es, h => by
    simp only [BExpr.NoNext] at h
    simp only [foldNot, BExpr.NoNext, List.mem_map]
    intro y hy
    obtain ⟨x, hx, rfl⟩ := hy
    exact foldNot_noNext (h x hx)
  | .imp a b, h => by
    simp only [BExpr.NoNext] at h
    simp only [foldNot, BExpr.NoNext]
    exact ⟨foldNot_noNext h.1, foldNot_noNext h.2⟩
  | .iff a b, h => by
    simp only [BExpr.NoNext] at h
    simp only [foldNot, BExpr.NoNext]
    exact ⟨foldNot_noNext h.1, foldNot_noNext h.2⟩

def xryNormalizeAction (a : Action) : Action :=
  { guard := foldNot a.guard, effect := foldNot a.effect, modified := a.modified }

def xryNormalizeSpec (spec : FragSpec) : FragSpec :=
  { numVars := spec.numVars
    inits := spec.inits.map foldNot
    assumes := spec.assumes.map foldNot
    actions := spec.actions.map xryNormalizeAction
    forbid := foldNot spec.forbid }

theorem xryNormalizeSpec_wf {spec : FragSpec} (hwf : spec.WF) :
    (xryNormalizeSpec spec).WF := by
  obtain ⟨hne, hinits, hassumes, hacts, hforbid⟩ := hwf
  refine ⟨?_, ?_, ?_, ?_, ?_⟩
  · intro h
    exact hne (List.map_eq_nil_iff.mp h)
  · intro e he
    obtain ⟨x, hx, rfl⟩ := List.mem_map.mp he
    exact ⟨foldNot_inBounds (hinits x hx).1, foldNot_noNext (hinits x hx).2⟩
  · intro e he
    obtain ⟨x, hx, rfl⟩ := List.mem_map.mp he
    exact ⟨foldNot_inBounds (hassumes x hx).1, foldNot_noNext (hassumes x hx).2⟩
  · intro a ha
    obtain ⟨b, hb, rfl⟩ := List.mem_map.mp ha
    have hb' := hacts b hb
    exact ⟨foldNot_inBounds hb'.1, foldNot_noNext hb'.2.1, foldNot_inBounds hb'.2.2⟩
  · exact ⟨foldNot_inBounds hforbid.1, foldNot_noNext hforbid.2⟩

private theorem list_all_foldNot (s0 s1 : State) (es : List BExpr) :
    (es.map foldNot).all (evalBExpr s0 s1) = es.all (evalBExpr s0 s1) := by
  induction es with
  | nil => rfl
  | cons x xs ih => simp only [List.map_cons, List.all_cons, evalBExpr_foldNot, ih]

theorem xryNormalizeSpec_step1_iff (spec : FragSpec) (s0 s1 : State) :
    (xryNormalizeSpec spec).Step1Violation s0 s1 ↔ spec.Step1Violation s0 s1 := by
  unfold FragSpec.Step1Violation FragSpec.InitValid Action.StepSem
    xryNormalizeSpec xryNormalizeAction
  simp only [list_all_foldNot, evalBExpr_foldNot]
  constructor
  · rintro ⟨hi, ha1, ⟨a, ha, hg, he, hfr⟩, hf⟩
    obtain ⟨b, hb, rfl⟩ := List.mem_map.mp ha
    simp only [evalBExpr_foldNot] at hg he
    exact ⟨hi, ha1, ⟨b, hb, hg, he, hfr⟩, hf⟩
  · rintro ⟨hi, ha1, ⟨b, hb, hg, he, hfr⟩, hf⟩
    refine ⟨hi, ha1, ⟨{ guard := foldNot b.guard, effect := foldNot b.effect, modified := b.modified },
      List.mem_map_of_mem hb, ?_, ?_, hfr⟩, hf⟩
    · simpa [evalBExpr_foldNot] using hg
    · simpa [evalBExpr_foldNot] using he

/-- Full Path A 1-step safety compilation from a post-`xiryu-decl-ir` `FragSpec`:
    `.xry` parser `neg_raw` normalization followed by `cnf.rs::build_safety(_, 1, true, false)`. -/
def compileDeclStep1 (spec : FragSpec) : CNF :=
  compileStep1 (xryNormalizeSpec spec)

def compileDeclStep1NumVars (spec : FragSpec) : Nat :=
  compileStep1NumVars (xryNormalizeSpec spec)

theorem compileDeclStep1_sem_iff (spec : FragSpec) (hwf : spec.WF) (s0 s1 : State) :
    spec.Step1Violation s0 s1 ↔
      ∃ v : Valuation,
        AgreesState spec.numVars s0 s1 v ∧
        evalCNF v (compileDeclStep1 spec) = true := by
  rw [← xryNormalizeSpec_step1_iff spec s0 s1]
  exact compileStep1_sem_iff (xryNormalizeSpec spec) (xryNormalizeSpec_wf hwf) s0 s1

theorem compileDeclStep1_unsat_implies_safe (spec : FragSpec) (hwf : spec.WF)
    (hunsat : ∀ v : Valuation, evalCNF v (compileDeclStep1 spec) = false) :
    ∀ s0 s1 : State, ¬ spec.Step1Violation s0 s1 := by
  intro s0 s1 hviol
  obtain ⟨v, _, hsat⟩ := (compileDeclStep1_sem_iff spec hwf s0 s1).mp hviol
  rw [hunsat v] at hsat
  exact Bool.false_ne_true hsat

/-! ## 9. Non-Vacuity Kernel-Evaluated Examples -/

/-- Minimal 2-var safe example:
    `var a` (0), `var b` (1)
    `init not a and not b`
    `action flip_a: not a => next.a` (frames `b`)
    `action idle: true => true` (frames `a`, `b`)
    `forbid a and b` -/
def exSafeSpec : FragSpec :=
  { numVars := 2
    inits := [.and [.lit false false 0, .lit false false 1]]
    assumes := []
    actions := [
      { guard := .lit false false 0, effect := .lit true true 0, modified := [0] },
      { guard := .const true, effect := .const true, modified := [] }
    ]
    forbid := .and [.lit true false 0, .lit true false 1] }

/-- Minimal 2-var violating example:
    `var a` (0), `var b` (1)
    `init not a and b`
    `action flip_a: not a => next.a` (frames `b`, reaching `a=true, b=true`)
    `forbid a and b` -/
def exViolSpec : FragSpec :=
  { numVars := 2
    inits := [.and [.lit false false 0, .lit true false 1]]
    assumes := []
    actions := [
      { guard := .lit false false 0, effect := .lit true true 0, modified := [0] }
    ]
    forbid := .and [.lit true false 0, .lit true false 1] }

/-- Non-vacuity: `exViolSpec` is well-formed and has a concrete violating state pair
    `s0 = (false, true), s1 = (true, true)`, so `compileStep1 exViolSpec` is satisfiable. -/
theorem exViolSpec_wf : exViolSpec.WF := by
  refine ⟨by decide, ?_, ?_, ?_, ?_⟩
  · intro e he; simp only [exViolSpec, List.mem_cons, List.not_mem_nil, or_false] at he; subst he
    simp [exViolSpec]
  · intro _ h; simp [exViolSpec] at h
  · intro a ha; simp only [exViolSpec, List.mem_cons, List.not_mem_nil, or_false] at ha; subst ha
    simp [exViolSpec]
  · simp [exViolSpec]

theorem exViolSpec_sat :
    ∃ v : Valuation,
      AgreesState exViolSpec.numVars (fun i => i == 1) (fun _ => true) v ∧
      evalCNF v (compileStep1 exViolSpec) = true := by
  apply (compileStep1_sem_iff exViolSpec exViolSpec_wf (fun i => i == 1) (fun _ => true)).mp
  refine ⟨⟨?_, rfl⟩, rfl, ?_, ?_⟩
  · simp [exViolSpec, evalBExpr]
  · refine ⟨{ guard := .lit false false 0, effect := .lit true true 0, modified := [0] },
      List.mem_cons_self, ?_, ?_, ?_⟩
    · simp [evalBExpr]
    · simp [evalBExpr]
    · intro i hi hnm
      have hi2 : i < 2 := hi
      simp only [List.mem_cons, List.not_mem_nil, or_false] at hnm
      have : i = 1 := by omega
      subst this; rfl
  · simp [exViolSpec, evalBExpr]

/-- Non-vacuity: `exSafeSpec` is well-formed and has NO violating state pair `(s0, s1)`,
    so `compileStep1 exSafeSpec` is UNSAT for every valuation `v`. -/
theorem exSafeSpec_wf : exSafeSpec.WF := by
  refine ⟨by decide, ?_, ?_, ?_, ?_⟩
  · intro e he; simp only [exSafeSpec, List.mem_cons, List.not_mem_nil, or_false] at he; subst he
    simp [exSafeSpec]
  · intro _ h; simp [exSafeSpec] at h
  · intro a ha; simp only [exSafeSpec, List.mem_cons, List.not_mem_nil, or_false] at ha
    rcases ha with rfl | rfl <;> simp [exSafeSpec]
  · simp [exSafeSpec]

theorem exSafeSpec_unsat (v : Valuation) : evalCNF v (compileStep1 exSafeSpec) = false := by
  cases h : evalCNF v (compileStep1 exSafeSpec) with
  | false => rfl
  | true =>
    exfalso
    have hviol := compileStep1_sat_implies_violation exSafeSpec exSafeSpec_wf v h
    obtain ⟨⟨hinit, _⟩, _, ⟨a, hamem, _, _, hfr⟩, hforb⟩ := hviol
    simp only [exSafeSpec, evalBExpr, List.all_cons, List.all_nil, Bool.and_true,
      Bool.and_eq_true, beq_false, beq_true, Bool.not_eq_true', Bool.false_eq_true,
      ite_false] at hinit hforb
    simp only [exSafeSpec, List.mem_cons, List.not_mem_nil, or_false] at hamem
    rcases hamem with rfl | rfl
    · have hb : decodeState 2 1 v 1 = decodeState 2 0 v 1 := hfr 1 (by decide) (by decide)
      rw [hinit.2] at hb
      rw [hb] at hforb
      exact Bool.false_ne_true hforb.2
    · have hb : decodeState 2 1 v 1 = decodeState 2 0 v 1 := hfr 1 (by decide) (by decide)
      rw [hinit.2] at hb
      rw [hb] at hforb
      exact Bool.false_ne_true hforb.2

/-! ## 10. Pretty-Printer for Lean <-> Rust Correspondence Testing -/

def litToInt (l : Lit) : Int :=
  if l.pos then (l.var : Int) else -(l.var : Int)

def cnfToDimacsList (cnf : CNF) : List (List Int) :=
  cnf.map (fun c => c.map litToInt)

/-! ## 11. Axiom Audit (must be a subset of `{propext, Quot.sound, Classical.choice}`) -/

open Lean Elab Command in
elab "#assert_std_axioms " id:ident : command => do
  let n ← liftCoreM <| realizeGlobalConstNoOverloadWithInfo id
  let axs ← liftCoreM <| collectAxioms n
  let allowed := [``propext, ``Quot.sound, ``Classical.choice]
  for a in axs do
    unless allowed.contains a do
      throwError "{n} depends on non-standard axiom {a}"
  logInfo m!"{n}: axioms {axs.toList}"

#assert_std_axioms evalNnf_toNNF
#assert_std_axioms evalBExpr_actionEffectWithFrame
#assert_std_axioms pathB_actionRel_iff
#assert_std_axioms emitImplies_spec
#assert_std_axioms emitAndList_spec
#assert_std_axioms emitOrComps_spec
#assert_std_axioms tseitinBool_spec
#assert_std_axioms compileStep1_sem_iff
#assert_std_axioms compileStep1_unsat_implies_safe
#assert_std_axioms compileStep1_sat_implies_violation
#assert_std_axioms compileStep0Shifted_sem_iff
#assert_std_axioms compileDeclStep1_sem_iff
#assert_std_axioms compileDeclStep1_unsat_implies_safe
#assert_std_axioms exViolSpec_sat
#assert_std_axioms exSafeSpec_unsat

end DeclSoundness
