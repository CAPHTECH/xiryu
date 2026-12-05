/-
  Soundness Proof of xiryu-kernel (RUP / DRAT Proof Checker)
  Zero external dependencies (Lean 4 core only, no sorry)
-/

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

lemma evalLit_neg (v : Valuation) (l : Lit) :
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
  | step_add hrup _ ih =>
    intro v
    cases hf : evalCNF v _ with
    | false => rfl
    | true =>
      have hc : evalClause v _ = true := isRUP_sound hrup v hf
      have hf' : evalCNF v (_ :: _) = true := by
        simp [evalCNF, hc, hf]
      have hcontra := ih v
      rw [hf'] at hcontra
      contradiction
  | step_del _ ih =>
    intro v
    cases hf : evalCNF v _ with
    | false => rfl
    | true =>
      have hf' : evalCNF v (List.erase _ _) = true := by
        apply List.all_eq_true.mpr
        intro cl hcl
        exact List.all_eq_true.mp hf cl (List.mem_of_mem_erase hcl)
      have hcontra := ih v
      rw [hf'] at hcontra
      contradiction
