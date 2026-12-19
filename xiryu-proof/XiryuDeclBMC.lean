import XiryuDeclSoundness

set_option warningAsError true
namespace DeclSoundness

/-- Exactly k actions. Only the first state must satisfy init. Assumptions are
checked at every state, and forbid is required only at the final state. -/
def BadRun (p : FragSpec) : Nat → State → Prop
  | 0, s => p.Step0Violation s
  | k+1, s => p.InitValid s ∧ ∃ t,
      (∃ a ∈ p.actions, a.StepSem p.numVars s t) ∧ BadRun {p with inits := []} k t

def relabel (f : Var → Var) (cs : CNF) : CNF :=
  cs.map (fun c => c.map fun l => {l with var := f l.var})

theorem eval_relabel (v : Valuation) (f : Var → Var) (cs : CNF) :
    evalCNF v (relabel f cs) = evalCNF (v ∘ f) cs := by
  simp [evalCNF, evalClause, evalLit, relabel, List.all_map, List.any_map, Function.comp_def]
  rfl

-- State inputs always occupy 1..n. Embed the suffix in even offsets
-- above n and give the first edge private auxiliary IDs at odd offsets.
abbrev suffixId (n x : Nat) := n + 2*x + 2
def edgeId (n x : Nat) :=
  if x ≤ n then x else if x ≤ 2*n then suffixId n (x-n) else n + 2*x + 1

-- At depth zero, alias the unused next-state slots to the current state.
def zeroId (n x : Nat) := if n < x ∧ x ≤ 2*n then x-n else x

def compileBMC (p : FragSpec) : Nat → CNF
  | 0 => relabel (zeroId p.numVars) (compileStep0Shifted p)
  | k+1 => relabel (edgeId p.numVars) (compileStep1 {p with forbid := .const true}) ++
      relabel (suffixId p.numVars) (compileBMC {p with inits := []} k)

private theorem joinVal (n : Nat) (t : State) (a b : Valuation)
    (ha : ∀ i < n, a (n+i+1) = t i) (hb : AgreesState0 n t b) :
    ∃ v : Valuation, v ∘ edgeId n = a ∧ v ∘ suffixId n = b := by
  let v : Valuation := fun x => if x ≤ n then a x else
    if (x-n)%2 = 0 then b ((x-n-2)/2) else a ((x-n-1)/2)
  have hs : v ∘ suffixId n = b := by
    funext x
    simp only [Function.comp_apply, suffixId]
    unfold v
    split; · rename_i h; change n+2*x+2 ≤ n at h; omega
    split
    case isFalse h => change ¬ (n+2*x+2-n)%2 = 0 at h; omega
    apply congrArg b; change (_ : Nat) = _; omega
  refine ⟨v, ?_, hs⟩
  funext x
  simp only [Function.comp_apply, edgeId]
  split
  · rename_i h; simp [v, h]
  split
  · change (v ∘ suffixId n) (x-n) = _
    rw [hs, show x-n = x-n-1+1 by omega, hb _ (by omega), ← ha (x-n-1) (by omega)]
    apply congrArg a; change (_ : Nat) = _; omega
  · simp only [v]
    split; · rename_i h; change n+2*x+1 ≤ n at h; omega
    split; · rename_i h; change (n+2*x+1-n)%2 = 0 at h; omega
    apply congrArg a; change (_ : Nat) = _; omega

