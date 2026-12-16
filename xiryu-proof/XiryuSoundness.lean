/-
  Soundness Proof of xiryu-kernel (RUP / DRAT Proof Checker)
  Zero external dependencies (Lean 4 core only, no sorry)

  Pinned toolchain: leanprover/lean4:v4.36.0 (`xiryu-proof/lean-toolchain`).
  elan looks for `lean-toolchain` from the *current directory* upward, so either
      cd xiryu-proof && lean XiryuSoundness.lean
  or, from the repo root,
      lean +leanprover/lean4:v4.36.0 xiryu-proof/XiryuSoundness.lean
  `warningAsError` turns "declaration uses `sorry`" into an error, and
  `#assert_std_axioms` (end of file) fails if a theorem depends on any axiom
  other than `propext`, `Quot.sound`, `Classical.choice`.
  See `MODEL_GAP.md` for what this does and does NOT say about the Rust binary.
-/
import Lean

set_option warningAsError true

abbrev Var := Nat

structure Lit where
  var : Var
  pos : Bool
  deriving DecidableEq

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

def Agrees (v : Valuation) (p : List Lit) : Prop :=
  ∀ l ∈ p, evalLit v l = true

inductive DerivesContra (f : CNF) : List Lit → Prop where
  | contra_lit {p : List Lit} (l : Lit)
      (h1 : l ∈ p) (h2 : l.neg ∈ p) : DerivesContra f p
  | falsified_clause {p : List Lit} (c : Clause)
      (hc : c ∈ f) (hfalse : ∀ l ∈ c, l.neg ∈ p) : DerivesContra f p
  | unit_prop {p : List Lit} (c : Clause) (u : Lit)
      (hc : c ∈ f) (hu : u ∈ c)
      (hrest : ∀ l ∈ c, l = u ∨ l.neg ∈ p)
      (hnext : DerivesContra f (u :: p)) : DerivesContra f p

theorem derivesContra_sound {f : CNF} {p : List Lit} (h : DerivesContra f p) :
    ∀ v : Valuation, evalCNF v f = true → Agrees v p → False := by
  induction h with
  | contra_lit l h1 h2 =>
    intro v _ hag
    have hv1 : evalLit v l = true := hag l h1
    have hv2 : evalLit v l.neg = true := hag l.neg h2
    rw [evalLit_neg, hv1] at hv2
    contradiction
  | falsified_clause c hc hfalse =>
    intro v hf hag
    have hsat : evalClause v c = true := List.all_eq_true.mp hf c hc
    obtain ⟨l, hlc, hlt⟩ := List.any_eq_true.mp hsat
    have hneg : evalLit v l.neg = true := hag l.neg (hfalse l hlc)
    rw [evalLit_neg, hlt] at hneg
    contradiction
  | unit_prop c u hc _ hrest _ ih =>
    intro v hf hag
    have hsat : evalClause v c = true := List.all_eq_true.mp hf c hc
    obtain ⟨l, hlc, hlt⟩ := List.any_eq_true.mp hsat
    cases hrest l hlc with
    | inl heq =>
      subst heq
      apply ih v hf
      intro x hx
      cases hx with
      | head => exact hlt
      | tail _ hxp => exact hag x hxp
    | inr hneg_mem =>
      have hneg : evalLit v l.neg = true := hag l.neg hneg_mem
      rw [evalLit_neg, hlt] at hneg
      contradiction

def IsRUP (f : CNF) (c : Clause) : Prop :=
  DerivesContra f (c.map Lit.neg)

theorem isRUP_sound {f : CNF} {c : Clause} (hrup : IsRUP f c) :
    ∀ v : Valuation, evalCNF v f = true → evalClause v c = true := by
  intro v hf
  cases h : evalClause v c with
  | true => rfl
  | false =>
    exfalso
    apply derivesContra_sound hrup v hf
    intro x hx
    obtain ⟨l, hlc, rfl⟩ := List.mem_map.mp hx
    have hlf : evalLit v l = false := by
      cases hl : evalLit v l with
      | false => rfl
      | true =>
        have : evalClause v c = true := List.any_eq_true.mpr ⟨l, hlc, hl⟩
        rw [h] at this
        contradiction
    rw [evalLit_neg, hlf]
    rfl

inductive ProofStep where
  | add (c : Clause)
  | del (c : Clause)

