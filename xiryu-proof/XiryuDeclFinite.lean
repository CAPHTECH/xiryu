import XiryuDeclSoundness

set_option warningAsError true
namespace DeclSoundness

private theorem exclusive (v : Valuation) (xs : List Var)
    (h : evalCNF v (atMostOne xs) = true) :
    ∀ x ∈ xs, ∀ y ∈ xs, v x = true → v y = true → x = y := by
  induction xs with
  | nil => simp
  | cons a xs ih =>
    rw [atMostOne, evalCNF_append, Bool.and_eq_true] at h
    have disjoint : ∀ z ∈ xs, v a = true → v z = true → False := by
      intro z hz ha hv
      have c := List.all_eq_true.mp h.1 _ (List.mem_map.mpr ⟨z, hz, rfl⟩)
      simp [evalClause, evalLit, ha, hv] at c
    intro x hx y hy vx vy
    rcases List.mem_cons.mp hx with rfl | hx' <;> rcases List.mem_cons.mp hy with rfl | hy
    · rfl
    · exact (disjoint _ hy vx vy).elim
    · exact (disjoint _ hx' vy vx).elim
    · exact ih h.2 x hx' y hy vx vy

/-- Reuse the consecutive selector IDs and pairwise one-hot constraints. -/
def domainCNF (base size : Nat) := oneHotClauses (actionVarIds base size)

theorem domainCNF_iff (v : Valuation) (base size : Nat) :
    evalCNF v (domainCNF base size) = true ↔
      ∃ i < size, ∀ j < size, v (base+j) = true ↔ j = i := by
  have mem (i : Nat) (hi : i < size) : base+i ∈ actionVarIds base size :=
    List.mem_map.mpr ⟨i, List.mem_range.mpr hi, rfl⟩
  constructor
  · intro h
    simp only [domainCNF, oneHotClauses, evalCNF, List.all_cons, Bool.and_eq_true] at h
    obtain ⟨l, hl, hv⟩ := List.any_eq_true.mp h.1
    obtain ⟨x, hx, rfl⟩ := List.mem_map.mp hl
    obtain ⟨i, hi, rfl⟩ := List.mem_map.mp hx
    simp [evalLit] at hv
    refine ⟨i, List.mem_range.mp hi, fun j hj => ⟨fun vj => ?_, by rintro rfl; exact hv⟩⟩
    exact Nat.add_left_cancel (exclusive v _ h.2 _ (mem j hj) _ (mem i (List.mem_range.mp hi)) vj hv)
  · rintro ⟨i, hi, hv⟩
    apply oneHotClauses_eval_of_chosen v _ _ (actionVarIds_nodup base size) (mem i hi)
      ((hv i hi).mpr rfl)
    intro x hx vx
    obtain ⟨j, hj, rfl⟩ := List.mem_map.mp hx
    rw [(hv j (List.mem_range.mp hj)).mp vx]

/-- Enum labels are distinct and indexed in declaration order. -/
theorem enum_iff {α : Type} (names : List α) (nd : names.Nodup) (v : Valuation) (base : Nat) :
    evalCNF v (domainCNF base names.length) = true ↔
      ∃ a ∈ names, ∀ j (hj : j < names.length), v (base+j) = true ↔ names[j] = a := by
  rw [domainCNF_iff]
  constructor
  · rintro ⟨i, hi, hv⟩
    refine ⟨names[i], List.getElem_mem hi, fun j hj => ?_⟩
    rw [hv j hj, nd.getElem_inj]
  · rintro ⟨a, ha, hv⟩
    obtain ⟨i, hi, rfl⟩ := List.mem_iff_getElem.mp ha
    refine ⟨i, hi, fun j hj => ?_⟩
    rw [hv j hj, nd.getElem_inj]

/-- Inclusive integer bounds, with one bit for each offset from lo. -/
theorem int_iff (lo hi : Int) (v : Valuation) (base : Nat) :
    evalCNF v (domainCNF base (hi-lo+1).toNat) = true ↔
      ∃ x : Int, lo ≤ x ∧ x ≤ hi ∧
        ∀ j < (hi-lo+1).toNat, v (base+j) = true ↔ lo + (j : Int) = x := by
  rw [domainCNF_iff]
  constructor
  · rintro ⟨i, hi', hv⟩
    refine ⟨lo+i, by omega, by omega, fun j hj => ?_⟩
    rw [hv j hj]
    omega
  · rintro ⟨x, hl, hu, hv⟩
    refine ⟨(x-lo).toNat, by omega, fun j hj => ?_⟩
    rw [hv j hj]
    omega

#assert_std_axioms domainCNF_iff
#assert_std_axioms enum_iff
#assert_std_axioms int_iff
end DeclSoundness