theorem compileBMC_sem_iff (k : Nat) (p : FragSpec) (wf : p.WF) (s : State) :
    BadRun p k s ↔ ∃ v, AgreesState0 p.numVars s v ∧ evalCNF v (compileBMC p k) = true := by
  induction k generalizing p s with
  | zero =>
    rw [BadRun, compileStep0Shifted_sem_iff p wf, compileBMC]
    constructor
    · rintro ⟨v, hv, hc⟩
      refine ⟨v, fun i hi => (hv i hi).1, ?_⟩
      rw [eval_relabel, show v ∘ zeroId p.numVars = v from ?_]
      · exact hc
      funext x
      simp only [Function.comp_apply, zeroId]
      split
      · obtain ⟨i, hi, rfl⟩ : ∃ i < p.numVars, x = p.numVars+i+1 :=
          ⟨x-p.numVars-1, by omega, by omega⟩
        rw [show p.numVars+i+1-p.numVars = i+1 by omega, (hv i hi).1, (hv i hi).2]
      · rfl
    · rintro ⟨v, hv, hc⟩
      rw [eval_relabel] at hc
      refine ⟨_, ?_, hc⟩
      intro i hi
      simp only [Function.comp_apply, zeroId]
      rw [ite_eq_right (by omega), ite_eq_left (by omega), show p.numVars+i+1-p.numVars = i+1 by omega]
      exact ⟨hv i hi, hv i hi⟩
  | succ k ih =>
    let q := {p with inits := []}
    have wq : q.WF := ⟨wf.1, by simp [q], wf.2.2⟩
    let e := {p with forbid := BExpr.const true}
    have we : e.WF := ⟨wf.1, wf.2.1, wf.2.2.1, wf.2.2.2.1, by simp [e, BExpr.InBounds, BExpr.NoNext]⟩
    rw [BadRun, compileBMC]
    simp only [evalCNF_append, Bool.and_eq_true, eval_relabel]
    constructor
    · rintro ⟨hs, t, act, run⟩
      have ht : q.InitValid t := by
        cases k <;> exact run.1
      obtain ⟨a, ha, ca⟩ := (compileStep1_sem_iff e we s t).mp ⟨hs, ht.2, act, by simp [e, evalBExpr]⟩
      obtain ⟨b, hb, cb⟩ := (ih q wq t).mp run
      obtain ⟨v, va, vb⟩ := joinVal p.numVars t a b (fun i hi => (ha i hi).2) hb
      refine ⟨v, ?_, by rw [va, vb]; exact ⟨ca, cb⟩⟩
      intro i hi
      rw [← va] at ha
      simpa [edgeId, show i+1 ≤ p.numVars by omega] using (ha i hi).1
    · rintro ⟨v, hv, ca, cb⟩
      let t : State := fun i => v (suffixId p.numVars (i+1))
      have hag : AgreesState p.numVars s t (v ∘ edgeId p.numVars) := by
        intro i hi
        simp only [Function.comp_apply, edgeId, t]
        (repeat' split) <;> try omega
        exact ⟨hv i hi, by congr 2; omega⟩
      obtain ⟨hs, _, act, _⟩ := (compileStep1_sem_iff e we s t).mpr ⟨_, hag, ca⟩
      exact ⟨hs, t, act, (ih q wq t).mpr ⟨_, fun _ _ => rfl, cb⟩⟩

theorem badRun_iff_sat (p : FragSpec) (wf : p.WF) (k : Nat) :
    (∃ s, BadRun p k s) ↔ ∃ v, evalCNF v (compileBMC p k) = true := by
  constructor
  · rintro ⟨s, h⟩
    obtain ⟨v, _, hc⟩ := (compileBMC_sem_iff k p wf s).mp h
    exact ⟨v, hc⟩
  · rintro ⟨v, hc⟩
    exact ⟨fun i => v (i+1), (compileBMC_sem_iff k p wf _).mpr ⟨v, fun _ _ => rfl, hc⟩⟩

/-- A family of exact-depth checks. Earlier deadlocks need no padding. -/
theorem bounded_bad_iff_sat (p : FragSpec) (wf : p.WF) (bound : Nat) :
    (∃ k ≤ bound, ∃ s, BadRun p k s) ↔
    (∃ k ≤ bound, ∃ v, evalCNF v (compileBMC p k) = true) := by
  simp only [badRun_iff_sat p wf]

#assert_std_axioms compileBMC_sem_iff
#assert_std_axioms badRun_iff_sat
#assert_std_axioms bounded_bad_iff_sat
end DeclSoundness