inductive ValidProof : CNF → List ProofStep → Prop where
  | empty_in_cnf {f : CNF} {steps : List ProofStep} (h : [] ∈ f) :
      ValidProof f steps
  | step_add {f : CNF} {c : Clause} {rest : List ProofStep}
      (hrup : IsRUP f c) (hrest : ValidProof (c :: f) rest) :
      ValidProof f (ProofStep.add c :: rest)
  | step_del {f : CNF} {c : Clause} {rest : List ProofStep}
      (hrest : ValidProof (f.erase c) rest) :
      ValidProof f (ProofStep.del c :: rest)

theorem xiryu_kernel_sound {f : CNF} {steps : List ProofStep}
    (hp : ValidProof f steps) : ∀ v : Valuation, evalCNF v f = false := by
  induction hp with
  | empty_in_cnf h =>
    intro v
    cases hf : evalCNF v _ with
    | false => rfl
    | true =>
      have : evalClause v [] = true := List.all_eq_true.mp hf [] h
      contradiction
  | @step_add f c _ hrup _ ih =>
    intro v
    cases hf : evalCNF v f with
    | false => rfl
    | true =>
      have hc : evalClause v c = true := isRUP_sound hrup v hf
      have hf' : evalCNF v (c :: f) = true := by
        simp only [evalCNF, List.all_cons, hc, Bool.true_and]
        exact hf
      have hcontra := ih v
      rw [hf'] at hcontra
      contradiction
  | @step_del f c _ _ ih =>
    intro v
    cases hf : evalCNF v f with
    | false => rfl
    | true =>
      have hf' : evalCNF v (f.erase c) = true := by
        apply List.all_eq_true.mpr
        intro cl hcl
        exact List.all_eq_true.mp hf cl (List.mem_of_mem_erase hcl)
      have hcontra := ih v
      rw [hf'] at hcontra
      contradiction


/-!
## Part 2: executable reference model of the original sweep algorithm (`xiryu-kernel/src/main.rs`)

Part 1 proves soundness of the *relation* `ValidProof`. Nothing there says the
Rust checker only accepts proofs for which such a derivation exists. Part 2
models the original algorithm of `is_rup` / `verify` as Lean functions, with
the same clause-scan, in-sweep assignment, repeat-until-no-progress loop,
`push` for additions, `position` + `swap_remove` for deletions, and the
empty-clause exits. It then proves that whenever this model returns `true`
the formula is unsatisfiable.

The correspondence between these functions and the Rust source is argued
line by line in `MODEL_GAP.md`; it is *not* machine-checked.

The partial assignment `p : List Lit` lists the literals currently true. This
is Rust's `assign` array read as a set: `assign[v] = 1` gives `+v ∈ p`, and
`assign[v] = -1` gives `-v ∈ p`.
-/

/-- Result of scanning one clause, as in the inner `for &lit in clause` loop of `is_rup`. -/
inductive ClauseStatus where
  | satisfied
  | conflict
  | unit (u : Lit)
  | unresolved

/-- `satisfied`: some literal is true. Otherwise the literals not yet false are
    the "unassigned" ones, counted with multiplicity like `unassigned_count`:
    0 of them is a conflict, exactly 1 is a unit, anything else is skipped. -/
def scanClause (p : List Lit) (c : Clause) : ClauseStatus :=
  if c.any (fun l => decide (l ∈ p)) then .satisfied
  else
    match c.filter (fun l => !decide (l.neg ∈ p)) with
    | [] => .conflict
    | [u] => .unit u
    | _ => .unresolved

theorem scanClause_conflict {p : List Lit} {c : Clause}
    (h : scanClause p c = .conflict) : ∀ l ∈ c, l.neg ∈ p := by
  unfold scanClause at h
  split at h
  · cases h
  · split at h
    · rename_i hfil
      intro l hl
      have hnot : l ∉ c.filter (fun l => !decide (l.neg ∈ p)) := by
        rw [hfil]; exact List.not_mem_nil
      rw [List.mem_filter] at hnot
      cases hd : decide (l.neg ∈ p) with
      | true => exact of_decide_eq_true hd
      | false => exact absurd ⟨hl, (by rw [hd]; rfl)⟩ hnot
    · cases h
    · cases h

theorem scanClause_unit {p : List Lit} {c : Clause} {u : Lit}
    (h : scanClause p c = .unit u) : u ∈ c ∧ ∀ l ∈ c, l = u ∨ l.neg ∈ p := by
  unfold scanClause at h
  split at h
  · cases h
  · split at h
    · cases h
    · rename_i u' hfil
      cases h
      constructor
      · have : u ∈ c.filter (fun l => !decide (l.neg ∈ p)) := by
          rw [hfil]; exact List.mem_singleton_self u
        exact (List.mem_filter.mp this).1
      · intro l hl
        cases hd : decide (l.neg ∈ p) with
        | true => exact Or.inr (of_decide_eq_true hd)
        | false =>
          have : l ∈ c.filter (fun l => !decide (l.neg ∈ p)) :=
            List.mem_filter.mpr ⟨hl, (by rw [hd]; rfl)⟩
          rw [hfil] at this
          exact Or.inl (List.mem_singleton.mp this)
    · cases h

inductive SweepResult where
  | conflict
  | done (p : List Lit) (progressed : Bool)

/-- One pass of `for clause in clauses { ... }`. A unit is assigned at once,
    so later clauses in the same pass see it, as in Rust. -/
def sweep : List Clause → List Lit → Bool → SweepResult
  | [], p, prog => .done p prog
  | c :: cs, p, prog =>
    match scanClause p c with
    | .conflict => .conflict
    | .unit u => sweep cs (u :: p) true
    | .satisfied => sweep cs p prog
    | .unresolved => sweep cs p prog

theorem sweep_sound (f : CNF) :
    ∀ (cs : List Clause) (p : List Lit) (prog : Bool), (∀ c ∈ cs, c ∈ f) →
      (sweep cs p prog = .conflict → DerivesContra f p) ∧
      (∀ p' b, sweep cs p prog = .done p' b → DerivesContra f p' → DerivesContra f p) := by
  intro cs
  induction cs with
  | nil =>
    intro p prog _
    refine ⟨fun h => (by cases h), ?_⟩
    intro p' b h hd
    cases h
    exact hd
  | cons c cs ih =>
    intro p prog hsub
    have hc : c ∈ f := hsub c List.mem_cons_self
    have hsub' : ∀ d ∈ cs, d ∈ f := fun d hd => hsub d (List.mem_cons_of_mem c hd)
    cases hs : scanClause p c with
    | conflict =>
      refine ⟨fun _ => DerivesContra.falsified_clause c hc (scanClause_conflict hs), ?_⟩
      intro p' b h
      simp only [sweep, hs] at h
      cases h
    | unit u =>
      obtain ⟨hu, hrest⟩ := scanClause_unit hs
      have ih' := ih (u :: p) true hsub'
      constructor
      · intro h
        simp only [sweep, hs] at h
        exact DerivesContra.unit_prop c u hc hu hrest (ih'.1 h)
      · intro p' b h hd
        simp only [sweep, hs] at h
        exact DerivesContra.unit_prop c u hc hu hrest (ih'.2 p' b h hd)
    | satisfied =>
      have ih' := ih p prog hsub'
      exact ⟨fun h => ih'.1 (by simpa only [sweep, hs] using h),
             fun p' b h => ih'.2 p' b (by simpa only [sweep, hs] using h)⟩
    | unresolved =>
      have ih' := ih p prog hsub'
      exact ⟨fun h => ih'.1 (by simpa only [sweep, hs] using h),
             fun p' b h => ih'.2 p' b (by simpa only [sweep, hs] using h)⟩

/-- The outer `loop { ... if !propagated { return false } }`. Rust needs no
    bound because every progressing pass assigns a fresh variable. The model
    takes explicit `fuel`, and running out of fuel means reject. -/
def propagate (f : CNF) : Nat → List Lit → Bool
  | 0, _ => false
  | n + 1, p =>
    match sweep f p false with
    | .conflict => true
    | .done p' true => propagate f n p'
    | .done _ false => false

theorem propagate_sound (f : CNF) :
    ∀ (n : Nat) (p : List Lit), propagate f n p = true → DerivesContra f p := by
  intro n
  induction n with
  | zero => intro p h; cases h
  | succ n ih =>
    intro p h
    have hs := sweep_sound f f p false (fun _ h => h)
    unfold propagate at h
    split at h
    · rename_i heq; exact hs.1 heq
    · rename_i p' heq; exact hs.2 p' true heq (ih p' h)
    · cases h

/-- `is_rup`. The assumption phase assigns `-lit` for each target literal and
    returns `true` as soon as the opposite value is already set, i.e. when
    the target contains a complementary pair. Then it propagates. -/
def rupCheck (fuel : Nat) (f : CNF) (c : Clause) : Bool :=
  if (c.map Lit.neg).any (fun l => decide (l.neg ∈ c.map Lit.neg)) then true
  else propagate f fuel (c.map Lit.neg)

theorem rupCheck_sound {fuel : Nat} {f : CNF} {c : Clause}
    (h : rupCheck fuel f c = true) : IsRUP f c := by
  unfold rupCheck at h
  unfold IsRUP
  split at h
  · rename_i hany
    obtain ⟨l, hl, hneg⟩ := List.any_eq_true.mp hany
    exact DerivesContra.contra_lit l hl (of_decide_eq_true hneg)
  · exact propagate_sound f fuel _ h

/-- The watch scheduler can supply any sequence of active clauses, including
    repetitions. Only a fresh RUP check on that sequence authorizes acceptance.
    Missing reasons can prevent acceptance but cannot justify an unsound step. -/
theorem watchedRup_sound {fuel : Nat} {db selected : CNF} {c : Clause}
    (active : ∀ d ∈ selected, d ∈ db)
    (checked : rupCheck fuel selected c = true) : IsRUP db c := by
  have lift : ∀ p, DerivesContra selected p → DerivesContra db p := by
    intro p h
    induction h with
    | contra_lit l a b => exact .contra_lit l a b
    | falsified_clause d hd hf => exact .falsified_clause d (active d hd) hf
    | unit_prop d u hd hu rest _ ih =>
      exact .unit_prop d u (active d hd) hu rest ih
  exact lift _ (rupCheck_sound checked)

/-- `Vec::swap_remove(i)` for `i < len`: the last element moves to slot `i`. -/
def swapRemove {α : Type} (l : List α) (i : Nat) : List α :=
  match l.getLast? with
  | none => l
  | some last => if i + 1 < l.length then (l.set i last).dropLast else l.dropLast

theorem swapRemove_subset {α : Type} (l : List α) (i : Nat) :
    ∀ x ∈ swapRemove l i, x ∈ l := by
  intro x hx
  unfold swapRemove at hx
  split at hx
  · exact hx
  · rename_i last hlast
    have hlastmem : last ∈ l := List.mem_of_getLast? hlast
    split at hx
    · cases List.mem_or_eq_of_mem_set (List.dropLast_subset _ hx) with
      | inl h => exact h
      | inr h => exact h ▸ hlastmem
    · exact List.dropLast_subset _ hx

/-- `ProofStep::Delete`: `position(|c| c == &clause)` then `swap_remove`. A
    clause not present (same literals in the same order) is ignored. -/
def deleteClause (db : CNF) (c : Clause) : CNF :=
  match db.findIdx? (fun d => d == c) with
  | none => db
  | some i => swapRemove db i

theorem deleteClause_subset (db : CNF) (c : Clause) :
    ∀ x ∈ deleteClause db c, x ∈ db := by
  intro x hx
  unfold deleteClause at hx
  split at hx
  · exact hx
  · exact swapRemove_subset db _ x hx

/-- The `for step in steps` loop of `verify`. -/
def verifySteps (fuel : Nat) : CNF → List ProofStep → Bool
  | _, [] => false
  | db, ProofStep.add c :: rest =>
    if rupCheck fuel db c then
      (if c.isEmpty then true else verifySteps fuel (db ++ [c]) rest)
    else false
  | db, ProofStep.del c :: rest => verifySteps fuel (deleteClause db c) rest

/-- `verify`. An empty input clause is accepted immediately; otherwise steps run. -/
def verifyImpl (fuel : Nat) (db : CNF) (steps : List ProofStep) : Bool :=
  db.any List.isEmpty || verifySteps fuel db steps

theorem evalCNF_mono {v : Valuation} {f g : CNF} (hsub : ∀ c ∈ g, c ∈ f)
    (hf : evalCNF v f = true) : evalCNF v g = true :=
  List.all_eq_true.mpr fun c hc => List.all_eq_true.mp hf c (hsub c hc)

theorem verifySteps_sound (fuel : Nat) :
    ∀ (steps : List ProofStep) (db : CNF), verifySteps fuel db steps = true →
      ∀ v : Valuation, evalCNF v db = false := by
  intro steps
  induction steps with
  | nil => intro db h; cases h
  | cons step rest ih =>
    intro db h v
    cases hf : evalCNF v db with
    | false => rfl
    | true =>
      exfalso
      cases step with
      | add c =>
        simp only [verifySteps] at h
        split at h
        · rename_i hrup
          have hc : evalClause v c = true := isRUP_sound (rupCheck_sound hrup) v hf
          split at h
          · rename_i hemp
            have hnil : c = [] := List.isEmpty_iff.mp hemp
            subst hnil
            cases hc
          · have hf' : evalCNF v (db ++ [c]) = true := by
              apply List.all_eq_true.mpr
              intro d hd
              cases List.mem_append.mp hd with
              | inl hd => exact List.all_eq_true.mp hf d hd
              | inr hd => rw [List.mem_singleton.mp hd]; exact hc
            have := ih _ h v
            rw [hf'] at this
            cases this
        · cases h
      | del c =>
        simp only [verifySteps] at h
        have := ih _ h v
        rw [evalCNF_mono (deleteClause_subset db c) hf] at this
        cases this

/-- **Implementation-level soundness.** If the model of the Rust checker
    accepts, for any fuel, then the input CNF is unsatisfiable. -/
theorem verifyImpl_sound {fuel : Nat} {db : CNF} {steps : List ProofStep}
    (h : verifyImpl fuel db steps = true) : ∀ v : Valuation, evalCNF v db = false := by
  intro v
  unfold verifyImpl at h
  cases hany : db.any List.isEmpty with
  | true =>
    obtain ⟨c, hc, hemp⟩ := List.any_eq_true.mp hany
    have hnil : c = [] := List.isEmpty_iff.mp hemp
    subst hnil
    exact xiryu_kernel_sound (ValidProof.empty_in_cnf (steps := []) hc) v
  | false =>
    rw [hany, Bool.false_or] at h
    exact verifySteps_sound fuel steps db h v

/-! ### Non-vacuity checks
A checker that always says `false` would satisfy every soundness theorem
above. These kernel-evaluated examples show the model accepts real proofs and
rejects bad ones. Literals: `⟨v, true⟩` is `+v`, `⟨v, false⟩` is `-v`. -/

/-- (x1 ∨ x2) ∧ (¬x1 ∨ x2) ∧ (x1 ∨ ¬x2) ∧ (¬x1 ∨ ¬x2): UNSAT. -/
def exCNF : CNF :=
  [[⟨1, true⟩, ⟨2, true⟩], [⟨1, false⟩, ⟨2, true⟩],
   [⟨1, true⟩, ⟨2, false⟩], [⟨1, false⟩, ⟨2, false⟩]]

-- DRAT: "1 0", then "0"
example : verifyImpl 10 exCNF [.add [⟨1, true⟩], .add []] = true := by decide
-- deleting the lemma before using it makes the final step fail
example : verifyImpl 10 exCNF [.add [⟨1, true⟩], .del [⟨1, true⟩], .add []] = false := by decide
-- the empty clause directly is not RUP here (no unit clauses), so reject
example : verifyImpl 10 exCNF [.add []] = false := by decide
-- a proof that never derives the empty clause is rejected
example : verifyImpl 10 exCNF [.add [⟨1, true⟩]] = false := by decide
-- satisfiable formula (x1): "-1 0" is not RUP, so reject
example : verifyImpl 10 [[⟨1, true⟩]] [.add [⟨1, false⟩], .add []] = false := by decide
-- tautological lemma is accepted by the assumption phase (contra_lit)
example : rupCheck 0 [] [⟨3, true⟩, ⟨3, false⟩] = true := by decide

/-! ## Axiom audit -/

open Lean Elab Command in
/-- Fails if `id` depends on an axiom outside {propext, Quot.sound, Classical.choice}. -/
elab "#assert_std_axioms " id:ident : command => do
  let n ← liftCoreM <| realizeGlobalConstNoOverloadWithInfo id
  let axs ← liftCoreM <| collectAxioms n
  let allowed := [``propext, ``Quot.sound, ``Classical.choice]
  for a in axs do
    unless allowed.contains a do
      throwError "{n} depends on non-standard axiom {a}"
  logInfo m!"{n}: axioms {axs.toList}"

#print axioms evalLit_neg
#print axioms derivesContra_sound
#print axioms isRUP_sound
#print axioms xiryu_kernel_sound
#print axioms rupCheck_sound
#print axioms verifyImpl_sound

#assert_std_axioms evalLit_neg
#assert_std_axioms derivesContra_sound
#assert_std_axioms isRUP_sound
#assert_std_axioms xiryu_kernel_sound
#assert_std_axioms watchedRup_sound
#assert_std_axioms rupCheck_sound
#assert_std_axioms verifyImpl_sound
