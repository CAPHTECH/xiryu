/-
  Formal model of `xiryu-tt` (`xiryu-kernel/src/bin/xiryu-tt.rs`)
  Zero external dependencies (Lean 4 core only, no sorry)

  Pinned toolchain: leanprover/lean4:v4.36.0 (`xiryu-proof/lean-toolchain`):
      cd xiryu-proof && lean XiryuTTSoundness.lean
  `warningAsError` turns "declaration uses `sorry`" into an error, and
  `#assert_std_axioms` (end of file) fails if a theorem depends on any axiom
  other than `propext`, `Quot.sound`, `Classical.choice`.
  See `TT_MODEL_GAP.md` for what this does and does NOT say about the Rust binary.

  Contents
    Part 1 (declarative): syntax, beta/iota/delta reduction, untyped conversion,
      typing rules, well-formed programs; substitution algebra; confluence for
      environments with closed definitions (and a proof that it fails otherwise);
      injectivity/distinctness of head constructors; subject reduction;
      consistency modulo normalization (no closed proof of `0 = 1` or of
      `Pi (A : Type 0), A` has a normal form).
    Part 2 (algorithmic): fuel-bounded models of `whnf`, `def_eq`, `infer`, `check`,
      `expect_type` and `main`'s loop; `checkProgramImpl fuel prog = true -> WfEnv prog`
      for every fuel (partial correctness, independent of termination).
    Part 3 (consistency): a logical relation (reducibility, `RedTy`) indexed by universe
      level, for every level (no fixed bound needed: the universe case quantifies over
      `Tm -> Prop` impredicatively); fundamental lemma for every typing derivation. Hence,
      in every well-formed program: no closed term of `Eq Nat 0 1` or of
      `Pi (A : Type 0), A`, no closed `Type u : Type u`, and every closed `Nat` term
      reduces to a numeral; and no definition of a program the checker model accepts
      states `Eq Nat 0 1` or `Pi (A : Type 0), A`. The proof uses `Type u : Type (u+1)`:
      with `Type u : Type u` it no longer checks.
    NOT proved: normalization of all well-typed terms (open terms, terms under binders);
      anything about the Rust binary beyond what TT_MODEL_GAP.md argues and tests.

  Representation: de Bruijn indices (`var 0` is the innermost binder), global
  definitions are `const c`, the c-th definition of the program (0-based). The Rust
  binary uses names plus `;N` renaming; the correspondence is argued in TT_MODEL_GAP.md
  and tested differentially, not proved.
-/
import Lean

set_option warningAsError true

namespace TT

inductive Tm where
  | type (u : Nat)
  | var (i : Nat)
  | const (c : Nat)
  | pi (A B : Tm)
  | lam (A b : Tm)
  | app (f a : Tm)
  | nat
  | zero
  | succ (n : Tm)
  | natrec (p b s n : Tm)
  | eq (A x y : Tm)
  | refl (A x : Tm)
  | eqrec (A x p px y e : Tm)
  deriving DecidableEq, Repr, Inhabited

open Tm

/-! ## Renaming and substitution (parallel, de Bruijn) -/

/-- Lift a renaming under one binder. -/
def upRen (ξ : Nat → Nat) : Nat → Nat
  | 0 => 0
  | i + 1 => ξ i + 1

def Tm.ren (ξ : Nat → Nat) : Tm → Tm
  | type u => type u
  | var i => var (ξ i)
  | const c => const c
  | pi A B => pi (A.ren ξ) (B.ren (upRen ξ))
  | lam A b => lam (A.ren ξ) (b.ren (upRen ξ))
  | app f a => app (f.ren ξ) (a.ren ξ)
  | nat => nat
  | zero => zero
  | succ n => succ (n.ren ξ)
  | natrec p b s n => natrec (p.ren ξ) (b.ren ξ) (s.ren ξ) (n.ren ξ)
  | eq A x y => eq (A.ren ξ) (x.ren ξ) (y.ren ξ)
  | refl A x => refl (A.ren ξ) (x.ren ξ)
  | eqrec A x p px y e => eqrec (A.ren ξ) (x.ren ξ) (p.ren ξ) (px.ren ξ) (y.ren ξ) (e.ren ξ)

/-- Shift every free variable by `k`. -/
def Tm.lift (k : Nat) (t : Tm) : Tm := t.ren (· + k)

/-- Lift a substitution under one binder. -/
def upSub (σ : Nat → Tm) : Nat → Tm
  | 0 => var 0
  | i + 1 => (σ i).ren Nat.succ

def Tm.subst (σ : Nat → Tm) : Tm → Tm
  | type u => type u
  | var i => σ i
  | const c => const c
  | pi A B => pi (A.subst σ) (B.subst (upSub σ))
  | lam A b => lam (A.subst σ) (b.subst (upSub σ))
  | app f a => app (f.subst σ) (a.subst σ)
  | nat => nat
  | zero => zero
  | succ n => succ (n.subst σ)
  | natrec p b s n => natrec (p.subst σ) (b.subst σ) (s.subst σ) (n.subst σ)
  | eq A x y => eq (A.subst σ) (x.subst σ) (y.subst σ)
  | refl A x => refl (A.subst σ) (x.subst σ)
  | eqrec A x p px y e => eqrec (A.subst σ) (x.subst σ) (p.subst σ) (px.subst σ) (y.subst σ) (e.subst σ)

/-- `a .: σ` -/
def scons (a : Tm) (σ : Nat → Tm) : Nat → Tm
  | 0 => a
  | i + 1 => σ i

/-- `b[0 := a]`: instantiate the outermost bound variable of a binder body. -/
def inst (b a : Tm) : Tm := b.subst (scons a var)

/-! ## Global environment and contexts

`Env`: the definitions checked so far, `(type, body)`, in program order; `const c` is
`env[c]`. `Ctx`: innermost binder first; the entry `Γ[i]` is a type in context
`Γ.drop (i+1)`, hence the lift in the variable rule. -/

abbrev Env := List (Tm × Tm)
abbrev Ctx := List Tm

/-! ## Reduction: beta, iota (NatRec, EqRec), delta (global definitions),
closed under all term formers (full, compatible closure). -/

inductive Step (env : Env) : Tm → Tm → Prop where
  | beta {A b a} : Step env (app (lam A b) a) (inst b a)
  | delta {c T d} : env[c]? = some (T, d) → Step env (const c) d
  | natrecZero {p b s} : Step env (natrec p b s zero) b
  | natrecSucc {p b s n} : Step env (natrec p b s (succ n)) (app (app s n) (natrec p b s n))
  | eqrecRefl {A x p px y A' x'} : Step env (eqrec A x p px y (refl A' x')) px
  | piL {A A' B} : Step env A A' → Step env (pi A B) (pi A' B)
  | piR {A B B'} : Step env B B' → Step env (pi A B) (pi A B')
  | lamL {A A' b} : Step env A A' → Step env (lam A b) (lam A' b)
  | lamR {A b b'} : Step env b b' → Step env (lam A b) (lam A b')
  | appL {f f' a} : Step env f f' → Step env (app f a) (app f' a)
  | appR {f a a'} : Step env a a' → Step env (app f a) (app f a')
  | succ {n n'} : Step env n n' → Step env (succ n) (succ n')
  | natrec1 {p p' b s n} : Step env p p' → Step env (natrec p b s n) (natrec p' b s n)
  | natrec2 {p b b' s n} : Step env b b' → Step env (natrec p b s n) (natrec p b' s n)
  | natrec3 {p b s s' n} : Step env s s' → Step env (natrec p b s n) (natrec p b s' n)
  | natrec4 {p b s n n'} : Step env n n' → Step env (natrec p b s n) (natrec p b s n')
  | eq1 {A A' x y} : Step env A A' → Step env (eq A x y) (eq A' x y)
  | eq2 {A x x' y} : Step env x x' → Step env (eq A x y) (eq A x' y)
  | eq3 {A x y y'} : Step env y y' → Step env (eq A x y) (eq A x y')
  | refl1 {A A' x} : Step env A A' → Step env (refl A x) (refl A' x)
  | refl2 {A x x'} : Step env x x' → Step env (refl A x) (refl A x')
  | eqrec1 {A A' x p px y e} : Step env A A' → Step env (eqrec A x p px y e) (eqrec A' x p px y e)
  | eqrec2 {A x x' p px y e} : Step env x x' → Step env (eqrec A x p px y e) (eqrec A x' p px y e)
  | eqrec3 {A x p p' px y e} : Step env p p' → Step env (eqrec A x p px y e) (eqrec A x p' px y e)
  | eqrec4 {A x p px px' y e} : Step env px px' → Step env (eqrec A x p px y e) (eqrec A x p px' y e)
  | eqrec5 {A x p px y y' e} : Step env y y' → Step env (eqrec A x p px y e) (eqrec A x p px y' e)
  | eqrec6 {A x p px y e e'} : Step env e e' → Step env (eqrec A x p px y e) (eqrec A x p px y e')

/-- Multi-step reduction (reflexive-transitive closure of `Step`). -/
inductive Red (env : Env) : Tm → Tm → Prop where
  | refl {t} : Red env t t
  | tail {t u v} : Red env t u → Step env u v → Red env t v

/-- Definitional equality: the equivalence closure of `Step` (untyped conversion). -/
inductive Conv (env : Env) : Tm → Tm → Prop where
  | refl {t} : Conv env t t
  | step {t u} : Step env t u → Conv env t u
  | symm {t u} : Conv env t u → Conv env u t
  | trans {t u v} : Conv env t u → Conv env u v → Conv env t v

/-! ## Declarative typing

`HasType env Γ t A`. Universes are predicative and non-cumulative, as in the Rust
binary (`Type u : Type (u+1)`, `Pi` at `max`, `Eq A x y` at the level of `A`).
`NatRec` eliminates into any `Type u` (large elimination); `EqRec` is transport
along a non-dependent motive `p : A → Type u`.
The conversion rule is *untyped* (`Conv`, no well-typedness premise on the target),
the convention of reduction-based kernels; see TT_MODEL_GAP.md. -/

inductive HasType (env : Env) : Ctx → Tm → Tm → Prop where
  | type {Γ u} : HasType env Γ (type u) (type (u + 1))
  | var {Γ i A} : Γ[i]? = some A → HasType env Γ (var i) (A.lift (i + 1))
  | const {Γ c T d} : env[c]? = some (T, d) → HasType env Γ (const c) T
  | nat {Γ} : HasType env Γ nat (type 0)
  | zero {Γ} : HasType env Γ zero nat
  | succ {Γ n} : HasType env Γ n nat → HasType env Γ (succ n) nat
  | pi {Γ A B u v} : HasType env Γ A (type u) → HasType env (A :: Γ) B (type v) →
      HasType env Γ (pi A B) (type (max u v))
  | lam {Γ A b B u} : HasType env Γ A (type u) → HasType env (A :: Γ) b B →
      HasType env Γ (lam A b) (pi A B)
  | app {Γ f a A B} : HasType env Γ f (pi A B) → HasType env Γ a A →
      HasType env Γ (app f a) (inst B a)
  | natrec {Γ p b s n u} : HasType env Γ p (pi nat (type u)) →
      HasType env Γ b (app p zero) →
      HasType env Γ s (pi nat (pi (app (p.lift 1) (var 0)) (app (p.lift 2) (succ (var 1))))) →
      HasType env Γ n nat →
      HasType env Γ (natrec p b s n) (app p n)
  | eq {Γ A x y u} : HasType env Γ A (type u) → HasType env Γ x A → HasType env Γ y A →
      HasType env Γ (eq A x y) (type u)
  | refl {Γ A x u} : HasType env Γ A (type u) → HasType env Γ x A →
      HasType env Γ (refl A x) (eq A x x)
  | eqrec {Γ A x p px y e u v} : HasType env Γ A (type u) → HasType env Γ x A →
      HasType env Γ y A → HasType env Γ p (pi A (type v)) →
      HasType env Γ px (app p x) → HasType env Γ e (eq A x y) →
      HasType env Γ (eqrec A x p px y e) (app p y)
  | conv {Γ t A B} : HasType env Γ t A → Conv env A B → HasType env Γ t B

/-- A well-formed program: every definition's type is a type and its body has that
type, each checked against the definitions before it (so `defs` is acyclic). -/
inductive WfEnv : Env → Prop where
  | nil : WfEnv []
  | snoc {env T d u} : WfEnv env → HasType env [] T (type u) → HasType env [] d T →
      WfEnv (env ++ [(T, d)])

end TT

/-! # Part 1 (metatheory) -/

namespace TT
open Tm

/-! # 1. Substitution algebra -/

theorem upRen_upRen (ξ ζ : Nat → Nat) (i : Nat) :
    upRen ζ (upRen ξ i) = upRen (fun j => ζ (ξ j)) i := by
  cases i <;> rfl

theorem ren_ren (t : Tm) : ∀ (ξ ζ : Nat → Nat), (t.ren ξ).ren ζ = t.ren (fun i => ζ (ξ i)) := by
  induction t <;> intros <;> simp [Tm.ren, *, upRen_upRen]

theorem upSub_upRen (σ : Nat → Tm) (ξ : Nat → Nat) (i : Nat) :
    upSub σ (upRen ξ i) = upSub (fun j => σ (ξ j)) i := by
  cases i <;> rfl

theorem ren_subst (t : Tm) : ∀ (ξ : Nat → Nat) (σ : Nat → Tm),
    (t.ren ξ).subst σ = t.subst (fun i => σ (ξ i)) := by
  induction t <;> intros <;> simp [Tm.ren, Tm.subst, *, upSub_upRen]

theorem upSub_ren (σ : Nat → Tm) (ξ : Nat → Nat) (i : Nat) :
    (upSub σ i).ren (upRen ξ) = upSub (fun j => (σ j).ren ξ) i := by
  cases i with
  | zero => rfl
  | succ i => simp only [upSub, ren_ren]; rfl

theorem subst_ren (t : Tm) : ∀ (σ : Nat → Tm) (ξ : Nat → Nat),
    (t.subst σ).ren ξ = t.subst (fun i => (σ i).ren ξ) := by
  induction t <;> intros <;> simp [Tm.ren, Tm.subst, *, upSub_ren]

theorem upSub_subst (σ τ : Nat → Tm) (i : Nat) :
    (upSub σ i).subst (upSub τ) = upSub (fun j => (σ j).subst τ) i := by
  cases i with
  | zero => rfl
  | succ i => simp only [upSub, ren_subst, subst_ren]

theorem subst_subst (t : Tm) : ∀ (σ τ : Nat → Tm),
    (t.subst σ).subst τ = t.subst (fun i => (σ i).subst τ) := by
  induction t <;> intros <;> simp [Tm.subst, *, upSub_subst]

theorem upSub_var : upSub var = var := by
  funext i; cases i <;> rfl

theorem subst_var (t : Tm) : t.subst var = t := by
  induction t <;> simp [Tm.subst, *, upSub_var]

theorem upSub_var_ren (ξ : Nat → Nat) :
    upSub (fun j => var (ξ j)) = fun i => var (upRen ξ i) := by
  funext i; cases i <;> rfl

theorem ren_eq_subst (t : Tm) : ∀ (ξ : Nat → Nat), t.ren ξ = t.subst (fun i => var (ξ i)) := by
  induction t <;> intros <;> simp [Tm.ren, Tm.subst, *, upSub_var_ren]

theorem subst_ext {σ τ : Nat → Tm} (h : ∀ i, σ i = τ i) (t : Tm) : t.subst σ = t.subst τ := by
  have : σ = τ := funext h
  subst this; rfl

theorem ren_ext {ξ ζ : Nat → Nat} (h : ∀ i, ξ i = ζ i) (t : Tm) : t.ren ξ = t.ren ζ := by
  have : ξ = ζ := funext h
  subst this; rfl

theorem ren_id (t : Tm) : t.ren (fun i => i) = t := by
  rw [ren_eq_subst]; exact subst_var t

/-- `(inst b a).subst σ = inst (b.subst (upSub σ)) (a.subst σ)` -/
theorem inst_subst (b a : Tm) (σ : Nat → Tm) :
    (inst b a).subst σ = inst (b.subst (upSub σ)) (a.subst σ) := by
  simp only [inst, subst_subst]
  apply subst_ext; intro i
  cases i with
  | zero => rfl
  | succ i => simp only [scons, Tm.subst, upSub, ren_subst]; exact (subst_var _).symm

theorem inst_ren (b a : Tm) (ξ : Nat → Nat) :
    (inst b a).ren ξ = inst (b.ren (upRen ξ)) (a.ren ξ) := by
  rw [ren_eq_subst, inst_subst, ren_eq_subst b, ren_eq_subst a]
  congr 1
  rw [upSub_var_ren]

theorem lift_inst (t a : Tm) : inst (t.lift 1) a = t := by
  simp only [inst, Tm.lift, ren_subst]; exact subst_var t

theorem lift_subst_upSub (t : Tm) (σ : Nat → Tm) :
    (t.lift 1).subst (upSub σ) = (t.subst σ).lift 1 := by
  simp only [Tm.lift, ren_subst, subst_ren]; rfl

theorem lift2_subst_upSub2 (t : Tm) (σ : Nat → Tm) :
    (t.lift 2).subst (upSub (upSub σ)) = (t.subst σ).lift 2 := by
  simp only [Tm.lift, ren_subst, subst_ren]
  apply subst_ext; intro i; simp only [upSub, ren_ren]

theorem lift_ren_upRen (t : Tm) (ξ : Nat → Nat) :
    (t.lift 1).ren (upRen ξ) = (t.ren ξ).lift 1 := by
  simp only [Tm.lift, ren_ren]; rfl

theorem lift2_ren_upRen2 (t : Tm) (ξ : Nat → Nat) :
    (t.lift 2).ren (upRen (upRen ξ)) = (t.ren ξ).lift 2 := by
  simp only [Tm.lift, ren_ren]; rfl

theorem lift2_inst_up (p n : Tm) : (p.lift 2).subst (upSub (scons n var)) = p.lift 1 := by
  simp only [Tm.lift, ren_subst]; rw [ren_eq_subst]; apply subst_ext; intro i; rfl

theorem lift_lift (t : Tm) (j k : Nat) : (t.lift j).lift k = t.lift (j + k) := by
  simp only [Tm.lift, ren_ren]; apply ren_ext; intro i; omega

/-! ## Closedness -/

/-- `Cl k t`: every free variable of `t` is `< k`. -/
def Cl : Nat → Tm → Prop
  | _, type _ => True
  | k, var i => i < k
  | _, const _ => True
  | k, pi A B => Cl k A ∧ Cl (k+1) B
  | k, lam A b => Cl k A ∧ Cl (k+1) b
  | k, app f a => Cl k f ∧ Cl k a
  | _, nat => True
  | _, zero => True
  | k, succ n => Cl k n
  | k, natrec p b s n => Cl k p ∧ Cl k b ∧ Cl k s ∧ Cl k n
  | k, eq A x y => Cl k A ∧ Cl k x ∧ Cl k y
  | k, refl A x => Cl k A ∧ Cl k x
  | k, eqrec A x p px y e => Cl k A ∧ Cl k x ∧ Cl k p ∧ Cl k px ∧ Cl k y ∧ Cl k e

theorem upSub_agree {σ τ : Nat → Tm} {k : Nat} (h : ∀ i, i < k → σ i = τ i) :
    ∀ i, i < k + 1 → upSub σ i = upSub τ i := by
  intro i hi
  cases i with
  | zero => rfl
  | succ i => simp only [upSub]; rw [h i (by omega)]

theorem subst_cl (t : Tm) : ∀ (k : Nat) (σ τ : Nat → Tm), Cl k t →
    (∀ i, i < k → σ i = τ i) → t.subst σ = t.subst τ := by
  induction t with
  | type => intros; rfl
  | var i => intro k σ τ hc h; exact h i hc
  | const => intros; rfl
  | nat => intros; rfl
  | zero => intros; rfl
  | pi A B ihA ihB =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihA k σ τ hc.1 h, ihB (k+1) _ _ hc.2 (upSub_agree h)]
  | lam A B ihA ihB =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihA k σ τ hc.1 h, ihB (k+1) _ _ hc.2 (upSub_agree h)]
  | app f a ihf iha =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihf k σ τ hc.1 h, iha k σ τ hc.2 h]
  | succ n ih =>
    intro k σ τ hc h; simp only [Tm.subst]; rw [ih k σ τ hc h]
  | natrec p b s n ihp ihb ihs ihn =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihp k σ τ hc.1 h, ihb k σ τ hc.2.1 h, ihs k σ τ hc.2.2.1 h, ihn k σ τ hc.2.2.2 h]
  | eq A x y ihA ihx ihy =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihA k σ τ hc.1 h, ihx k σ τ hc.2.1 h, ihy k σ τ hc.2.2 h]
  | refl A x ihA ihx =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihA k σ τ hc.1 h, ihx k σ τ hc.2 h]
  | eqrec A x p px y e ihA ihx ihp ihpx ihy ihe =>
    intro k σ τ hc h; simp only [Tm.subst]
    rw [ihA k σ τ hc.1 h, ihx k σ τ hc.2.1 h, ihp k σ τ hc.2.2.1 h, ihpx k σ τ hc.2.2.2.1 h,
      ihy k σ τ hc.2.2.2.2.1 h, ihe k σ τ hc.2.2.2.2.2 h]

theorem cl_subst {t : Tm} (h : Cl 0 t) (σ : Nat → Tm) : t.subst σ = t := by
  rw [subst_cl t 0 σ var h (fun i hi => absurd hi (Nat.not_lt_zero i)), subst_var]

theorem cl_ren {t : Tm} (h : Cl 0 t) (ξ : Nat → Nat) : t.ren ξ = t := by
  rw [ren_eq_subst]; exact cl_subst h _

/-- Every definition (type and body) in the environment is a closed term. -/
def EnvClosed (env : Env) : Prop :=
  ∀ (c : Nat) (T d : Tm), env[c]? = some (T, d) → Cl 0 T ∧ Cl 0 d

/-! # 2. Confluence -/

/-! ## Red / Conv closure lemmas -/

theorem red_trans {env : Env} {t u v : Tm} (h1 : Red env t u) (h2 : Red env u v) : Red env t v := by
  induction h2 with
  | refl => exact h1
  | tail _ s ih => exact Red.tail ih s

theorem red_single {env : Env} {t u : Tm} (s : Step env t u) : Red env t u := Red.tail Red.refl s

theorem red_congr {env : Env} (f : Tm → Tm) (hf : ∀ a b, Step env a b → Step env (f a) (f b))
    {a b : Tm} (h : Red env a b) : Red env (f a) (f b) := by
  induction h with
  | refl => exact Red.refl
  | tail _ s ih => exact Red.tail ih (hf _ _ s)

theorem conv_congr {env : Env} (f : Tm → Tm) (hf : ∀ a b, Step env a b → Step env (f a) (f b))
    {a b : Tm} (h : Conv env a b) : Conv env (f a) (f b) := by
  induction h with
  | refl => exact Conv.refl
  | step s => exact Conv.step (hf _ _ s)
  | symm _ ih => exact Conv.symm ih
  | trans _ _ ih1 ih2 => exact Conv.trans ih1 ih2

theorem red_conv {env : Env} {t u : Tm} (h : Red env t u) : Conv env t u := by
  induction h with
  | refl => exact Conv.refl
  | tail _ s ih => exact Conv.trans ih (Conv.step s)

theorem red_pi {env : Env} {A A' B B' : Tm} (h1 : Red env A A') (h2 : Red env B B') :
    Red env (pi A B) (pi A' B') :=
  red_trans (red_congr (fun X => pi X B) (fun _ _ s => Step.piL s) h1)
    (red_congr (fun X => pi A' X) (fun _ _ s => Step.piR s) h2)

theorem red_lam {env : Env} {A A' B B' : Tm} (h1 : Red env A A') (h2 : Red env B B') :
    Red env (lam A B) (lam A' B') :=
  red_trans (red_congr (fun X => lam X B) (fun _ _ s => Step.lamL s) h1)
    (red_congr (fun X => lam A' X) (fun _ _ s => Step.lamR s) h2)

theorem red_app {env : Env} {A A' B B' : Tm} (h1 : Red env A A') (h2 : Red env B B') :
    Red env (app A B) (app A' B') :=
  red_trans (red_congr (fun X => app X B) (fun _ _ s => Step.appL s) h1)
    (red_congr (fun X => app A' X) (fun _ _ s => Step.appR s) h2)

theorem red_succ {env : Env} {n n' : Tm} (h : Red env n n') : Red env (succ n) (succ n') :=
  red_congr succ (fun _ _ s => Step.succ s) h

theorem red_natrec {env : Env} {p p' b b' s s' n n' : Tm} (h1 : Red env p p') (h2 : Red env b b')
    (h3 : Red env s s') (h4 : Red env n n') : Red env (natrec p b s n) (natrec p' b' s' n') :=
  red_trans (red_congr (fun X => natrec X b s n) (fun _ _ s => Step.natrec1 s) h1) <|
  red_trans (red_congr (fun X => natrec p' X s n) (fun _ _ s => Step.natrec2 s) h2) <|
  red_trans (red_congr (fun X => natrec p' b' X n) (fun _ _ s => Step.natrec3 s) h3)
    (red_congr (fun X => natrec p' b' s' X) (fun _ _ s => Step.natrec4 s) h4)

theorem red_eq {env : Env} {A A' x x' y y' : Tm} (h1 : Red env A A') (h2 : Red env x x')
    (h3 : Red env y y') : Red env (eq A x y) (eq A' x' y') :=
  red_trans (red_congr (fun X => eq X x y) (fun _ _ s => Step.eq1 s) h1) <|
  red_trans (red_congr (fun X => eq A' X y) (fun _ _ s => Step.eq2 s) h2)
    (red_congr (fun X => eq A' x' X) (fun _ _ s => Step.eq3 s) h3)

theorem red_refl {env : Env} {A A' x x' : Tm} (h1 : Red env A A') (h2 : Red env x x') :
    Red env (refl A x) (refl A' x') :=
  red_trans (red_congr (fun X => refl X x) (fun _ _ s => Step.refl1 s) h1)
    (red_congr (fun X => refl A' X) (fun _ _ s => Step.refl2 s) h2)

theorem red_eqrec {env : Env} {A A' x x' p p' px px' y y' e e' : Tm} (h1 : Red env A A')
    (h2 : Red env x x') (h3 : Red env p p') (h4 : Red env px px') (h5 : Red env y y')
    (h6 : Red env e e') : Red env (eqrec A x p px y e) (eqrec A' x' p' px' y' e') :=
  red_trans (red_congr (fun X => eqrec X x p px y e) (fun _ _ s => Step.eqrec1 s) h1) <|
  red_trans (red_congr (fun X => eqrec A' X p px y e) (fun _ _ s => Step.eqrec2 s) h2) <|
  red_trans (red_congr (fun X => eqrec A' x' X px y e) (fun _ _ s => Step.eqrec3 s) h3) <|
  red_trans (red_congr (fun X => eqrec A' x' p' X y e) (fun _ _ s => Step.eqrec4 s) h4) <|
  red_trans (red_congr (fun X => eqrec A' x' p' px' X e) (fun _ _ s => Step.eqrec5 s) h5)
    (red_congr (fun X => eqrec A' x' p' px' y' X) (fun _ _ s => Step.eqrec6 s) h6)

/-! ## Parallel reduction -/

inductive Par (env : Env) : Tm → Tm → Prop where
  | type {u} : Par env (type u) (type u)
  | var {i} : Par env (var i) (var i)
  | const {c} : Par env (const c) (const c)
  | delta {c T d} : env[c]? = some (T, d) → Par env (const c) d
  | pi {A A' B B'} : Par env A A' → Par env B B' → Par env (pi A B) (pi A' B')
  | lam {A A' b b'} : Par env A A' → Par env b b' → Par env (lam A b) (lam A' b')
  | app {f f' a a'} : Par env f f' → Par env a a' → Par env (app f a) (app f' a')
  | nat : Par env nat nat
  | zero : Par env zero zero
  | succ {n n'} : Par env n n' → Par env (succ n) (succ n')
  | natrec {p p' b b' s s' n n'} : Par env p p' → Par env b b' → Par env s s' → Par env n n' →
      Par env (natrec p b s n) (natrec p' b' s' n')
  | eq {A A' x x' y y'} : Par env A A' → Par env x x' → Par env y y' →
      Par env (eq A x y) (eq A' x' y')
  | refl {A A' x x'} : Par env A A' → Par env x x' → Par env (refl A x) (refl A' x')
  | eqrec {A A' x x' p p' px px' y y' e e'} : Par env A A' → Par env x x' → Par env p p' →
      Par env px px' → Par env y y' → Par env e e' →
      Par env (eqrec A x p px y e) (eqrec A' x' p' px' y' e')
  | beta {A b b' a a'} : Par env b b' → Par env a a' → Par env (app (lam A b) a) (inst b' a')
  | natrecZero {p b b' s} : Par env b b' → Par env (natrec p b s zero) b'
  | natrecSucc {p p' b b' s s' n n'} : Par env p p' → Par env b b' → Par env s s' →
      Par env n n' → Par env (natrec p b s (succ n)) (app (app s' n') (natrec p' b' s' n'))
  | eqrecRefl {A x p px px' y A' x'} : Par env px px' →
      Par env (eqrec A x p px y (refl A' x')) px'

theorem par_rfl {env : Env} (t : Tm) : Par env t t := by
  induction t with
  | type => exact Par.type
  | var => exact Par.var
  | const => exact Par.const
  | pi _ _ h1 h2 => exact Par.pi h1 h2
  | lam _ _ h1 h2 => exact Par.lam h1 h2
  | app _ _ h1 h2 => exact Par.app h1 h2
  | nat => exact Par.nat
  | zero => exact Par.zero
  | succ _ h => exact Par.succ h
  | natrec _ _ _ _ h1 h2 h3 h4 => exact Par.natrec h1 h2 h3 h4
  | eq _ _ _ h1 h2 h3 => exact Par.eq h1 h2 h3
  | refl _ _ h1 h2 => exact Par.refl h1 h2
  | eqrec _ _ _ _ _ _ h1 h2 h3 h4 h5 h6 => exact Par.eqrec h1 h2 h3 h4 h5 h6

theorem step_par {env : Env} {t u : Tm} (h : Step env t u) : Par env t u := by
  induction h with
  | beta => exact Par.beta (par_rfl _) (par_rfl _)
  | delta h => exact Par.delta h
  | natrecZero => exact Par.natrecZero (par_rfl _)
  | natrecSucc => exact Par.natrecSucc (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _)
  | eqrecRefl => exact Par.eqrecRefl (par_rfl _)
  | piL _ ih => exact Par.pi ih (par_rfl _)
  | piR _ ih => exact Par.pi (par_rfl _) ih
  | lamL _ ih => exact Par.lam ih (par_rfl _)
  | lamR _ ih => exact Par.lam (par_rfl _) ih
  | appL _ ih => exact Par.app ih (par_rfl _)
  | appR _ ih => exact Par.app (par_rfl _) ih
  | succ _ ih => exact Par.succ ih
  | natrec1 _ ih => exact Par.natrec ih (par_rfl _) (par_rfl _) (par_rfl _)
  | natrec2 _ ih => exact Par.natrec (par_rfl _) ih (par_rfl _) (par_rfl _)
  | natrec3 _ ih => exact Par.natrec (par_rfl _) (par_rfl _) ih (par_rfl _)
  | natrec4 _ ih => exact Par.natrec (par_rfl _) (par_rfl _) (par_rfl _) ih
  | eq1 _ ih => exact Par.eq ih (par_rfl _) (par_rfl _)
  | eq2 _ ih => exact Par.eq (par_rfl _) ih (par_rfl _)
  | eq3 _ ih => exact Par.eq (par_rfl _) (par_rfl _) ih
  | refl1 _ ih => exact Par.refl ih (par_rfl _)
  | refl2 _ ih => exact Par.refl (par_rfl _) ih
  | eqrec1 _ ih => exact Par.eqrec ih (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _)
  | eqrec2 _ ih => exact Par.eqrec (par_rfl _) ih (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _)
  | eqrec3 _ ih => exact Par.eqrec (par_rfl _) (par_rfl _) ih (par_rfl _) (par_rfl _) (par_rfl _)
  | eqrec4 _ ih => exact Par.eqrec (par_rfl _) (par_rfl _) (par_rfl _) ih (par_rfl _) (par_rfl _)
  | eqrec5 _ ih => exact Par.eqrec (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _) ih (par_rfl _)
  | eqrec6 _ ih => exact Par.eqrec (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _) (par_rfl _) ih

theorem par_red {env : Env} {t u : Tm} (h : Par env t u) : Red env t u := by
  induction h with
  | type => exact Red.refl
  | var => exact Red.refl
  | const => exact Red.refl
  | delta h => exact red_single (Step.delta h)
  | pi _ _ h1 h2 => exact red_pi h1 h2
  | lam _ _ h1 h2 => exact red_lam h1 h2
  | app _ _ h1 h2 => exact red_app h1 h2
  | nat => exact Red.refl
  | zero => exact Red.refl
  | succ _ h => exact red_succ h
  | natrec _ _ _ _ h1 h2 h3 h4 => exact red_natrec h1 h2 h3 h4
  | eq _ _ _ h1 h2 h3 => exact red_eq h1 h2 h3
  | refl _ _ h1 h2 => exact red_refl h1 h2
  | eqrec _ _ _ _ _ _ h1 h2 h3 h4 h5 h6 => exact red_eqrec h1 h2 h3 h4 h5 h6
  | beta _ _ h1 h2 => exact Red.tail (red_app (red_lam Red.refl h1) h2) Step.beta
  | natrecZero _ h => exact red_trans (red_single Step.natrecZero) h
  | natrecSucc _ _ _ _ h1 h2 h3 h4 =>
    exact red_trans (red_single Step.natrecSucc) (red_app (red_app h3 h4) (red_natrec h1 h2 h3 h4))
  | eqrecRefl _ h => exact red_trans (red_single Step.eqrecRefl) h

theorem par_ren {env : Env} (hE : EnvClosed env) {t u : Tm} (h : Par env t u) :
    ∀ ξ : Nat → Nat, Par env (t.ren ξ) (u.ren ξ) := by
  induction h with
  | type => intro; exact Par.type
  | var => intro; exact Par.var
  | const => intro; exact Par.const
  | delta h => intro ξ; simp only [Tm.ren]; rw [cl_ren (hE _ _ _ h).2]; exact Par.delta h
  | pi _ _ h1 h2 => intro ξ; exact Par.pi (h1 _) (h2 _)
  | lam _ _ h1 h2 => intro ξ; exact Par.lam (h1 _) (h2 _)
  | app _ _ h1 h2 => intro ξ; exact Par.app (h1 _) (h2 _)
  | nat => intro; exact Par.nat
  | zero => intro; exact Par.zero
  | succ _ h => intro ξ; exact Par.succ (h _)
  | natrec _ _ _ _ h1 h2 h3 h4 => intro ξ; exact Par.natrec (h1 _) (h2 _) (h3 _) (h4 _)
  | eq _ _ _ h1 h2 h3 => intro ξ; exact Par.eq (h1 _) (h2 _) (h3 _)
  | refl _ _ h1 h2 => intro ξ; exact Par.refl (h1 _) (h2 _)
  | eqrec _ _ _ _ _ _ h1 h2 h3 h4 h5 h6 =>
    intro ξ; exact Par.eqrec (h1 _) (h2 _) (h3 _) (h4 _) (h5 _) (h6 _)
  | beta _ _ h1 h2 => intro ξ; rw [inst_ren]; exact Par.beta (h1 _) (h2 _)
  | natrecZero _ h => intro ξ; exact Par.natrecZero (h _)
  | natrecSucc _ _ _ _ h1 h2 h3 h4 => intro ξ; exact Par.natrecSucc (h1 _) (h2 _) (h3 _) (h4 _)
  | eqrecRefl _ h => intro ξ; exact Par.eqrecRefl (h _)

theorem par_upSub {env : Env} (hE : EnvClosed env) {σ τ : Nat → Tm}
    (h : ∀ i, Par env (σ i) (τ i)) : ∀ i, Par env (upSub σ i) (upSub τ i) := by
  intro i; cases i with
  | zero => exact Par.var
  | succ i => exact par_ren hE (h i) _

theorem par_subst {env : Env} (hE : EnvClosed env) {t u : Tm} (h : Par env t u) :
    ∀ σ τ : Nat → Tm, (∀ i, Par env (σ i) (τ i)) → Par env (t.subst σ) (u.subst τ) := by
  induction h with
  | type => intros; exact Par.type
  | var => intro σ τ h; exact h _
  | const => intros; exact Par.const
  | delta h => intros; simp only [Tm.subst]; rw [cl_subst (hE _ _ _ h).2]; exact Par.delta h
  | pi _ _ h1 h2 => intro σ τ h; exact Par.pi (h1 _ _ h) (h2 _ _ (par_upSub hE h))
  | lam _ _ h1 h2 => intro σ τ h; exact Par.lam (h1 _ _ h) (h2 _ _ (par_upSub hE h))
  | app _ _ h1 h2 => intro σ τ h; exact Par.app (h1 _ _ h) (h2 _ _ h)
  | nat => intros; exact Par.nat
  | zero => intros; exact Par.zero
  | succ _ h' => intro σ τ h; exact Par.succ (h' _ _ h)
  | natrec _ _ _ _ h1 h2 h3 h4 =>
    intro σ τ h; exact Par.natrec (h1 _ _ h) (h2 _ _ h) (h3 _ _ h) (h4 _ _ h)
  | eq _ _ _ h1 h2 h3 => intro σ τ h; exact Par.eq (h1 _ _ h) (h2 _ _ h) (h3 _ _ h)
  | refl _ _ h1 h2 => intro σ τ h; exact Par.refl (h1 _ _ h) (h2 _ _ h)
  | eqrec _ _ _ _ _ _ h1 h2 h3 h4 h5 h6 =>
    intro σ τ h
    exact Par.eqrec (h1 _ _ h) (h2 _ _ h) (h3 _ _ h) (h4 _ _ h) (h5 _ _ h) (h6 _ _ h)
  | beta _ _ h1 h2 =>
    intro σ τ h; rw [inst_subst]; exact Par.beta (h1 _ _ (par_upSub hE h)) (h2 _ _ h)
  | natrecZero _ h' => intro σ τ h; exact Par.natrecZero (h' _ _ h)
  | natrecSucc _ _ _ _ h1 h2 h3 h4 =>
    intro σ τ h; exact Par.natrecSucc (h1 _ _ h) (h2 _ _ h) (h3 _ _ h) (h4 _ _ h)
  | eqrecRefl _ h' => intro σ τ h; exact Par.eqrecRefl (h' _ _ h)

/-! ## Complete development (Takahashi) -/

def dev (env : Env) : Tm → Tm
  | type u => type u
  | var i => var i
  | const c => match env[c]? with
    | some (_, d) => d
    | none => const c
  | pi A B => pi (dev env A) (dev env B)
  | lam A b => lam (dev env A) (dev env b)
  | app (lam _ b) a => inst (dev env b) (dev env a)
  | app f a => app (dev env f) (dev env a)
  | nat => nat
  | zero => zero
  | succ n => succ (dev env n)
  | natrec _ b _ zero => dev env b
  | natrec p b s (succ n) =>
      app (app (dev env s) (dev env n)) (natrec (dev env p) (dev env b) (dev env s) (dev env n))
  | natrec p b s n => natrec (dev env p) (dev env b) (dev env s) (dev env n)
  | eq A x y => eq (dev env A) (dev env x) (dev env y)
  | refl A x => refl (dev env A) (dev env x)
  | eqrec _ _ _ px _ (refl _ _) => dev env px
  | eqrec A x p px y e =>
      eqrec (dev env A) (dev env x) (dev env p) (dev env px) (dev env y) (dev env e)

theorem dev_app_other {env : Env} {f : Tm} (a : Tm) (hf : ∀ A b, f ≠ lam A b) :
    dev env (app f a) = app (dev env f) (dev env a) := by
  cases f <;> simp_all [dev]

theorem dev_natrec_other {env : Env} {n : Tm} (p b s : Tm) (h0 : n ≠ zero) (hs : ∀ m, n ≠ succ m) :
    dev env (natrec p b s n) = natrec (dev env p) (dev env b) (dev env s) (dev env n) := by
  cases n <;> simp_all [dev]

theorem dev_eqrec_other {env : Env} {e : Tm} (A x p px y : Tm) (he : ∀ A' x', e ≠ refl A' x') :
    dev env (eqrec A x p px y e) =
      eqrec (dev env A) (dev env x) (dev env p) (dev env px) (dev env y) (dev env e) := by
  cases e <;> simp_all [dev]

theorem par_lam_inv {env : Env} {A b X : Tm} (h : Par env (lam A b) X) :
    ∃ A' b', X = lam A' b' ∧ Par env A A' ∧ Par env b b' := by
  cases h with
  | lam h1 h2 => exact ⟨_, _, rfl, h1, h2⟩

theorem par_zero_inv {env : Env} {X : Tm} (h : Par env zero X) : X = zero := by
  cases h; rfl

theorem par_succ_inv {env : Env} {n X : Tm} (h : Par env (succ n) X) :
    ∃ n', X = succ n' ∧ Par env n n' := by
  cases h with
  | succ h => exact ⟨_, rfl, h⟩

theorem par_refl_inv {env : Env} {A x X : Tm} (h : Par env (refl A x) X) :
    ∃ A' x', X = refl A' x' ∧ Par env A A' ∧ Par env x x' := by
  cases h with
  | refl h1 h2 => exact ⟨_, _, rfl, h1, h2⟩

/-- Triangle property: every parallel reduct reduces in parallel to the complete development. -/
theorem par_dev {env : Env} (hE : EnvClosed env) {t u : Tm} (h : Par env t u) :
    Par env u (dev env t) := by
  induction h with
  | type => exact Par.type
  | var => exact Par.var
  | @const c =>
    cases hc : env[c]? with
    | none => simp only [dev, hc]; exact Par.const
    | some p => obtain ⟨T, d⟩ := p; simp only [dev, hc]; exact Par.delta hc
  | delta hc => simp only [dev, hc]; exact par_rfl _
  | pi _ _ h1 h2 => exact Par.pi h1 h2
  | lam _ _ h1 h2 => exact Par.lam h1 h2
  | @app f f' a a' hf _ ihf iha =>
    by_cases hl : ∃ A b, f = lam A b
    · obtain ⟨A, b, rfl⟩ := hl
      obtain ⟨A', b', rfl, _, _⟩ := par_lam_inv hf
      simp only [dev] at ihf ⊢
      obtain ⟨A'', b'', he, _, hb⟩ := par_lam_inv ihf
      cases he
      exact Par.beta hb iha
    · have hf' : ∀ A b, f ≠ lam A b := fun A b he => hl ⟨A, b, he⟩
      rw [dev_app_other a hf']
      exact Par.app ihf iha
  | nat => exact Par.nat
  | zero => exact Par.zero
  | succ _ h => exact Par.succ h
  | @natrec p p' b b' s s' n n' _ _ _ hn ihp ihb ihs ihn =>
    by_cases h0 : n = zero
    · subst h0
      have := par_zero_inv hn; subst this
      simp only [dev]
      exact Par.natrecZero ihb
    · by_cases hs : ∃ m, n = succ m
      · obtain ⟨m, rfl⟩ := hs
        obtain ⟨m', rfl, _⟩ := par_succ_inv hn
        simp only [dev] at ihn ⊢
        obtain ⟨m'', he, hm⟩ := par_succ_inv ihn
        cases he
        exact Par.natrecSucc ihp ihb ihs hm
      · have hs' : ∀ m, n ≠ succ m := fun m he => hs ⟨m, he⟩
        rw [dev_natrec_other p b s h0 hs']
        exact Par.natrec ihp ihb ihs ihn
  | eq _ _ _ h1 h2 h3 => exact Par.eq h1 h2 h3
  | refl _ _ h1 h2 => exact Par.refl h1 h2
  | @eqrec A A' x x' p p' px px' y y' e e' _ _ _ _ _ he ihA ihx ihp ihpx ihy ihe =>
    by_cases hr : ∃ A1 x1, e = refl A1 x1
    · obtain ⟨A1, x1, rfl⟩ := hr
      obtain ⟨A2, x2, rfl, _, _⟩ := par_refl_inv he
      simp only [dev]
      exact Par.eqrecRefl ihpx
    · have hr' : ∀ A1 x1, e ≠ refl A1 x1 := fun A1 x1 h => hr ⟨A1, x1, h⟩
      rw [dev_eqrec_other A x p px y hr']
      exact Par.eqrec ihA ihx ihp ihpx ihy ihe
  | beta _ _ ihb iha =>
    simp only [dev]
    exact par_subst hE ihb _ _ (fun i => by cases i <;> first | exact iha | exact Par.var)
  | natrecZero _ ih => simp only [dev]; exact ih
  | natrecSucc _ _ _ _ ihp ihb ihs ihn =>
    simp only [dev]; exact Par.app (Par.app ihs ihn) (Par.natrec ihp ihb ihs ihn)
  | eqrecRefl _ ih => simp only [dev]; exact ih

theorem par_diamond {env : Env} (hE : EnvClosed env) {t u v : Tm} (h1 : Par env t u)
    (h2 : Par env t v) : ∃ w, Par env u w ∧ Par env v w :=
  ⟨dev env t, par_dev hE h1, par_dev hE h2⟩

theorem par_strip {env : Env} (hE : EnvClosed env) {t u v : Tm} (h1 : Par env t u)
    (h2 : Red env t v) : ∃ w, Red env u w ∧ Par env v w := by
  induction h2 with
  | refl => exact ⟨u, Red.refl, h1⟩
  | tail _ s ih =>
    obtain ⟨w0, hr, hp⟩ := ih
    obtain ⟨w, hw1, hw2⟩ := par_diamond hE hp (step_par s)
    exact ⟨w, red_trans hr (par_red hw1), hw2⟩

/-- Church–Rosser for `Red` (environments with closed definitions). -/
theorem red_confluent {env : Env} (hE : EnvClosed env) {t u v : Tm} (h1 : Red env t u)
    (h2 : Red env t v) : ∃ w, Red env u w ∧ Red env v w := by
  induction h1 with
  | refl => exact ⟨v, h2, Red.refl⟩
  | tail _ s ih =>
    obtain ⟨w0, hu, hv⟩ := ih
    obtain ⟨w, hw1, hw2⟩ := par_strip hE (step_par s) hu
    exact ⟨w, hw1, red_trans hv (par_red hw2)⟩

theorem conv_joinable {env : Env} (hE : EnvClosed env) {t u : Tm} (h : Conv env t u) :
    ∃ w, Red env t w ∧ Red env u w := by
  induction h with
  | refl => exact ⟨_, Red.refl, Red.refl⟩
  | step s => exact ⟨_, red_single s, Red.refl⟩
  | symm _ ih => obtain ⟨w, h1, h2⟩ := ih; exact ⟨w, h2, h1⟩
  | trans _ _ ih1 ih2 =>
    obtain ⟨w1, h1, h2⟩ := ih1
    obtain ⟨w2, h3, h4⟩ := ih2
    obtain ⟨w, h5, h6⟩ := red_confluent hE h2 h3
    exact ⟨w, red_trans h1 h5, red_trans h4 h6⟩

theorem conv_iff_joinable {env : Env} (hE : EnvClosed env) {t u : Tm} :
    Conv env t u ↔ ∃ w, Red env t w ∧ Red env u w := by
  constructor
  · exact conv_joinable hE
  · rintro ⟨w, h1, h2⟩; exact Conv.trans (red_conv h1) (Conv.symm (red_conv h2))

/-! ## Closedness of definitions is necessary: a formal counterexample

With an *open* definition body, `Step` is not confluent and `Conv` relates every pair of
terms (in particular distinct canonical heads). So target 2/3 need `EnvClosed env`
(implied by `WfEnv env`, see `wf_envClosed`). -/

theorem red_of_normal {env : Env} {t w : Tm} (hn : ∀ x, ¬ Step env t x) (h : Red env t w) :
    w = t := by
  induction h with
  | refl => rfl
  | tail _ s ih => subst ih; exact absurd s (hn _)

/-- In `env = [(nat, var 0)]`, `var 0` and `zero` are both reducts of one term and both
normal, so `Red` is not confluent. -/
theorem open_env_not_confluent :
    ¬ (∀ t u v : Tm, Red [(nat, var 0)] t u → Red [(nat, var 0)] t v →
        ∃ w, Red [(nat, var 0)] u w ∧ Red [(nat, var 0)] v w) := by
  intro hc
  have h1 : Red [(nat, var 0)] (app (lam nat (const 0)) zero) (var 0) :=
    Red.tail (red_single (Step.beta (A := nat) (b := const 0) (a := zero)))
      (Step.delta (T := nat) rfl)
  have h2 : Red [(nat, var 0)] (app (lam nat (const 0)) zero) zero :=
    Red.tail (red_single (Step.appL (Step.lamR (Step.delta (T := nat) rfl))))
      (Step.beta (A := nat) (b := var 0) (a := zero))
  obtain ⟨w, hw1, hw2⟩ := hc _ _ _ h1 h2
  have e1 := red_of_normal (fun x s => by cases s) hw1
  have e2 := red_of_normal (fun x s => by cases s) hw2
  rw [e1] at e2; cases e2

/-- ... and `Conv` even identifies `nat` with `pi nat nat` there. -/
theorem open_env_conv_nat_pi : Conv [(nat, var 0)] nat (pi nat nat) := by
  have key : ∀ a, Conv [(nat, var 0)] (var 0) a := by
    intro a
    have h1 : Red [(nat, var 0)] (app (lam nat (const 0)) a) (var 0) :=
      Red.tail (red_single (Step.beta (A := nat) (b := const 0) (a := a)))
        (Step.delta (T := nat) rfl)
    have h2 : Red [(nat, var 0)] (app (lam nat (const 0)) a) a :=
      Red.tail (red_single (Step.appL (Step.lamR (Step.delta (T := nat) rfl))))
        (Step.beta (A := nat) (b := var 0) (a := a))
    exact Conv.trans (Conv.symm (red_conv h1)) (red_conv h2)
  exact Conv.trans (Conv.symm (key nat)) (key (pi nat nat))

/-! # 3. Head lemmas (injectivity and distinctness of rigid heads) -/

theorem red_type_inv {env : Env} {u : Nat} {X : Tm} (h : Red env (type u) X) : X = type u :=
  red_of_normal (fun _ s => by cases s) h

theorem red_var_inv {env : Env} {i : Nat} {X : Tm} (h : Red env (var i) X) : X = var i :=
  red_of_normal (fun _ s => by cases s) h

theorem red_pi_inv {env : Env} {A B X : Tm} (h : Red env (pi A B) X) :
    ∃ A' B', X = pi A' B' ∧ Red env A A' ∧ Red env B B' := by
  induction h with
  | refl => exact ⟨_, _, rfl, Red.refl, Red.refl⟩
  | tail _ s ih =>
    obtain ⟨A', B', rfl, h1, h2⟩ := ih
    cases s with
    | piL s => exact ⟨_, _, rfl, Red.tail h1 s, h2⟩
    | piR s => exact ⟨_, _, rfl, h1, Red.tail h2 s⟩

theorem red_lam_inv {env : Env} {A B X : Tm} (h : Red env (lam A B) X) :
    ∃ A' B', X = lam A' B' ∧ Red env A A' ∧ Red env B B' := by
  induction h with
  | refl => exact ⟨_, _, rfl, Red.refl, Red.refl⟩
  | tail _ s ih =>
    obtain ⟨A', B', rfl, h1, h2⟩ := ih
    cases s with
    | lamL s => exact ⟨_, _, rfl, Red.tail h1 s, h2⟩
    | lamR s => exact ⟨_, _, rfl, h1, Red.tail h2 s⟩

theorem red_succ_inv {env : Env} {n X : Tm} (h : Red env (succ n) X) :
    ∃ n', X = succ n' ∧ Red env n n' := by
  induction h with
  | refl => exact ⟨_, rfl, Red.refl⟩
  | tail _ s ih =>
    obtain ⟨n', rfl, h1⟩ := ih
    cases s with
    | succ s => exact ⟨_, rfl, Red.tail h1 s⟩

theorem red_eq_inv {env : Env} {A x y X : Tm} (h : Red env (eq A x y) X) :
    ∃ A' x' y', X = eq A' x' y' ∧ Red env A A' ∧ Red env x x' ∧ Red env y y' := by
  induction h with
  | refl => exact ⟨_, _, _, rfl, Red.refl, Red.refl, Red.refl⟩
  | tail _ s ih =>
    obtain ⟨A', x', y', rfl, h1, h2, h3⟩ := ih
    cases s with
    | eq1 s => exact ⟨_, _, _, rfl, Red.tail h1 s, h2, h3⟩
    | eq2 s => exact ⟨_, _, _, rfl, h1, Red.tail h2 s, h3⟩
    | eq3 s => exact ⟨_, _, _, rfl, h1, h2, Red.tail h3 s⟩

theorem red_refl_inv {env : Env} {A x X : Tm} (h : Red env (refl A x) X) :
    ∃ A' x', X = refl A' x' ∧ Red env A A' ∧ Red env x x' := by
  induction h with
  | refl => exact ⟨_, _, rfl, Red.refl, Red.refl⟩
  | tail _ s ih =>
    obtain ⟨A', x', rfl, h1, h2⟩ := ih
    cases s with
    | refl1 s => exact ⟨_, _, rfl, Red.tail h1 s, h2⟩
    | refl2 s => exact ⟨_, _, rfl, h1, Red.tail h2 s⟩

theorem joinable_conv {env : Env} {t u w : Tm} (h1 : Red env t w) (h2 : Red env u w) :
    Conv env t u := Conv.trans (red_conv h1) (Conv.symm (red_conv h2))

theorem pi_inj {env : Env} (hE : EnvClosed env) {A B A' B' : Tm}
    (h : Conv env (pi A B) (pi A' B')) : Conv env A A' ∧ Conv env B B' := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  obtain ⟨A1, B1, rfl, a1, b1⟩ := red_pi_inv h1
  obtain ⟨A2, B2, he, a2, b2⟩ := red_pi_inv h2
  cases he
  exact ⟨joinable_conv a1 a2, joinable_conv b1 b2⟩

theorem lam_inj {env : Env} (hE : EnvClosed env) {A B A' B' : Tm}
    (h : Conv env (lam A B) (lam A' B')) : Conv env A A' ∧ Conv env B B' := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  obtain ⟨A1, B1, rfl, a1, b1⟩ := red_lam_inv h1
  obtain ⟨A2, B2, he, a2, b2⟩ := red_lam_inv h2
  cases he
  exact ⟨joinable_conv a1 a2, joinable_conv b1 b2⟩

theorem eq_inj {env : Env} (hE : EnvClosed env) {A x y A' x' y' : Tm}
    (h : Conv env (eq A x y) (eq A' x' y')) :
    Conv env A A' ∧ Conv env x x' ∧ Conv env y y' := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  obtain ⟨A1, x1, y1, rfl, a1, b1, c1⟩ := red_eq_inv h1
  obtain ⟨A2, x2, y2, he, a2, b2, c2⟩ := red_eq_inv h2
  cases he
  exact ⟨joinable_conv a1 a2, joinable_conv b1 b2, joinable_conv c1 c2⟩

theorem refl_inj {env : Env} (hE : EnvClosed env) {A x A' x' : Tm}
    (h : Conv env (refl A x) (refl A' x')) : Conv env A A' ∧ Conv env x x' := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  obtain ⟨A1, x1, rfl, a1, b1⟩ := red_refl_inv h1
  obtain ⟨A2, x2, he, a2, b2⟩ := red_refl_inv h2
  cases he
  exact ⟨joinable_conv a1 a2, joinable_conv b1 b2⟩

theorem succ_inj {env : Env} (hE : EnvClosed env) {n n' : Tm}
    (h : Conv env (succ n) (succ n')) : Conv env n n' := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  obtain ⟨m1, rfl, a1⟩ := red_succ_inv h1
  obtain ⟨m2, he, a2⟩ := red_succ_inv h2
  cases he
  exact joinable_conv a1 a2

theorem type_inj {env : Env} (hE : EnvClosed env) {u v : Nat}
    (h : Conv env (type u) (type v)) : u = v := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  have e1 := red_type_inv h1
  have e2 := red_type_inv h2
  rw [e1] at e2; cases e2; rfl

theorem var_inj {env : Env} (hE : EnvClosed env) {i j : Nat}
    (h : Conv env (var i) (var j)) : i = j := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  have e1 := red_var_inv h1
  have e2 := red_var_inv h2
  rw [e1] at e2; cases e2; rfl

/-- Head constructor tag. -/
def hd : Tm → Nat
  | type _ => 0
  | var _ => 1
  | const _ => 2
  | pi _ _ => 3
  | lam _ _ => 4
  | app _ _ => 5
  | nat => 6
  | zero => 7
  | succ _ => 8
  | natrec _ _ _ _ => 9
  | eq _ _ _ => 10
  | refl _ _ => 11
  | eqrec _ _ _ _ _ _ => 12

/-- Rigid heads: the canonical forms `type, pi, lam, nat, zero, succ, eq, refl`, plus `var`.
None of them is a redex, and they only reduce by congruence. -/
def Rigid : Tm → Prop
  | type _ | var _ | pi _ _ | lam _ _ | nat | zero | succ _ | eq _ _ _ | refl _ _ => True
  | _ => False

theorem step_rigid {env : Env} {t u : Tm} (hr : Rigid t) (s : Step env t u) :
    Rigid u ∧ hd u = hd t := by
  cases t <;> simp only [Rigid] at hr <;> cases s <;> simp [Rigid, hd]

theorem red_rigid {env : Env} {t u : Tm} (hr : Rigid t) (h : Red env t u) :
    Rigid u ∧ hd u = hd t := by
  induction h with
  | refl => exact ⟨hr, rfl⟩
  | tail _ s ih =>
    obtain ⟨h1, h2⟩ := step_rigid ih.1 s
    exact ⟨h1, h2.trans ih.2⟩

/-- Distinctness: convertible rigid terms have the same head. -/
theorem conv_rigid_hd {env : Env} (hE : EnvClosed env) {t u : Tm} (ht : Rigid t) (hu : Rigid u)
    (h : Conv env t u) : hd t = hd u := by
  obtain ⟨w, h1, h2⟩ := conv_joinable hE h
  exact (red_rigid ht h1).2.symm.trans (red_rigid hu h2).2

theorem conv_rigid_ne {env : Env} (hE : EnvClosed env) {t u : Tm} (ht : Rigid t) (hu : Rigid u)
    (hne : hd t ≠ hd u) : ¬ Conv env t u := fun h => hne (conv_rigid_hd hE ht hu h)

theorem nat_ne_pi {env : Env} (hE : EnvClosed env) {A B : Tm} : ¬ Conv env nat (pi A B) :=
  conv_rigid_ne hE trivial trivial (by simp [hd])

theorem zero_ne_succ {env : Env} (hE : EnvClosed env) {n : Tm} : ¬ Conv env zero (succ n) :=
  conv_rigid_ne hE trivial trivial (by simp [hd])

theorem type_ne_pi {env : Env} (hE : EnvClosed env) {u : Nat} {A B : Tm} :
    ¬ Conv env (type u) (pi A B) :=
  conv_rigid_ne hE trivial trivial (by simp [hd])

/-! # 4. Subject reduction -/

/-! ## Environment weakening -/

theorem lookup_append {env : Env} (e' : Env) {c : Nat} {p : Tm × Tm} (h : env[c]? = some p) :
    (env ++ e')[c]? = some p := by
  rw [List.getElem?_append_left (List.getElem?_eq_some_iff.mp h).1, h]

theorem step_env_weaken {env : Env} (e' : Env) {t u : Tm} (h : Step env t u) :
    Step (env ++ e') t u := by
  induction h with
  | beta => exact Step.beta
  | delta h => exact Step.delta (lookup_append e' h)
  | natrecZero => exact Step.natrecZero
  | natrecSucc => exact Step.natrecSucc
  | eqrecRefl => exact Step.eqrecRefl
  | piL _ ih => exact Step.piL ih
  | piR _ ih => exact Step.piR ih
  | lamL _ ih => exact Step.lamL ih
  | lamR _ ih => exact Step.lamR ih
  | appL _ ih => exact Step.appL ih
  | appR _ ih => exact Step.appR ih
  | succ _ ih => exact Step.succ ih
  | natrec1 _ ih => exact Step.natrec1 ih
  | natrec2 _ ih => exact Step.natrec2 ih
  | natrec3 _ ih => exact Step.natrec3 ih
  | natrec4 _ ih => exact Step.natrec4 ih
  | eq1 _ ih => exact Step.eq1 ih
  | eq2 _ ih => exact Step.eq2 ih
  | eq3 _ ih => exact Step.eq3 ih
  | refl1 _ ih => exact Step.refl1 ih
  | refl2 _ ih => exact Step.refl2 ih
  | eqrec1 _ ih => exact Step.eqrec1 ih
  | eqrec2 _ ih => exact Step.eqrec2 ih
  | eqrec3 _ ih => exact Step.eqrec3 ih
  | eqrec4 _ ih => exact Step.eqrec4 ih
  | eqrec5 _ ih => exact Step.eqrec5 ih
  | eqrec6 _ ih => exact Step.eqrec6 ih

theorem red_env_weaken {env : Env} (e' : Env) {t u : Tm} (h : Red env t u) :
    Red (env ++ e') t u := by
  induction h with
  | refl => exact Red.refl
  | tail _ s ih => exact Red.tail ih (step_env_weaken e' s)

theorem conv_env_weaken {env : Env} (e' : Env) {t u : Tm} (h : Conv env t u) :
    Conv (env ++ e') t u := by
  induction h with
  | refl => exact Conv.refl
  | step s => exact Conv.step (step_env_weaken e' s)
  | symm _ ih => exact Conv.symm ih
  | trans _ _ ih1 ih2 => exact Conv.trans ih1 ih2

theorem ty_env_weaken {env : Env} (e' : Env) {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    HasType (env ++ e') Γ t T := by
  induction h with
  | type => exact HasType.type
  | var h => exact HasType.var h
  | const h => exact HasType.const (lookup_append e' h)
  | nat => exact HasType.nat
  | zero => exact HasType.zero
  | succ _ ih => exact HasType.succ ih
  | pi _ _ ih1 ih2 => exact HasType.pi ih1 ih2
  | lam _ _ ih1 ih2 => exact HasType.lam ih1 ih2
  | app _ _ ih1 ih2 => exact HasType.app ih1 ih2
  | natrec _ _ _ _ ih1 ih2 ih3 ih4 => exact HasType.natrec ih1 ih2 ih3 ih4
  | eq _ _ _ ih1 ih2 ih3 => exact HasType.eq ih1 ih2 ih3
  | refl _ _ ih1 ih2 => exact HasType.refl ih1 ih2
  | eqrec _ _ _ _ _ _ ih1 ih2 ih3 ih4 ih5 ih6 => exact HasType.eqrec ih1 ih2 ih3 ih4 ih5 ih6
  | conv _ c ih => exact HasType.conv ih (conv_env_weaken e' c)

/-! ## Typed terms are scoped; definitions of a `WfEnv` are closed -/

theorem ty_cl {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) : Cl Γ.length t := by
  induction h with
  | type => trivial
  | var h => exact (List.getElem?_eq_some_iff.mp h).1
  | const => trivial
  | nat => trivial
  | zero => trivial
  | succ _ ih => exact ih
  | pi _ _ ih1 ih2 => exact ⟨ih1, ih2⟩
  | lam _ _ ih1 ih2 => exact ⟨ih1, ih2⟩
  | app _ _ ih1 ih2 => exact ⟨ih1, ih2⟩
  | natrec _ _ _ _ ih1 ih2 ih3 ih4 => exact ⟨ih1, ih2, ih3, ih4⟩
  | eq _ _ _ ih1 ih2 ih3 => exact ⟨ih1, ih2, ih3⟩
  | refl _ _ ih1 ih2 => exact ⟨ih1, ih2⟩
  | eqrec _ _ _ _ _ _ ih1 ih2 ih3 ih4 ih5 ih6 => exact ⟨ih1, ih2, ih4, ih5, ih3, ih6⟩
  | conv _ _ ih => exact ih

theorem wf_lookup {env : Env} (hW : WfEnv env) {c : Nat} {T d : Tm} (h : env[c]? = some (T, d)) :
    HasType env [] d T ∧ ∃ u, HasType env [] T (type u) := by
  induction hW with
  | nil => simp at h
  | @snoc env T0 d0 u0 _ hT hd ih =>
    rw [List.getElem?_append] at h
    by_cases hc : c < env.length
    · simp only [hc, ↓reduceIte] at h
      obtain ⟨h1, u, h2⟩ := ih h
      exact ⟨ty_env_weaken _ h1, u, ty_env_weaken _ h2⟩
    · simp only [hc, ↓reduceIte, List.getElem?_singleton] at h
      split at h
      · cases h; exact ⟨ty_env_weaken _ hd, u0, ty_env_weaken _ hT⟩
      · cases h

theorem wf_envClosed {env : Env} (hW : WfEnv env) : EnvClosed env := by
  intro c T d h
  obtain ⟨h1, u, h2⟩ := wf_lookup hW h
  exact ⟨ty_cl h2, ty_cl h1⟩

/-! ## Conversion is closed under renaming / substitution -/

theorem conv_subst {env : Env} (hE : EnvClosed env) {A B : Tm} (h : Conv env A B) (σ : Nat → Tm) :
    Conv env (A.subst σ) (B.subst σ) := by
  induction h with
  | refl => exact Conv.refl
  | step s => exact red_conv (par_red (par_subst hE (step_par s) σ σ (fun _ => par_rfl _)))
  | symm _ ih => exact Conv.symm ih
  | trans _ _ ih1 ih2 => exact Conv.trans ih1 ih2

theorem conv_ren {env : Env} (hE : EnvClosed env) {A B : Tm} (h : Conv env A B) (ξ : Nat → Nat) :
    Conv env (A.ren ξ) (B.ren ξ) := by
  rw [ren_eq_subst, ren_eq_subst B]; exact conv_subst hE h _

theorem conv_inst_arg {env : Env} (hE : EnvClosed env) (B : Tm) {a a' : Tm} (s : Step env a a') :
    Conv env (inst B a) (inst B a') :=
  red_conv (par_red (par_subst hE (par_rfl B) _ _ (fun i => by
    cases i with
    | zero => exact step_par s
    | succ i => exact Par.var)))

/-! ## Renaming (weakening) -/

def RenOk (ξ : Nat → Nat) (Γ Δ : Ctx) : Prop :=
  ∀ (i : Nat) (A : Tm), Γ[i]? = some A → ∃ B, Δ[ξ i]? = some B ∧ B.lift (ξ i + 1) = (A.lift (i + 1)).ren ξ

theorem renOk_up {ξ : Nat → Nat} {Γ Δ : Ctx} (h : RenOk ξ Γ Δ) (A : Tm) :
    RenOk (upRen ξ) (A :: Γ) (A.ren ξ :: Δ) := by
  intro i A' hi
  cases i with
  | zero =>
    simp only [List.getElem?_cons_zero, Option.some.injEq] at hi
    subst hi
    refine ⟨_, rfl, ?_⟩
    simp only [Tm.lift, ren_ren]; rfl
  | succ i =>
    simp only [List.getElem?_cons_succ] at hi
    obtain ⟨B, hB, he⟩ := h i A' hi
    refine ⟨B, hB, ?_⟩
    have : B.lift (upRen ξ (i + 1) + 1) = (B.lift (ξ i + 1)).lift 1 := by
      rw [lift_lift]; rfl
    rw [this, he]
    simp only [Tm.lift, ren_ren]; rfl

theorem renOk_succ (Γ : Ctx) (B : Tm) : RenOk (· + 1) Γ (B :: Γ) := by
  intro i A hi
  refine ⟨A, hi, ?_⟩
  simp only [Tm.lift, ren_ren]; apply ren_ext; intro j; omega

theorem ty_ren {env : Env} (hE : EnvClosed env) {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ (ξ : Nat → Nat) (Δ : Ctx), RenOk ξ Γ Δ → HasType env Δ (t.ren ξ) (T.ren ξ) := by
  induction h with
  | type => intros; exact HasType.type
  | var hi =>
    intro ξ Δ hξ
    obtain ⟨B, hB, he⟩ := hξ _ _ hi
    rw [← he]; exact HasType.var hB
  | const hc =>
    intro ξ Δ _
    rw [cl_ren (hE _ _ _ hc).1]; exact HasType.const hc
  | nat => intros; exact HasType.nat
  | zero => intros; exact HasType.zero
  | succ _ ih => intro ξ Δ hξ; exact HasType.succ (ih ξ Δ hξ)
  | pi _ _ ih1 ih2 =>
    intro ξ Δ hξ; exact HasType.pi (ih1 ξ Δ hξ) (ih2 _ _ (renOk_up hξ _))
  | lam _ _ ih1 ih2 =>
    intro ξ Δ hξ; exact HasType.lam (ih1 ξ Δ hξ) (ih2 _ _ (renOk_up hξ _))
  | app _ _ ih1 ih2 =>
    intro ξ Δ hξ; rw [inst_ren]; exact HasType.app (ih1 ξ Δ hξ) (ih2 ξ Δ hξ)
  | natrec _ _ _ _ ih1 ih2 ih3 ih4 =>
    intro ξ Δ hξ
    have h3 := ih3 ξ Δ hξ
    simp only [Tm.ren, lift_ren_upRen, lift2_ren_upRen2] at h3
    exact HasType.natrec (ih1 ξ Δ hξ) (ih2 ξ Δ hξ) h3 (ih4 ξ Δ hξ)
  | eq _ _ _ ih1 ih2 ih3 => intro ξ Δ hξ; exact HasType.eq (ih1 ξ Δ hξ) (ih2 ξ Δ hξ) (ih3 ξ Δ hξ)
  | refl _ _ ih1 ih2 => intro ξ Δ hξ; exact HasType.refl (ih1 ξ Δ hξ) (ih2 ξ Δ hξ)
  | eqrec _ _ _ _ _ _ ih1 ih2 ih3 ih4 ih5 ih6 =>
    intro ξ Δ hξ
    exact HasType.eqrec (ih1 ξ Δ hξ) (ih2 ξ Δ hξ) (ih3 ξ Δ hξ) (ih4 ξ Δ hξ) (ih5 ξ Δ hξ)
      (ih6 ξ Δ hξ)
  | conv _ c ih => intro ξ Δ hξ; exact HasType.conv (ih ξ Δ hξ) (conv_ren hE c ξ)

theorem ty_weaken1 {env : Env} (hE : EnvClosed env) {Γ : Ctx} {t T : Tm} (B : Tm)
    (h : HasType env Γ t T) : HasType env (B :: Γ) (t.lift 1) (T.lift 1) :=
  ty_ren hE h _ _ (renOk_succ Γ B)

/-- A closed typing (in `[]`) holds in every context. -/
theorem ty_closed_weaken {env : Env} (hE : EnvClosed env) {t T : Tm} (h : HasType env [] t T)
    (hT : Cl 0 T) (Γ : Ctx) : HasType env Γ t T := by
  have := ty_ren hE h (fun i => i) Γ (fun i A hi => by simp at hi)
  rwa [cl_ren (ty_cl h), cl_ren hT] at this

/-! ## Substitution -/

def SubOk (env : Env) (σ : Nat → Tm) (Γ Δ : Ctx) : Prop :=
  ∀ (i : Nat) (A : Tm), Γ[i]? = some A → HasType env Δ (σ i) ((A.lift (i + 1)).subst σ)

theorem subOk_up {env : Env} (hE : EnvClosed env) {σ : Nat → Tm} {Γ Δ : Ctx}
    (h : SubOk env σ Γ Δ) (A : Tm) : SubOk env (upSub σ) (A :: Γ) (A.subst σ :: Δ) := by
  intro i A' hi
  cases i with
  | zero =>
    simp only [List.getElem?_cons_zero, Option.some.injEq] at hi
    subst hi
    rw [lift_subst_upSub]
    exact HasType.var rfl
  | succ i =>
    simp only [List.getElem?_cons_succ] at hi
    have h1 := ty_weaken1 hE (A.subst σ) (h i A' hi)
    rw [← lift_lift, lift_subst_upSub]
    exact h1

theorem ty_subst {env : Env} (hE : EnvClosed env) {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ (σ : Nat → Tm) (Δ : Ctx), SubOk env σ Γ Δ → HasType env Δ (t.subst σ) (T.subst σ) := by
  induction h with
  | type => intros; exact HasType.type
  | var hi => intro σ Δ hσ; exact hσ _ _ hi
  | const hc =>
    intro σ Δ _
    rw [cl_subst (hE _ _ _ hc).1]; exact HasType.const hc
  | nat => intros; exact HasType.nat
  | zero => intros; exact HasType.zero
  | succ _ ih => intro σ Δ hσ; exact HasType.succ (ih σ Δ hσ)
  | pi _ _ ih1 ih2 =>
    intro σ Δ hσ; exact HasType.pi (ih1 σ Δ hσ) (ih2 _ _ (subOk_up hE hσ _))
  | lam _ _ ih1 ih2 =>
    intro σ Δ hσ; exact HasType.lam (ih1 σ Δ hσ) (ih2 _ _ (subOk_up hE hσ _))
  | app _ _ ih1 ih2 =>
    intro σ Δ hσ; rw [inst_subst]; exact HasType.app (ih1 σ Δ hσ) (ih2 σ Δ hσ)
  | natrec _ _ _ _ ih1 ih2 ih3 ih4 =>
    intro σ Δ hσ
    have h3 := ih3 σ Δ hσ
    simp only [Tm.subst, lift_subst_upSub, lift2_subst_upSub2] at h3
    exact HasType.natrec (ih1 σ Δ hσ) (ih2 σ Δ hσ) h3 (ih4 σ Δ hσ)
  | eq _ _ _ ih1 ih2 ih3 => intro σ Δ hσ; exact HasType.eq (ih1 σ Δ hσ) (ih2 σ Δ hσ) (ih3 σ Δ hσ)
  | refl _ _ ih1 ih2 => intro σ Δ hσ; exact HasType.refl (ih1 σ Δ hσ) (ih2 σ Δ hσ)
  | eqrec _ _ _ _ _ _ ih1 ih2 ih3 ih4 ih5 ih6 =>
    intro σ Δ hσ
    exact HasType.eqrec (ih1 σ Δ hσ) (ih2 σ Δ hσ) (ih3 σ Δ hσ) (ih4 σ Δ hσ) (ih5 σ Δ hσ)
      (ih6 σ Δ hσ)
  | conv _ c ih => intro σ Δ hσ; exact HasType.conv (ih σ Δ hσ) (conv_subst hE c σ)

theorem ty_inst {env : Env} (hE : EnvClosed env) {Γ : Ctx} {A a b B : Tm}
    (ha : HasType env Γ a A) (hb : HasType env (A :: Γ) b B) :
    HasType env Γ (inst b a) (inst B a) := by
  apply ty_subst hE hb
  intro i A' hi
  cases i with
  | zero =>
    simp only [List.getElem?_cons_zero, Option.some.injEq] at hi
    subst hi
    have e : (A.lift (0 + 1)).subst (scons a var) = A := lift_inst A a
    rw [e]; exact ha
  | succ i =>
    simp only [List.getElem?_cons_succ] at hi
    have : (A'.lift (i + 1 + 1)).subst (scons a var) = A'.lift (i + 1) := by
      rw [← lift_lift]; exact lift_inst _ a
    rw [this]; exact HasType.var hi

/-! ## Context conversion -/

def CtxConv (env : Env) (Γ Γ' : Ctx) : Prop :=
  ∀ (i : Nat) (A : Tm), Γ[i]? = some A → ∃ A', Γ'[i]? = some A' ∧ Conv env A' A

theorem ctxConv_cons {env : Env} {Γ Γ' : Ctx} (h : CtxConv env Γ Γ') (A : Tm) :
    CtxConv env (A :: Γ) (A :: Γ') := by
  intro i A' hi
  cases i with
  | zero => exact ⟨A', hi, Conv.refl⟩
  | succ i => exact h i A' hi

theorem ctxConv_head {env : Env} (Γ : Ctx) {A A' : Tm} (c : Conv env A' A) :
    CtxConv env (A :: Γ) (A' :: Γ) := by
  intro i B hi
  cases i with
  | zero =>
    simp only [List.getElem?_cons_zero, Option.some.injEq] at hi
    subst hi; exact ⟨A', rfl, c⟩
  | succ i => exact ⟨B, hi, Conv.refl⟩

theorem ty_ctx_conv {env : Env} (hE : EnvClosed env) {Γ : Ctx} {t T : Tm}
    (h : HasType env Γ t T) : ∀ Γ', CtxConv env Γ Γ' → HasType env Γ' t T := by
  induction h with
  | type => intros; exact HasType.type
  | var hi =>
    intro Γ' hc
    obtain ⟨A', h1, h2⟩ := hc _ _ hi
    exact HasType.conv (HasType.var h1) (conv_ren hE h2 _)
  | const hc => intros; exact HasType.const hc
  | nat => intros; exact HasType.nat
  | zero => intros; exact HasType.zero
  | succ _ ih => intro Γ' hc; exact HasType.succ (ih Γ' hc)
  | pi _ _ ih1 ih2 => intro Γ' hc; exact HasType.pi (ih1 Γ' hc) (ih2 _ (ctxConv_cons hc _))
  | lam _ _ ih1 ih2 => intro Γ' hc; exact HasType.lam (ih1 Γ' hc) (ih2 _ (ctxConv_cons hc _))
  | app _ _ ih1 ih2 => intro Γ' hc; exact HasType.app (ih1 Γ' hc) (ih2 Γ' hc)
  | natrec _ _ _ _ ih1 ih2 ih3 ih4 =>
    intro Γ' hc; exact HasType.natrec (ih1 Γ' hc) (ih2 Γ' hc) (ih3 Γ' hc) (ih4 Γ' hc)
  | eq _ _ _ ih1 ih2 ih3 => intro Γ' hc; exact HasType.eq (ih1 Γ' hc) (ih2 Γ' hc) (ih3 Γ' hc)
  | refl _ _ ih1 ih2 => intro Γ' hc; exact HasType.refl (ih1 Γ' hc) (ih2 Γ' hc)
  | eqrec _ _ _ _ _ _ ih1 ih2 ih3 ih4 ih5 ih6 =>
    intro Γ' hc
    exact HasType.eqrec (ih1 Γ' hc) (ih2 Γ' hc) (ih3 Γ' hc) (ih4 Γ' hc) (ih5 Γ' hc) (ih6 Γ' hc)
  | conv _ c ih => intro Γ' hc; exact HasType.conv (ih Γ' hc) c

/-! ## Generation (inversion) lemmas -/

theorem gen_var {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {i}, t = var i → ∃ A, Γ[i]? = some A ∧ Conv env (A.lift (i + 1)) T := by
  induction h with
  | var hi => intro i he; cases he; exact ⟨_, hi, Conv.refl⟩
  | conv _ c ih =>
    intro i he; obtain ⟨A, h1, h2⟩ := ih he; exact ⟨A, h1, Conv.trans h2 c⟩
  | _ => intro i he; cases he

theorem gen_const {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {c}, t = const c → ∃ T' d, env[c]? = some (T', d) ∧ Conv env T' T := by
  induction h with
  | const hc => intro c he; cases he; exact ⟨_, _, hc, Conv.refl⟩
  | conv _ c ih =>
    intro c' he; obtain ⟨T', d, h1, h2⟩ := ih he; exact ⟨T', d, h1, Conv.trans h2 c⟩
  | _ => intro c he; cases he

theorem gen_succ {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {n}, t = succ n → HasType env Γ n nat ∧ Conv env nat T := by
  induction h with
  | succ hn => intro n he; cases he; exact ⟨hn, Conv.refl⟩
  | conv _ c ih => intro n he; obtain ⟨h1, h2⟩ := ih he; exact ⟨h1, Conv.trans h2 c⟩
  | _ => intro n he; cases he

theorem gen_lam {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {A b}, t = lam A b → ∃ B u, HasType env Γ A (type u) ∧ HasType env (A :: Γ) b B ∧
      Conv env (pi A B) T := by
  induction h with
  | lam hA hb => intro A b he; cases he; exact ⟨_, _, hA, hb, Conv.refl⟩
  | conv _ c ih =>
    intro A b he; obtain ⟨B, u, h1, h2, h3⟩ := ih he; exact ⟨B, u, h1, h2, Conv.trans h3 c⟩
  | _ => intro A b he; cases he

theorem gen_refl {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {A x}, t = refl A x → ∃ u, HasType env Γ A (type u) ∧ HasType env Γ x A ∧
      Conv env (eq A x x) T := by
  induction h with
  | refl hA hx => intro A x he; cases he; exact ⟨_, hA, hx, Conv.refl⟩
  | conv _ c ih =>
    intro A x he; obtain ⟨u, h1, h2, h3⟩ := ih he; exact ⟨u, h1, h2, Conv.trans h3 c⟩
  | _ => intro A x he; cases he

theorem gen_app {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {f a}, t = app f a → ∃ A B, HasType env Γ f (pi A B) ∧ HasType env Γ a A ∧
      Conv env (inst B a) T := by
  induction h with
  | app hf ha => intro f a he; cases he; exact ⟨_, _, hf, ha, Conv.refl⟩
  | conv _ c ih =>
    intro f a he; obtain ⟨A, B, h1, h2, h3⟩ := ih he; exact ⟨A, B, h1, h2, Conv.trans h3 c⟩
  | _ => intro f a he; cases he

theorem gen_natrec {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {p b s n}, t = natrec p b s n → HasType env Γ n nat := by
  induction h with
  | natrec _ _ _ hn => intro p b s n he; cases he; exact hn
  | conv _ _ ih => intro p b s n he; exact ih he
  | _ => intro p b s n he; cases he

theorem gen_eqrec {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) :
    ∀ {A x p px y e}, t = eqrec A x p px y e → HasType env Γ e (eq A x y) := by
  induction h with
  | eqrec _ _ _ _ _ he => intro A x p px y e h; cases h; exact he
  | conv _ _ ih => intro A x p px y e h; exact ih h
  | _ => intro A x p px y e h; cases h

/-! ## Subject reduction -/

theorem lift_subst_scons (t a : Tm) (σ : Nat → Tm) : (t.lift 1).subst (scons a σ) = t.subst σ := by
  simp only [Tm.lift, ren_subst]; rfl

theorem natrec_s_inst (p m : Tm) :
    inst (pi (app (p.lift 1) (var 0)) (app (p.lift 2) (succ (var 1)))) m =
      pi (app p m) (app (p.lift 1) (succ (m.lift 1))) := by
  simp only [inst, Tm.subst, lift_subst_scons, subst_var, lift2_inst_up]; rfl

theorem natrec_res_inst (p m r : Tm) :
    inst (app (p.lift 1) (succ (m.lift 1))) r = app p (succ m) := by
  simp only [inst, Tm.subst, lift_subst_scons, subst_var]

theorem conv_motive {env : Env} (hE : EnvClosed env) {p p' : Tm} (h : Conv env p p') :
    Conv env (pi nat (pi (app (p.lift 1) (var 0)) (app (p.lift 2) (succ (var 1)))))
             (pi nat (pi (app (p'.lift 1) (var 0)) (app (p'.lift 2) (succ (var 1))))) := by
  have h1 : Conv env (p.lift 1) (p'.lift 1) := conv_ren hE h _
  have h2 : Conv env (p.lift 2) (p'.lift 2) := conv_ren hE h _
  exact Conv.trans
    (conv_congr (fun X => pi nat (pi (app X (var 0)) (app (p.lift 2) (succ (var 1)))))
      (fun _ _ s => Step.piR (Step.piL (Step.appL s))) h1)
    (conv_congr (fun X => pi nat (pi (app (p'.lift 1) (var 0)) (app X (succ (var 1)))))
      (fun _ _ s => Step.piR (Step.piR (Step.appL s))) h2)

theorem subject_reduction {env : Env} {Γ : Ctx} {t t' A : Tm} :
    WfEnv env → HasType env Γ t A → Step env t t' → HasType env Γ t' A := by
  intro hW h s
  have hE := wf_envClosed hW
  induction h generalizing t' with
  | type => cases s
  | var => cases s
  | const hc =>
    cases s with
    | delta hc' =>
      rw [hc] at hc'; cases hc'
      exact ty_closed_weaken hE (wf_lookup hW hc).1 (hE _ _ _ hc).1 _
  | nat => cases s
  | zero => cases s
  | succ _ ih => cases s with | succ s => exact HasType.succ (ih s)
  | pi hA hB ihA ihB =>
    cases s with
    | piL s =>
      exact HasType.pi (ihA s) (ty_ctx_conv hE hB _ (ctxConv_head _ (Conv.symm (Conv.step s))))
    | piR s => exact HasType.pi hA (ihB s)
  | lam hA hb ihA ihb =>
    cases s with
    | lamL s =>
      exact HasType.conv
        (HasType.lam (ihA s) (ty_ctx_conv hE hb _ (ctxConv_head _ (Conv.symm (Conv.step s)))))
        (Conv.symm (Conv.step (Step.piL s)))
    | lamR s => exact HasType.lam hA (ihb s)
  | app hf ha ihf iha =>
    cases s with
    | beta =>
      obtain ⟨B1, u, _, hb, hc⟩ := gen_lam hf rfl
      obtain ⟨c1, c2⟩ := pi_inj hE hc
      exact HasType.conv (ty_inst hE (HasType.conv ha (Conv.symm c1)) hb) (conv_subst hE c2 _)
    | appL s => exact HasType.app (ihf s) ha
    | appR s => exact HasType.conv (HasType.app hf (iha s)) (Conv.symm (conv_inst_arg hE _ s))
  | natrec hp hb hs hn ihp ihb ihs ihn =>
    cases s with
    | natrecZero => exact hb
    | natrecSucc =>
      obtain ⟨hm, _⟩ := gen_succ hn rfl
      have h1 := HasType.app hs hm
      rw [natrec_s_inst] at h1
      have h2 := HasType.app h1 (HasType.natrec hp hb hs hm)
      rw [natrec_res_inst] at h2
      exact h2
    | natrec1 s =>
      exact HasType.conv
        (HasType.natrec (ihp s) (HasType.conv hb (Conv.step (Step.appL s)))
          (HasType.conv hs (conv_motive hE (Conv.step s))) hn)
        (Conv.symm (Conv.step (Step.appL s)))
    | natrec2 s => exact HasType.natrec hp (ihb s) hs hn
    | natrec3 s => exact HasType.natrec hp hb (ihs s) hn
    | natrec4 s =>
      exact HasType.conv (HasType.natrec hp hb hs (ihn s)) (Conv.symm (Conv.step (Step.appR s)))
  | eq hA hx hy ihA ihx ihy =>
    cases s with
    | eq1 s =>
      exact HasType.eq (ihA s) (HasType.conv hx (Conv.step s)) (HasType.conv hy (Conv.step s))
    | eq2 s => exact HasType.eq hA (ihx s) hy
    | eq3 s => exact HasType.eq hA hx (ihy s)
  | refl hA hx ihA ihx =>
    cases s with
    | refl1 s =>
      exact HasType.conv (HasType.refl (ihA s) (HasType.conv hx (Conv.step s)))
        (Conv.symm (Conv.step (Step.eq1 s)))
    | refl2 s =>
      exact HasType.conv (HasType.refl hA (ihx s))
        (Conv.symm (Conv.trans (Conv.step (Step.eq2 s)) (Conv.step (Step.eq3 s))))
  | eqrec hA hx hy hp hpx he ihA ihx ihy ihp ihpx ihe =>
    cases s with
    | eqrecRefl =>
      obtain ⟨_, _, _, hc⟩ := gen_refl he rfl
      obtain ⟨_, c2, c3⟩ := eq_inj hE hc
      exact HasType.conv hpx
        (conv_congr (fun X => app _ X) (fun _ _ s => Step.appR s) (Conv.trans (Conv.symm c2) c3))
    | eqrec1 s =>
      exact HasType.eqrec (ihA s) (HasType.conv hx (Conv.step s)) (HasType.conv hy (Conv.step s))
        (HasType.conv hp (Conv.step (Step.piL s))) hpx (HasType.conv he (Conv.step (Step.eq1 s)))
    | eqrec2 s =>
      exact HasType.eqrec hA (ihx s) hy hp (HasType.conv hpx (Conv.step (Step.appR s)))
        (HasType.conv he (Conv.step (Step.eq2 s)))
    | eqrec3 s =>
      exact HasType.conv
        (HasType.eqrec hA hx hy (ihp s) (HasType.conv hpx (Conv.step (Step.appL s))) he)
        (Conv.symm (Conv.step (Step.appL s)))
    | eqrec4 s => exact HasType.eqrec hA hx hy hp (ihpx s) he
    | eqrec5 s =>
      exact HasType.conv
        (HasType.eqrec hA hx (ihy s) hp hpx (HasType.conv he (Conv.step (Step.eq3 s))))
        (Conv.symm (Conv.step (Step.appR s)))
    | eqrec6 s => exact HasType.eqrec hA hx hy hp hpx (ihe s)
  | conv _ c ih => exact HasType.conv (ih s) c

theorem subject_reduction_red {env : Env} {Γ : Ctx} {t t' A : Tm} :
    WfEnv env → HasType env Γ t A → Red env t t' → HasType env Γ t' A := by
  intro hW h r
  induction r with
  | refl => exact h
  | tail _ s ih => exact subject_reduction hW ih s

/-! # 5. Consistency modulo normalization -/

def Normal (env : Env) (t : Tm) : Prop := ∀ t', ¬ Step env t t'

/-- Canonical (introduction) forms. -/
def Canon : Tm → Prop
  | type _ | pi _ _ | lam _ _ | nat | zero | succ _ | eq _ _ _ | refl _ _ => True
  | _ => False

/-- Head tag of the type of a canonical form. -/
def tyHd : Tm → Nat
  | type _ => 0
  | pi _ _ => 0
  | lam _ _ => 3
  | nat => 0
  | zero => 6
  | succ _ => 6
  | eq _ _ _ => 0
  | refl _ _ => 10
  | _ => 99

theorem ty_canon_hd {env : Env} {Γ : Ctx} {t T : Tm} (h : HasType env Γ t T) (hc : Canon t) :
    ∃ T0, Rigid T0 ∧ Conv env T0 T ∧ hd T0 = tyHd t := by
  induction h with
  | type => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | pi => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | lam => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | nat => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | zero => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | succ => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | eq => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | refl => exact ⟨_, by trivial, Conv.refl, rfl⟩
  | conv _ c ih =>
    obtain ⟨T0, h1, h2, h3⟩ := ih hc
    exact ⟨T0, h1, Conv.trans h2 c, h3⟩
  | _ => simp [Canon] at hc

/-- If `t : T` is canonical and `T` is convertible to a rigid `R`, the heads match. -/
theorem canon_ty_hd {env : Env} (hE : EnvClosed env) {Γ : Ctx} {t R : Tm}
    (h : HasType env Γ t R) (hc : Canon t) (hR : Rigid R) : tyHd t = hd R := by
  obtain ⟨T0, h1, h2, h3⟩ := ty_canon_hd h hc
  rw [← h3]; exact conv_rigid_hd hE h1 hR h2

/-- In a context whose entries are all (convertible to) universes, a normal well-typed
term is canonical or a variable. (`Γ = []` is the closed case.) -/
theorem normal_canon_or_var {env : Env} (hW : WfEnv env) {Γ : Ctx}
    (hΓ : ∀ (i : Nat) (A : Tm), Γ[i]? = some A → ∃ u, Conv env A (type u)) :
    ∀ t T, HasType env Γ t T → Normal env t → Canon t ∨ ∃ i, t = var i := by
  have hE := wf_envClosed hW
  -- a variable has a type convertible to a universe
  have hvar : ∀ i T, HasType env Γ (var i) T → ∃ u, Conv env (type u) T := by
    intro i T h
    obtain ⟨A, h1, h2⟩ := gen_var h rfl
    obtain ⟨u, h3⟩ := hΓ i A h1
    exact ⟨u, Conv.trans (Conv.symm (conv_ren hE h3 (· + (i + 1)))) h2⟩
  intro t
  induction t with
  | type => intros; exact Or.inl trivial
  | var i => intros; exact Or.inr ⟨i, rfl⟩
  | const c =>
    intro T h hn
    obtain ⟨T', d, h1, _⟩ := gen_const h rfl
    exact absurd (Step.delta h1) (hn d)
  | pi => intros; exact Or.inl trivial
  | lam => intros; exact Or.inl trivial
  | nat => intros; exact Or.inl trivial
  | zero => intros; exact Or.inl trivial
  | succ => intros; exact Or.inl trivial
  | eq => intros; exact Or.inl trivial
  | refl => intros; exact Or.inl trivial
  | app f a ihf _ =>
    intro T h hn
    obtain ⟨A, B, hf, _, _⟩ := gen_app h rfl
    have hnf : Normal env f := fun f' s => hn _ (Step.appL s)
    rcases ihf _ hf hnf with hc | ⟨i, rfl⟩
    · have e := canon_ty_hd hE hf hc trivial
      cases f <;> simp [Canon, tyHd, hd] at hc e
      exact absurd Step.beta (hn _)
    · obtain ⟨u, c⟩ := hvar i _ hf
      exact absurd c (conv_rigid_ne hE trivial trivial (by simp [hd]))
  | natrec p b s n _ _ _ ihn =>
    intro T h hn
    have hN := gen_natrec h rfl
    have hnn : Normal env n := fun n' st => hn _ (Step.natrec4 st)
    rcases ihn _ hN hnn with hc | ⟨i, rfl⟩
    · have e := canon_ty_hd hE hN hc trivial
      cases n <;> simp [Canon, tyHd, hd] at hc e
      · exact absurd Step.natrecZero (hn _)
      · exact absurd Step.natrecSucc (hn _)
    · obtain ⟨u, c⟩ := hvar i _ hN
      exact absurd c (conv_rigid_ne hE trivial trivial (by simp [hd]))
  | eqrec A x p px y e _ _ _ _ _ ihe =>
    intro T h hn
    have hE' := gen_eqrec h rfl
    have hne : Normal env e := fun e' st => hn _ (Step.eqrec6 st)
    rcases ihe _ hE' hne with hc | ⟨i, rfl⟩
    · have hh := canon_ty_hd hE hE' hc trivial
      cases e <;> simp [Canon, tyHd, hd] at hc hh
      exact absurd Step.eqrecRefl (hn _)
    · obtain ⟨u, c⟩ := hvar i _ hE'
      exact absurd c (conv_rigid_ne hE trivial trivial (by simp [hd]))

theorem closed_normal_canon {env : Env} (hW : WfEnv env) {t T : Tm}
    (h : HasType env [] t T) (hn : Normal env t) : Canon t := by
  rcases normal_canon_or_var hW (fun i A hi => by simp at hi) t T h hn with hc | ⟨i, rfl⟩
  · exact hc
  · obtain ⟨A, h1, _⟩ := gen_var h rfl
    simp at h1

theorem no_normal_closed_proof_of_zero_eq_one {env : Env} {t : Tm} :
    WfEnv env → HasType env [] t (eq nat zero (succ zero)) → ¬ Normal env t := by
  intro hW h hn
  have hE := wf_envClosed hW
  have hc := closed_normal_canon hW h hn
  have e := canon_ty_hd hE h hc trivial
  cases t <;> simp [Canon, tyHd, hd] at hc e
  obtain ⟨_, _, _, c⟩ := gen_refl h rfl
  obtain ⟨_, c2, c3⟩ := eq_inj hE c
  exact zero_ne_succ hE (Conv.trans (Conv.symm c2) c3)

/-- No closed inhabitant of `0 = 1` has a normal form. -/
theorem no_normal_form_of_proof_of_zero_eq_one {env : Env} {t t' : Tm} :
    WfEnv env → HasType env [] t (eq nat zero (succ zero)) → Red env t t' → ¬ Normal env t' :=
  fun hW h r => no_normal_closed_proof_of_zero_eq_one hW (subject_reduction_red hW h r)

/-- Stretch: no closed normal inhabitant of `Π (X : Type 0). X`. -/
theorem no_normal_closed_proof_of_pi_type_var {env : Env} {t : Tm} :
    WfEnv env → HasType env [] t (pi (type 0) (var 0)) → ¬ Normal env t := by
  intro hW h hn
  have hE := wf_envClosed hW
  have hc := closed_normal_canon hW h hn
  have e := canon_ty_hd hE h hc trivial
  cases t <;> simp [Canon, tyHd, hd] at hc e
  rename_i A b
  obtain ⟨B, _, _, hb, c⟩ := gen_lam h rfl
  obtain ⟨c1, c2⟩ := pi_inj hE c
  have hbn : Normal env b := fun b' s => hn _ (Step.lamR s)
  have hΓ : ∀ (i : Nat) (A' : Tm), [A][i]? = some A' → ∃ u, Conv env A' (type u) := by
    intro i A' hi
    cases i with
    | zero => simp at hi; subst hi; exact ⟨0, c1⟩
    | succ i => simp at hi
  rcases normal_canon_or_var hW hΓ b B hb hbn with hcb | ⟨i, rfl⟩
  · have e2 := canon_ty_hd hE (HasType.conv hb c2) hcb trivial
    cases b <;> simp [Canon, tyHd, hd] at hcb e2
  · obtain ⟨A0, h1, h2⟩ := gen_var hb rfl
    cases i with
    | zero =>
      simp at h1; subst h1
      have c3 : Conv env (type 0) (A.lift (0 + 1)) := Conv.symm (conv_ren hE c1 _)
      exact conv_rigid_ne hE (t := type 0) (u := var 0) trivial trivial (by simp [hd])
        (Conv.trans c3 (Conv.trans h2 c2))
    | succ i => simp at h1

/-- No closed inhabitant of `Π (X : Type 0). X` has a normal form. -/
theorem no_normal_form_of_proof_of_pi_type_var {env : Env} {t t' : Tm} :
    WfEnv env → HasType env [] t (pi (type 0) (var 0)) → Red env t t' → ¬ Normal env t' :=
  fun hW h r => no_normal_closed_proof_of_pi_type_var hW (subject_reduction_red hW h r)

end TT

/-! # Part 2: algorithmic model of the Rust checker

Each function mirrors the Rust function of the same name in `xiryu-tt.rs`. `fuel`
bounds the recursion depth; running out of fuel is a rejection (`none` / `false`).
Soundness is proved for every fuel, i.e. independently of termination. -/

namespace TT
open Tm

/-- `whnf`. Unfolds definitions, beta, NatRec on Zero/Succ, EqRec on Refl, at the head. -/
def whnfImpl (env : Env) : Nat → Tm → Option Tm
  | 0, _ => none
  | f + 1, const c =>
    match env[c]? with
    | some (_, d) => whnfImpl env f d
    | none => some (const c)
  | f + 1, app g a =>
    match whnfImpl env f g with
    | some (lam _ b) => whnfImpl env f (inst b a)
    | some g' => some (app g' a)
    | none => none
  | f + 1, natrec p b s n =>
    match whnfImpl env f n with
    | some zero => whnfImpl env f b
    | some (succ k) => whnfImpl env f (app (app s k) (natrec p b s k))
    | some n' => some (natrec p b s n')
    | none => none
  | f + 1, eqrec A x p px y e =>
    match whnfImpl env f e with
    | some (refl _ _) => whnfImpl env f px
    | some e' => some (eqrec A x p px y e')
    | none => none
  | _ + 1, t => some t

/-- `def_eq`: compare weak-head normal forms structurally. (Rust compares binder bodies
after substituting one fresh variable into both; with de Bruijn indices the bodies are
compared directly.) -/
def defEqImpl (env : Env) : Nat → Tm → Tm → Bool
  | 0, _, _ => false
  | f + 1, t1, t2 =>
    match whnfImpl env f t1, whnfImpl env f t2 with
    | some w1, some w2 =>
      match w1, w2 with
      | type u1, type u2 => u1 == u2
      | nat, nat => true
      | zero, zero => true
      | var i, var j => i == j
      | const c, const d => c == d
      | succ n1, succ n2 => defEqImpl env f n1 n2
      | app f1 a1, app f2 a2 => defEqImpl env f f1 f2 && defEqImpl env f a1 a2
      | pi A1 B1, pi A2 B2 => defEqImpl env f A1 A2 && defEqImpl env f B1 B2
      | lam A1 b1, lam A2 b2 => defEqImpl env f A1 A2 && defEqImpl env f b1 b2
      | natrec p1 b1 s1 n1, natrec p2 b2 s2 n2 =>
        defEqImpl env f p1 p2 && defEqImpl env f b1 b2 && defEqImpl env f s1 s2 &&
          defEqImpl env f n1 n2
      | eq A1 x1 y1, eq A2 x2 y2 =>
        defEqImpl env f A1 A2 && defEqImpl env f x1 x2 && defEqImpl env f y1 y2
      | refl A1 x1, refl A2 x2 => defEqImpl env f A1 A2 && defEqImpl env f x1 x2
      | eqrec A1 x1 p1 px1 y1 e1, eqrec A2 x2 p2 px2 y2 e2 =>
        defEqImpl env f A1 A2 && defEqImpl env f x1 x2 && defEqImpl env f p1 p2 &&
          defEqImpl env f px1 px2 && defEqImpl env f y1 y2 && defEqImpl env f e1 e2
      | _, _ => false
    | _, _ => false

/-- `check`, given the `infer` to use. -/
def checkWith (env : Env) (inf : Ctx → Tm → Option Tm) (f : Nat) (Γ : Ctx) (t T : Tm) : Bool :=
  match inf Γ t with
  | some A => defEqImpl env f A T
  | none => false

/-- `expect_type`, given the `infer` to use. -/
def expectTypeWith (env : Env) (inf : Ctx → Tm → Option Tm) (f : Nat) (Γ : Ctx) (t : Tm) :
    Option Nat :=
  match inf Γ t with
  | some A =>
    match whnfImpl env f A with
    | some (type u) => some u
    | _ => none
  | none => none

/-- Motive check shared by `NatRec` and `EqRec`: the type of `p` must reduce to
`Pi (_ : D) C` with `D` definitionally equal to `dom` and `C` reducing to some `Type _`. -/
def motiveOk (env : Env) (f : Nat) (pTy dom : Tm) : Bool :=
  match whnfImpl env f pTy with
  | some (pi D C) =>
    defEqImpl env f D dom &&
      (match whnfImpl env f C with
       | some (type _) => true
       | _ => false)
  | _ => false

/-- `infer`. -/
def inferImpl (env : Env) : Nat → Ctx → Tm → Option Tm
  | 0, _, _ => none
  | f + 1, Γ, t =>
    let chk := checkWith env (inferImpl env f) f
    let ety := expectTypeWith env (inferImpl env f) f
    match t with
    | type u => some (type (u + 1))
    | nat => some (type 0)
    | zero => some nat
    | var i => (Γ[i]?).map (Tm.lift (i + 1))
    | const c => (env[c]?).map Prod.fst
    | succ n => if chk Γ n nat then some nat else none
    | pi A B =>
      match ety Γ A, ety (A :: Γ) B with
      | some u, some v => some (type (max u v))
      | _, _ => none
    | lam A b =>
      match ety Γ A, inferImpl env f (A :: Γ) b with
      | some _, some B => some (pi A B)
      | _, _ => none
    | app g a =>
      match inferImpl env f Γ g with
      | some T =>
        match whnfImpl env f T with
        | some (pi A B) => if chk Γ a A then some (inst B a) else none
        | _ => none
      | none => none
    | natrec p b s n =>
      match inferImpl env f Γ p with
      | some pT =>
        if motiveOk env f pT nat && chk Γ b (app p zero) &&
            chk Γ s (pi nat (pi (app (p.lift 1) (var 0)) (app (p.lift 2) (succ (var 1))))) &&
            chk Γ n nat
        then some (app p n) else none
      | none => none
    | eq A x y =>
      match ety Γ A with
      | some u => if chk Γ x A && chk Γ y A then some (type u) else none
      | none => none
    | refl A x =>
      match ety Γ A with
      | some _ => if chk Γ x A then some (eq A x x) else none
      | none => none
    | eqrec A x p px y e =>
      match ety Γ A, inferImpl env f Γ p with
      | some _, some pT =>
        if chk Γ x A && chk Γ y A && motiveOk env f pT A && chk Γ px (app p x) &&
            chk Γ e (eq A x y)
        then some (app p y) else none
      | _, _ => none

def checkImpl (env : Env) (f : Nat) (Γ : Ctx) (t T : Tm) : Bool :=
  checkWith env (inferImpl env f) f Γ t T

def expectTypeImpl (env : Env) (f : Nat) (Γ : Ctx) (t : Tm) : Option Nat :=
  expectTypeWith env (inferImpl env f) f Γ t

/-- `main`'s loop: check each `(def name type body)` against the definitions before it. -/
def checkDefs (f : Nat) : Env → List (Tm × Tm) → Bool
  | _, [] => true
  | env, (T, d) :: rest =>
    match expectTypeImpl env f [] T with
    | some _ => checkImpl env f [] d T && checkDefs f (env ++ [(T, d)]) rest
    | none => false

def checkProgramImpl (fuel : Nat) (prog : List (Tm × Tm)) : Bool :=
  checkDefs fuel [] prog

end TT

/-! ## Part 2 soundness: `checkProgramImpl fuel prog = true → WfEnv prog`, for every fuel -/

namespace TT
open Tm

/-! ### Reduction and conversion: closure lemmas -/

theorem Red.single {env t u} (h : Step env t u) : Red env t u := Red.tail Red.refl h

theorem Red.trans {env t u v} (h1 : Red env t u) (h2 : Red env u v) : Red env t v := by
  induction h2 with
  | refl => exact h1
  | tail _ hs ih => exact Red.tail ih hs

theorem Red.head {env t u v} (hs : Step env t u) (h : Red env u v) : Red env t v :=
  Red.trans (Red.single hs) h

theorem Red.map {env : Env} (F : Tm → Tm) (hF : ∀ a b, Step env a b → Step env (F a) (F b))
    {t u} (h : Red env t u) : Red env (F t) (F u) := by
  induction h with
  | refl => exact Red.refl
  | tail _ hs ih => exact Red.tail ih (hF _ _ hs)

theorem Red.toConv {env t u} (h : Red env t u) : Conv env t u := by
  induction h with
  | refl => exact Conv.refl
  | tail _ hs ih => exact Conv.trans ih (Conv.step hs)

theorem Conv.map {env : Env} (F : Tm → Tm) (hF : ∀ a b, Step env a b → Step env (F a) (F b))
    {t u} (h : Conv env t u) : Conv env (F t) (F u) := by
  induction h with
  | refl => exact Conv.refl
  | step hs => exact Conv.step (hF _ _ hs)
  | symm _ ih => exact Conv.symm ih
  | trans _ _ ih1 ih2 => exact Conv.trans ih1 ih2

theorem Conv.cong_pi {env A A' B B'} (h1 : Conv env A A') (h2 : Conv env B B') :
    Conv env (pi A B) (pi A' B') :=
  Conv.trans (Conv.map (fun x => Tm.pi x B) (fun _ _ h => Step.piL h) h1)
    (Conv.map (fun x => Tm.pi A' x) (fun _ _ h => Step.piR h) h2)

theorem Conv.cong_lam {env A A' B B'} (h1 : Conv env A A') (h2 : Conv env B B') :
    Conv env (lam A B) (lam A' B') :=
  Conv.trans (Conv.map (fun x => Tm.lam x B) (fun _ _ h => Step.lamL h) h1)
    (Conv.map (fun x => Tm.lam A' x) (fun _ _ h => Step.lamR h) h2)

theorem Conv.cong_app {env f f' a a'} (h1 : Conv env f f') (h2 : Conv env a a') :
    Conv env (app f a) (app f' a') :=
  Conv.trans (Conv.map (fun x => Tm.app x a) (fun _ _ h => Step.appL h) h1)
    (Conv.map (fun x => Tm.app f' x) (fun _ _ h => Step.appR h) h2)

theorem Conv.cong_succ {env n n'} (h : Conv env n n') : Conv env (succ n) (succ n') :=
  Conv.map Tm.succ (fun _ _ h => Step.succ h) h

theorem Conv.cong_natrec {env p p' b b' s s' n n'} (h1 : Conv env p p') (h2 : Conv env b b')
    (h3 : Conv env s s') (h4 : Conv env n n') :
    Conv env (natrec p b s n) (natrec p' b' s' n') :=
  Conv.trans (Conv.map (fun x => Tm.natrec x b s n) (fun _ _ h => Step.natrec1 h) h1) <|
  Conv.trans (Conv.map (fun x => Tm.natrec p' x s n) (fun _ _ h => Step.natrec2 h) h2) <|
  Conv.trans (Conv.map (fun x => Tm.natrec p' b' x n) (fun _ _ h => Step.natrec3 h) h3)
    (Conv.map (fun x => Tm.natrec p' b' s' x) (fun _ _ h => Step.natrec4 h) h4)

theorem Conv.cong_eq {env A A' x x' y y'} (h1 : Conv env A A') (h2 : Conv env x x')
    (h3 : Conv env y y') : Conv env (eq A x y) (eq A' x' y') :=
  Conv.trans (Conv.map (fun t => Tm.eq t x y) (fun _ _ h => Step.eq1 h) h1) <|
  Conv.trans (Conv.map (fun t => Tm.eq A' t y) (fun _ _ h => Step.eq2 h) h2)
    (Conv.map (fun t => Tm.eq A' x' t) (fun _ _ h => Step.eq3 h) h3)

theorem Conv.cong_refl {env A A' x x'} (h1 : Conv env A A') (h2 : Conv env x x') :
    Conv env (Tm.refl A x) (Tm.refl A' x') :=
  Conv.trans (Conv.map (fun t => Tm.refl t x) (fun _ _ h => Step.refl1 h) h1)
    (Conv.map (fun t => Tm.refl A' t) (fun _ _ h => Step.refl2 h) h2)

theorem Conv.cong_eqrec {env A A' x x' p p' px px' y y' e e'} (h1 : Conv env A A')
    (h2 : Conv env x x') (h3 : Conv env p p') (h4 : Conv env px px') (h5 : Conv env y y')
    (h6 : Conv env e e') : Conv env (eqrec A x p px y e) (eqrec A' x' p' px' y' e') :=
  Conv.trans (Conv.map (fun t => Tm.eqrec t x p px y e) (fun _ _ h => Step.eqrec1 h) h1) <|
  Conv.trans (Conv.map (fun t => Tm.eqrec A' t p px y e) (fun _ _ h => Step.eqrec2 h) h2) <|
  Conv.trans (Conv.map (fun t => Tm.eqrec A' x' t px y e) (fun _ _ h => Step.eqrec3 h) h3) <|
  Conv.trans (Conv.map (fun t => Tm.eqrec A' x' p' t y e) (fun _ _ h => Step.eqrec4 h) h4) <|
  Conv.trans (Conv.map (fun t => Tm.eqrec A' x' p' px' t e) (fun _ _ h => Step.eqrec5 h) h5)
    (Conv.map (fun t => Tm.eqrec A' x' p' px' y' t) (fun _ _ h => Step.eqrec6 h) h6)

/-! ### `whnfImpl` only reduces -/

theorem whnfImpl_red {env : Env} : ∀ (f : Nat) (t w : Tm), whnfImpl env f t = some w → Red env t w := by
  intro f
  induction f with
  | zero => intro t w h; simp [whnfImpl] at h
  | succ f ih =>
    intro t w h
    cases t with
    | const c =>
      simp only [whnfImpl] at h
      split at h
      · rename_i T d hc
        exact Red.head (Step.delta hc) (ih _ _ h)
      · cases h; exact Red.refl
    | app g a =>
      simp only [whnfImpl] at h
      split at h
      · rename_i A b hg
        have h1 := Red.map (fun x => Tm.app x a) (fun _ _ h => Step.appL h) (ih _ _ hg)
        exact Red.trans h1 (Red.head Step.beta (ih _ _ h))
      · rename_i g' _ hg
        cases h
        exact Red.map (fun x => Tm.app x a) (fun _ _ h => Step.appL h) (ih _ _ hg)
      · cases h
    | natrec p b s n =>
      simp only [whnfImpl] at h
      split at h
      · rename_i hn
        have h1 := Red.map (fun x => Tm.natrec p b s x) (fun _ _ h => Step.natrec4 h) (ih _ _ hn)
        exact Red.trans h1 (Red.head Step.natrecZero (ih _ _ h))
      · rename_i k hn
        have h1 := Red.map (fun x => Tm.natrec p b s x) (fun _ _ h => Step.natrec4 h) (ih _ _ hn)
        exact Red.trans h1 (Red.head Step.natrecSucc (ih _ _ h))
      · rename_i n' _ _ hn
        cases h
        exact Red.map (fun x => Tm.natrec p b s x) (fun _ _ h => Step.natrec4 h) (ih _ _ hn)
      · cases h
    | eqrec A x p px y e =>
      simp only [whnfImpl] at h
      split at h
      · rename_i A' x' he
        have h1 := Red.map (fun t => Tm.eqrec A x p px y t) (fun _ _ h => Step.eqrec6 h) (ih _ _ he)
        exact Red.trans h1 (Red.head Step.eqrecRefl (ih _ _ h))
      · rename_i e' _ he
        cases h
        exact Red.map (fun t => Tm.eqrec A x p px y t) (fun _ _ h => Step.eqrec6 h) (ih _ _ he)
      · cases h
    | type _ | var _ | pi _ _ | lam _ _ | nat | zero | succ _ | eq _ _ _ | refl _ _ =>
      simp only [whnfImpl] at h; cases h; exact Red.refl

theorem whnfImpl_conv {env : Env} {f t w} (h : whnfImpl env f t = some w) : Conv env t w :=
  (whnfImpl_red f t w h).toConv

/-! ### `defEqImpl` is sound for `Conv` -/

theorem defEqImpl_sound {env : Env} :
    ∀ (f : Nat) (t1 t2 : Tm), defEqImpl env f t1 t2 = true → Conv env t1 t2 := by
  intro f
  induction f with
  | zero => intro t1 t2 h; simp [defEqImpl] at h
  | succ f ih =>
    intro t1 t2 h
    simp only [defEqImpl] at h
    split at h
    · rename_i w1 w2 h1 h2
      have c1 := whnfImpl_conv h1
      have c2 := whnfImpl_conv h2
      suffices hw : Conv env w1 w2 from Conv.trans c1 (Conv.trans hw (Conv.symm c2))
      split at h <;> (try simp only [Bool.and_eq_true, beq_iff_eq] at h)
      · subst h; exact Conv.refl
      · exact Conv.refl
      · exact Conv.refl
      · subst h; exact Conv.refl
      · subst h; exact Conv.refl
      · exact Conv.cong_succ (ih _ _ h)
      · exact Conv.cong_app (ih _ _ h.1) (ih _ _ h.2)
      · exact Conv.cong_pi (ih _ _ h.1) (ih _ _ h.2)
      · exact Conv.cong_lam (ih _ _ h.1) (ih _ _ h.2)
      · exact Conv.cong_natrec (ih _ _ h.1.1.1) (ih _ _ h.1.1.2) (ih _ _ h.1.2) (ih _ _ h.2)
      · exact Conv.cong_eq (ih _ _ h.1.1) (ih _ _ h.1.2) (ih _ _ h.2)
      · exact Conv.cong_refl (ih _ _ h.1) (ih _ _ h.2)
      · exact Conv.cong_eqrec (ih _ _ h.1.1.1.1.1) (ih _ _ h.1.1.1.1.2) (ih _ _ h.1.1.1.2)
          (ih _ _ h.1.1.2) (ih _ _ h.1.2) (ih _ _ h.2)
      · cases h
    · cases h

/-! ### `inferImpl` is sound for `HasType` -/

/-- What a sound `infer` gives. -/
def InferSound (env : Env) (inf : Ctx → Tm → Option Tm) : Prop :=
  ∀ Γ t A, inf Γ t = some A → HasType env Γ t A

theorem checkWith_sound {env : Env} {inf f Γ t T} (hinf : InferSound env inf)
    (h : checkWith env inf f Γ t T = true) : HasType env Γ t T := by
  unfold checkWith at h
  split at h
  · rename_i A hA
    exact HasType.conv (hinf _ _ _ hA) (defEqImpl_sound _ _ _ h)
  · cases h

theorem expectTypeWith_sound {env : Env} {inf f Γ t u} (hinf : InferSound env inf)
    (h : expectTypeWith env inf f Γ t = some u) : HasType env Γ t (type u) := by
  unfold expectTypeWith at h
  split at h
  · rename_i A hA
    split at h
    · rename_i u' hw
      cases h
      exact HasType.conv (hinf _ _ _ hA) (whnfImpl_conv hw)
    · cases h
  · cases h

theorem motiveOk_sound {env : Env} {f pT dom} (h : motiveOk env f pT dom = true) :
    ∃ u, Conv env pT (pi dom (type u)) := by
  unfold motiveOk at h
  split at h
  · rename_i D C hw
    simp only [Bool.and_eq_true] at h
    obtain ⟨hD, hC⟩ := h
    split at hC
    · rename_i u hCw
      exact ⟨u, Conv.trans (whnfImpl_conv hw)
        (Conv.cong_pi (defEqImpl_sound _ _ _ hD) (whnfImpl_conv hCw))⟩
    · cases hC
  · cases h

theorem inferImpl_sound {env : Env} : ∀ f, InferSound env (inferImpl env f) := by
  intro f
  induction f with
  | zero => intro Γ t A h; simp [inferImpl] at h
  | succ f ih =>
    intro Γ t A h
    have chk := fun {Γ t T} (h : checkWith env (inferImpl env f) f Γ t T = true) =>
      checkWith_sound (Γ := Γ) (t := t) (T := T) ih h
    have ety := fun {Γ t u} (h : expectTypeWith env (inferImpl env f) f Γ t = some u) =>
      expectTypeWith_sound (Γ := Γ) (t := t) (u := u) ih h
    cases t with
    | type u => simp only [inferImpl] at h; cases h; exact HasType.type
    | nat => simp only [inferImpl] at h; cases h; exact HasType.nat
    | zero => simp only [inferImpl] at h; cases h; exact HasType.zero
    | var i =>
      simp only [inferImpl, Option.map_eq_some_iff] at h
      obtain ⟨B, hB, rfl⟩ := h
      exact HasType.var hB
    | const c =>
      simp only [inferImpl, Option.map_eq_some_iff] at h
      obtain ⟨⟨T, d⟩, hc, rfl⟩ := h
      exact HasType.const hc
    | succ n =>
      simp only [inferImpl] at h
      split at h
      · rename_i hn; cases h; exact HasType.succ (chk hn)
      · cases h
    | pi A B =>
      simp only [inferImpl] at h
      split at h
      · rename_i u v hA hB; cases h; exact HasType.pi (ety hA) (ety hB)
      · cases h
    | lam A b =>
      simp only [inferImpl] at h
      split at h
      · rename_i u B hA hb; cases h; exact HasType.lam (ety hA) (ih _ _ _ hb)
      · cases h
    | app g a =>
      simp only [inferImpl] at h
      split at h
      · rename_i T hT
        split at h
        · rename_i A' B hw
          split at h
          · rename_i ha
            cases h
            exact HasType.app (HasType.conv (ih _ _ _ hT) (whnfImpl_conv hw)) (chk ha)
          · cases h
        · cases h
      · cases h
    | natrec p b s n =>
      simp only [inferImpl] at h
      split at h
      · rename_i pT hp
        split at h
        · rename_i hall
          cases h
          simp only [Bool.and_eq_true] at hall
          obtain ⟨⟨⟨hm, hb⟩, hs⟩, hn⟩ := hall
          obtain ⟨u, hu⟩ := motiveOk_sound hm
          exact HasType.natrec (u := u) (HasType.conv (ih _ _ _ hp) hu) (chk hb) (chk hs) (chk hn)
        · cases h
      · cases h
    | eq A x y =>
      simp only [inferImpl] at h
      split at h
      · rename_i u hA
        split at h
        · rename_i hxy
          cases h
          simp only [Bool.and_eq_true] at hxy
          exact HasType.eq (ety hA) (chk hxy.1) (chk hxy.2)
        · cases h
      · cases h
    | refl A x =>
      simp only [inferImpl] at h
      split at h
      · rename_i u hA
        split at h
        · rename_i hx; cases h; exact HasType.refl (ety hA) (chk hx)
        · cases h
      · cases h
    | eqrec A x p px y e =>
      simp only [inferImpl] at h
      split at h
      · rename_i u pT hA hp
        split at h
        · rename_i hall
          cases h
          simp only [Bool.and_eq_true] at hall
          obtain ⟨⟨⟨⟨hx, hy⟩, hm⟩, hpx⟩, he⟩ := hall
          obtain ⟨v, hv⟩ := motiveOk_sound hm
          exact HasType.eqrec (v := v) (ety hA) (chk hx) (chk hy) (HasType.conv (ih _ _ _ hp) hv)
            (chk hpx) (chk he)
        · cases h
      · cases h

theorem checkImpl_sound {env : Env} {f Γ t T} (h : checkImpl env f Γ t T = true) :
    HasType env Γ t T :=
  checkWith_sound (inferImpl_sound f) h

theorem expectTypeImpl_sound {env : Env} {f Γ t u} (h : expectTypeImpl env f Γ t = some u) :
    HasType env Γ t (type u) :=
  expectTypeWith_sound (inferImpl_sound f) h

theorem checkDefs_sound (f : Nat) :
    ∀ (prog : List (Tm × Tm)) (env : Env), WfEnv env → checkDefs f env prog = true →
      WfEnv (env ++ prog) := by
  intro prog
  induction prog with
  | nil => intro env henv _; simpa using henv
  | cons td rest ih =>
    intro env henv h
    obtain ⟨T, d⟩ := td
    simp only [checkDefs] at h
    split at h
    · rename_i u hT
      simp only [Bool.and_eq_true] at h
      have henv' : WfEnv (env ++ [(T, d)]) :=
        WfEnv.snoc henv (expectTypeImpl_sound hT) (checkImpl_sound h.1)
      have := ih _ henv' h.2
      simpa using this
    · cases h

/-- **Algorithmic soundness (Part 2).** If the model of the Rust checker accepts a
program, for any fuel, then every definition is well-typed against the ones before it:
its type has type `Type u` and its body has that type (`WfEnv`). -/
theorem checkProgramImpl_sound {fuel : Nat} {prog : List (Tm × Tm)}
    (h : checkProgramImpl fuel prog = true) : WfEnv prog := by
  have := checkDefs_sound fuel prog [] WfEnv.nil h
  simpa using this

end TT

/-! # End-to-end: what an accepted program gives -/

namespace TT
open Tm

/-- If the checker model accepts a program (any fuel), and its definition `c` states
`0 = 1` (its stated type `T` is convertible to `Eq Nat 0 1`, e.g. written with defined
constants), then that definition's body has no normal form: no reduction sequence from it
ends in a term that cannot reduce further. Consistency *modulo normalization*; this theorem
by itself does not constrain the universe rules (it still holds with `Type u : Type u`). The
unconditional statement, which does depend on them, is `accepted_program_no_proof_of_zero_eq_one`
(Part 3). -/
theorem accepted_proof_of_zero_eq_one_has_no_normal_form {fuel : Nat} {prog : List (Tm × Tm)}
    {c : Nat} {T d t' : Tm} (h : checkProgramImpl fuel prog = true)
    (hc : prog[c]? = some (T, d)) (hT : Conv prog T (eq nat zero (succ zero)))
    (hr : Red prog d t') : ¬ Normal prog t' :=
  have hW := checkProgramImpl_sound h
  no_normal_form_of_proof_of_zero_eq_one hW (HasType.conv (wf_lookup hW hc).1 hT) hr

/-- Same for a stated type convertible to `Pi (A : Type 0), A`. -/
theorem accepted_proof_of_pi_type_var_has_no_normal_form {fuel : Nat} {prog : List (Tm × Tm)}
    {c : Nat} {T d t' : Tm} (h : checkProgramImpl fuel prog = true)
    (hc : prog[c]? = some (T, d)) (hT : Conv prog T (pi (type 0) (var 0)))
    (hr : Red prog d t') : ¬ Normal prog t' :=
  have hW := checkProgramImpl_sound h
  no_normal_form_of_proof_of_pi_type_var hW (HasType.conv (wf_lookup hW hc).1 hT) hr

/-! ### Non-vacuity checks
A checker that always says `false` would satisfy every soundness theorem above. These
kernel-evaluated examples (`decide`) show the model accepts real proofs and rejects bad ones. -/

/-- `(def add (Pi x Nat (Pi y Nat Nat)) (Lam x Nat (Lam y Nat (NatRec (Lam _ Nat Nat) y (Lam _ Nat (Lam ih Nat (Succ ih))) x))))` -/
def exAdd : Tm × Tm := (pi nat (pi nat nat),
  lam nat (lam nat (natrec (lam nat nat) (var 0) (lam nat (lam nat (succ (var 0)))) (var 1))))
/-- `0 + n = n` holds by computation (recursion is on the first argument). -/
def exAddZeroLeft : Tm × Tm :=
  (pi nat (eq nat (app (app (const 0) zero) (var 0)) (var 0)), lam nat (refl nat (var 0)))
/-- `n + 0 = n` is not definitional; `Refl` must be rejected. -/
def exAddZeroRight : Tm × Tm :=
  (pi nat (eq nat (app (app (const 0) (var 0)) zero) (var 0)), lam nat (refl nat (var 0)))

example : checkProgramImpl 50 [exAdd, exAddZeroLeft] = true := by decide
example : checkProgramImpl 50 [exAdd, exAddZeroRight] = false := by decide
-- `Type 0 : Type 0` is rejected (no type-in-type)
example : checkProgramImpl 50 [(type 0, type 0)] = false := by decide
-- `Refl` does not prove `0 = 1`
example : checkProgramImpl 50 [(eq nat zero (succ zero), refl nat zero)] = false := by decide
-- the polymorphic identity is not a proof of `Pi (A : Type 0), A`
example : checkProgramImpl 50 [(pi (type 0) (var 0), lam (type 0) (var 0))] = false := by decide
-- the identity at `Pi (A : Type 0), A -> A` is accepted
example : checkProgramImpl 50
    [(pi (type 0) (pi (var 0) (var 1)), lam (type 0) (lam (var 0) (var 0)))] = true := by decide

end TT

namespace TT
open Tm

/-! # Part 3: consistency, by a logical relation (reducibility) over closed instances

`RedTy E ℓ A P`: the term `A` reduces to a canonical type former whose meaning, as a
predicate `P` on terms, is built from smaller types; `ℓ` bounds the universes it may
mention (`type j` only for `j < ℓ`). Every universe level is handled (impredicative `Prop`
quantification in the universe case), so no fixed bound `K` is needed. -/

/-- Terms that reduce to a numeral. -/
inductive NatV (E : Env) : Tm → Prop where
  | zero {t} : Red E t zero → NatV E t
  | succ {t n} : Red E t (succ n) → NatV E n → NatV E t

/-- Reducible types of level `ℓ`, given the relation `lower j` for the levels `j < ℓ`. -/
inductive RT (E : Env) (lower : Nat → Tm → (Tm → Prop) → Prop) (ℓ : Nat) :
    Tm → (Tm → Prop) → Prop where
  | nat {A P} : Red E A nat → (∀ t, P t ↔ NatV E t) → RT E lower ℓ A P
  | eq {A P B x y} : Red E A (eq B x y) →
      (∀ t, P t ↔ (∃ B' x', Red E t (refl B' x')) ∧ Conv E x y) → RT E lower ℓ A P
  | pi {A P A1 B1 PA} (PB : Tm → Tm → Prop) : Red E A (pi A1 B1) → RT E lower ℓ A1 PA →
      (∀ a, PA a → RT E lower ℓ (inst B1 a) (PB a)) →
      (∀ f, P f ↔ ∀ a, PA a → PB a (app f a)) → RT E lower ℓ A P
  | univ {A P j} : j < ℓ → Red E A (type j) → (∀ T, P T ↔ ∃ Q, lower j T Q) → RT E lower ℓ A P

/-- `LowerRel E ℓ j` is `RedTy E j` for `j < ℓ` and empty otherwise. -/
def LowerRel (E : Env) : Nat → Nat → Tm → (Tm → Prop) → Prop
  | 0 => fun _ _ _ => False
  | n + 1 => fun j T P => (j < n ∧ LowerRel E n j T P) ∨ (j = n ∧ RT E (LowerRel E n) n T P)

def RedTy (E : Env) (ℓ : Nat) : Tm → (Tm → Prop) → Prop := RT E (LowerRel E ℓ) ℓ

theorem lowerRel_iff {E : Env} : ∀ (ℓ j : Nat) (T : Tm) (P : Tm → Prop),
    LowerRel E ℓ j T P ↔ j < ℓ ∧ RedTy E j T P
  | 0, j, T, P => by simp [LowerRel]
  | n + 1, j, T, P => by
    simp only [LowerRel]
    rw [lowerRel_iff n j T P]
    constructor
    · rintro (⟨h1, _, h2⟩ | ⟨rfl, h2⟩)
      · exact ⟨by omega, h2⟩
      · exact ⟨by omega, h2⟩
    · rintro ⟨h1, h2⟩
      by_cases hj : j < n
      · exact Or.inl ⟨hj, hj, h2⟩
      · have : j = n := by omega
        subst this; exact Or.inr ⟨rfl, h2⟩

/-! ## Reduction lemmas -/

theorem red_subst {env : Env} (hE : EnvClosed env) {t u : Tm} (h : Red env t u) (σ : Nat → Tm) :
    Red env (t.subst σ) (u.subst σ) := by
  induction h with
  | refl => exact Red.refl
  | tail _ s ih => exact red_trans ih (par_red (par_subst hE (step_par s) σ σ (fun _ => par_rfl _)))

theorem red_inst {env : Env} (hE : EnvClosed env) {B B' : Tm} (h : Red env B B') (a : Tm) :
    Red env (inst B a) (inst B' a) := red_subst hE h _

theorem red_nat_inv {env : Env} {X : Tm} (h : Red env nat X) : X = nat :=
  red_of_normal (fun _ s => by cases s) h

theorem red_zero_inv {env : Env} {X : Tm} (h : Red env zero X) : X = zero :=
  red_of_normal (fun _ s => by cases s) h

/-- Two reducts of one term that are rigid have the same head. -/
theorem red_red_hd {env : Env} (hE : EnvClosed env) {A C1 C2 : Tm} (h1 : Red env A C1)
    (h2 : Red env A C2) (r1 : Rigid C1) (r2 : Rigid C2) : hd C1 = hd C2 :=
  conv_rigid_hd hE r1 r2 (Conv.trans (Conv.symm (red_conv h1)) (red_conv h2))

/-! ## `NatV` is closed under reduction -/

theorem natV_back {E : Env} {t t' : Tm} (r : Red E t t') (h : NatV E t') : NatV E t := by
  cases h with
  | zero h => exact NatV.zero (red_trans r h)
  | succ h hn => exact NatV.succ (red_trans r h) hn

theorem natV_fwd {E : Env} (hE : EnvClosed E) {t : Tm} (h : NatV E t) :
    ∀ {t'}, Red E t t' → NatV E t' := by
  induction h with
  | zero h =>
    intro t' r
    obtain ⟨w, h1, h2⟩ := red_confluent hE h r
    rw [red_zero_inv h1] at h2
    exact NatV.zero h2
  | succ h _ ih =>
    intro t' r
    obtain ⟨w, h1, h2⟩ := red_confluent hE h r
    obtain ⟨n', rfl, hn⟩ := red_succ_inv h1
    exact NatV.succ h2 (ih hn)

/-! ## Reducible types: closure under reduction, inversion -/

section RTLemmas
variable {E : Env} {L : Nat → Tm → (Tm → Prop) → Prop} {ℓ : Nat}

theorem rt_back {A A' : Tm} {P : Tm → Prop} (r : Red E A' A) (h : RT E L ℓ A P) : RT E L ℓ A' P := by
  cases h with
  | nat h1 h2 => exact RT.nat (red_trans r h1) h2
  | eq h1 h2 => exact RT.eq (red_trans r h1) h2
  | pi PB h1 h2 h3 h4 => exact RT.pi PB (red_trans r h1) h2 h3 h4
  | univ hj h1 h2 => exact RT.univ hj (red_trans r h1) h2

theorem rt_ext {A : Tm} {P P' : Tm → Prop} (h : RT E L ℓ A P) (e : ∀ t, P t ↔ P' t) :
    RT E L ℓ A P' := by
  cases h with
  | nat h1 h2 => exact RT.nat h1 (fun t => (e t).symm.trans (h2 t))
  | eq h1 h2 => exact RT.eq h1 (fun t => (e t).symm.trans (h2 t))
  | pi PB h1 h2 h3 h4 => exact RT.pi PB h1 h2 h3 (fun t => (e t).symm.trans (h4 t))
  | univ hj h1 h2 => exact RT.univ hj h1 (fun t => (e t).symm.trans (h2 t))

theorem rt_fwd (hE : EnvClosed E) {A : Tm} {P : Tm → Prop} (h : RT E L ℓ A P) :
    ∀ {A'}, Red E A A' → RT E L ℓ A' P := by
  induction h with
  | nat h1 h2 =>
    intro A' r
    obtain ⟨w, w1, w2⟩ := red_confluent hE h1 r
    rw [red_nat_inv w1] at w2
    exact RT.nat w2 h2
  | eq h1 h2 =>
    intro A' r
    obtain ⟨w, w1, w2⟩ := red_confluent hE h1 r
    obtain ⟨B', x', y', rfl, _, hx, hy⟩ := red_eq_inv w1
    refine RT.eq w2 (fun t => (h2 t).trans ?_)
    have cx := red_conv hx
    have cy := red_conv hy
    exact and_congr Iff.rfl ⟨fun c => Conv.trans (Conv.trans (Conv.symm cx) c) cy,
      fun c => Conv.trans (Conv.trans cx c) (Conv.symm cy)⟩
  | pi PB h1 _ _ h4 ihA ihB =>
    intro A' r
    obtain ⟨w, w1, w2⟩ := red_confluent hE h1 r
    obtain ⟨A2, B2, rfl, ha, hb⟩ := red_pi_inv w1
    exact RT.pi PB w2 (ihA ha) (fun a pa => ihB a pa (red_inst hE hb a)) h4
  | univ hj h1 h2 =>
    intro A' r
    obtain ⟨w, w1, w2⟩ := red_confluent hE h1 r
    rw [red_type_inv w1] at w2
    exact RT.univ hj w2 h2

theorem rt_nat_inv {P : Tm → Prop} (h : RT E L ℓ nat P) : ∀ t, P t ↔ NatV E t := by
  cases h with
  | nat _ h2 => exact h2
  | eq h1 => cases red_nat_inv h1
  | pi _ h1 => cases red_nat_inv h1
  | univ _ h1 => cases red_nat_inv h1

theorem rt_type_inv {j : Nat} {P : Tm → Prop} (h : RT E L ℓ (type j) P) :
    j < ℓ ∧ ∀ T, P T ↔ ∃ Q, L j T Q := by
  cases h with
  | nat h1 => cases red_type_inv h1
  | eq h1 => cases red_type_inv h1
  | pi _ h1 => cases red_type_inv h1
  | univ hj h1 h2 => cases red_type_inv h1; exact ⟨hj, h2⟩

theorem rt_eq_inv {B x y : Tm} {P : Tm → Prop} (h : RT E L ℓ (eq B x y) P) :
    ∀ t, P t ↔ (∃ B' x', Red E t (refl B' x')) ∧ Conv E x y := by
  cases h with
  | nat h1 => obtain ⟨_, _, _, h, _⟩ := red_eq_inv h1; cases h
  | eq h1 h2 =>
    obtain ⟨_, _, _, h, _, hx, hy⟩ := red_eq_inv h1
    cases h
    intro t
    refine (h2 t).trans (and_congr Iff.rfl ?_)
    have cx := red_conv hx
    have cy := red_conv hy
    exact ⟨fun c => Conv.trans (Conv.trans cx c) (Conv.symm cy),
      fun c => Conv.trans (Conv.trans (Conv.symm cx) c) cy⟩
  | pi _ h1 => obtain ⟨_, _, _, h, _⟩ := red_eq_inv h1; cases h
  | univ _ h1 => obtain ⟨_, _, _, h, _⟩ := red_eq_inv h1; cases h

theorem rt_pi_inv {A B : Tm} {P : Tm → Prop} (h : RT E L ℓ (pi A B) P) :
    ∃ (A1 B1 : Tm) (PA : Tm → Prop) (PB : Tm → Tm → Prop), Red E A A1 ∧ Red E B B1 ∧ RT E L ℓ A1 PA ∧
      (∀ a, PA a → RT E L ℓ (inst B1 a) (PB a)) ∧ ∀ f, P f ↔ ∀ a, PA a → PB a (app f a) := by
  cases h with
  | nat h1 => obtain ⟨_, _, h, _⟩ := red_pi_inv h1; cases h
  | eq h1 => obtain ⟨_, _, h, _⟩ := red_pi_inv h1; cases h
  | pi PB h1 h2 h3 h4 =>
    obtain ⟨_, _, h, ha, hb⟩ := red_pi_inv h1
    cases h
    exact ⟨_, _, _, PB, ha, hb, h2, h3, h4⟩
  | univ _ h1 => obtain ⟨_, _, h, _⟩ := red_pi_inv h1; cases h

end RTLemmas

/-! ## Levels -/

theorem rt_cumul {E : Env} {ℓ ℓ' : Nat} (hl : ℓ ≤ ℓ') {A : Tm} {P : Tm → Prop}
    (h : RedTy E ℓ A P) : RedTy E ℓ' A P := by
  unfold RedTy at *
  induction h with
  | nat h1 h2 => exact RT.nat h1 h2
  | eq h1 h2 => exact RT.eq h1 h2
  | pi PB h1 _ _ h4 ihA ihB => exact RT.pi PB h1 ihA ihB h4
  | univ hj h1 h2 =>
    refine RT.univ (by omega) h1 (fun T => (h2 T).trans ?_)
    constructor
    · rintro ⟨Q, hQ⟩; exact ⟨Q, (lowerRel_iff _ _ _ _).2 ⟨by omega, ((lowerRel_iff _ _ _ _).1 hQ).2⟩⟩
    · rintro ⟨Q, hQ⟩; exact ⟨Q, (lowerRel_iff _ _ _ _).2 ⟨hj, ((lowerRel_iff _ _ _ _).1 hQ).2⟩⟩

/-! ## Irrelevance: convertible reducible types have the same extension -/

theorem rt_irrel {E : Env} (hE : EnvClosed E) {ℓ : Nat} {A : Tm} {P : Tm → Prop}
    (h : RedTy E ℓ A P) : ∀ {ℓ' A' Q}, RedTy E ℓ' A' Q → Conv E A A' → ∀ t, P t ↔ Q t := by
  unfold RedTy at h
  induction h with
  | nat h1 h2 =>
    intro ℓ' A' Q h' c
    have c1 : Conv E nat A' := Conv.trans (Conv.symm (red_conv h1)) c
    cases h' with
    | nat g1 g2 => intro t; exact (h2 t).trans (g2 t).symm
    | eq g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | pi _ g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | univ _ g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
  | eq h1 h2 =>
    intro ℓ' A' Q h' c
    have c1 := Conv.trans (Conv.symm (red_conv h1)) c
    cases h' with
    | nat g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | eq g1 g2 =>
      obtain ⟨_, cx, cy⟩ := eq_inj hE (Conv.trans c1 (red_conv g1))
      intro t
      refine (h2 t).trans ((and_congr Iff.rfl ?_).trans (g2 t).symm)
      exact ⟨fun k => Conv.trans (Conv.trans (Conv.symm cx) k) cy,
        fun k => Conv.trans (Conv.trans cx k) (Conv.symm cy)⟩
    | pi _ g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | univ _ g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
  | pi PB h1 _ _ h4 ihA ihB =>
    intro ℓ' A' Q h' c
    have c1 := Conv.trans (Conv.symm (red_conv h1)) c
    cases h' with
    | nat g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | eq g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | pi PB' g1 g2 g3 g4 =>
      obtain ⟨cA, cB⟩ := pi_inj hE (Conv.trans c1 (red_conv g1))
      have eA := ihA g2 cA
      intro f
      refine (h4 f).trans (Iff.trans ?_ (g4 f).symm)
      constructor
      · intro hf a pa
        have pa' := (eA a).2 pa
        exact (ihB a pa' (g3 a pa) (conv_subst hE cB _) _).1 (hf a pa')
      · intro hf a pa
        exact (ihB a pa (g3 a ((eA a).1 pa)) (conv_subst hE cB _) _).2 (hf a ((eA a).1 pa))
    | univ _ g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
  | @univ A0 P0 j hj h1 h2 =>
    intro ℓ' A' Q h' c
    have c1 := Conv.trans (Conv.symm (red_conv h1)) c
    cases h' with
    | nat g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | eq g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | pi _ g1 => exact absurd (Conv.trans c1 (red_conv g1)) (conv_rigid_ne hE trivial trivial (by simp [hd]))
    | univ gj g1 g2 =>
      have e := type_inj hE (Conv.trans c1 (red_conv g1))
      subst e
      intro T
      refine (h2 T).trans (Iff.trans ?_ (g2 T).symm)
      constructor
      · rintro ⟨R, hR⟩; exact ⟨R, (lowerRel_iff _ _ _ _).2 ⟨gj, ((lowerRel_iff _ _ _ _).1 hR).2⟩⟩
      · rintro ⟨R, hR⟩; exact ⟨R, (lowerRel_iff _ _ _ _).2 ⟨hj, ((lowerRel_iff _ _ _ _).1 hR).2⟩⟩

/-- Extensions are closed under reduction of the member (both directions). -/
theorem rt_mem_red {E : Env} (hE : EnvClosed E) {ℓ : Nat} {A : Tm} {P : Tm → Prop}
    (h : RedTy E ℓ A P) : ∀ {t t'}, Red E t t' → (P t ↔ P t') := by
  unfold RedTy at h
  induction h with
  | nat _ h2 =>
    intro t t' r
    rw [h2, h2]; exact ⟨fun k => natV_fwd hE k r, natV_back r⟩
  | eq _ h2 =>
    intro t t' r
    rw [h2, h2]
    refine and_congr ⟨?_, ?_⟩ Iff.rfl
    · rintro ⟨B', x', k⟩
      obtain ⟨w, w1, w2⟩ := red_confluent hE k r
      obtain ⟨B'', x'', rfl, _, _⟩ := red_refl_inv w1
      exact ⟨_, _, w2⟩
    · rintro ⟨B', x', k⟩; exact ⟨B', x', red_trans r k⟩
  | pi PB _ _ _ h4 _ ihB =>
    intro t t' r
    rw [h4, h4]
    constructor
    · intro k a pa; exact (ihB a pa (red_app r Red.refl)).1 (k a pa)
    · intro k a pa; exact (ihB a pa (red_app r Red.refl)).2 (k a pa)
  | @univ A0 P0 j hj _ h2 =>
    intro t t' r
    rw [h2, h2]
    constructor
    · rintro ⟨Q, hQ⟩
      obtain ⟨hj', hR⟩ := (lowerRel_iff _ _ _ _).1 hQ
      exact ⟨Q, (lowerRel_iff _ _ _ _).2 ⟨hj', rt_fwd hE hR r⟩⟩
    · rintro ⟨Q, hQ⟩
      obtain ⟨hj', hR⟩ := (lowerRel_iff _ _ _ _).1 hQ
      exact ⟨Q, (lowerRel_iff _ _ _ _).2 ⟨hj', rt_back r hR⟩⟩

/-! ## Semantic types and membership -/

/-- `A` is a reducible type of level `ℓ`. -/
def IsTy (E : Env) (ℓ : Nat) (A : Tm) : Prop := ∃ P, RedTy E ℓ A P

/-- `t` belongs to (every reducible reading of) the type `A`. -/
def Mem (E : Env) (A t : Tm) : Prop := ∀ ℓ P, RedTy E ℓ A P → P t

section Sem
variable {E : Env}

theorem mem_of (hE : EnvClosed E) {ℓ : Nat} {A t : Tm} {P : Tm → Prop} (h : RedTy E ℓ A P) (ht : P t) : Mem E A t :=
  fun _ _ h' => (rt_irrel hE h h' Conv.refl t).1 ht

theorem isTy_conv (hE : EnvClosed E) {ℓ : Nat} {A A' : Tm} (h : IsTy E ℓ A) (c : Conv E A A') : IsTy E ℓ A' := by
  obtain ⟨P, hP⟩ := h
  obtain ⟨w, w1, w2⟩ := conv_joinable hE c
  exact ⟨P, rt_back w2 (rt_fwd hE hP w1)⟩

theorem mem_conv (hE : EnvClosed E) {A A' t : Tm} (h : Mem E A t) (c : Conv E A A') : Mem E A' t := by
  intro ℓ P hP
  obtain ⟨Q, hQ⟩ := isTy_conv hE ⟨P, hP⟩ (Conv.symm c)
  exact (rt_irrel hE hQ hP c t).1 (h _ _ hQ)

theorem mem_back (hE : EnvClosed E) {A t t' : Tm} (h : Mem E A t') (r : Red E t t') : Mem E A t :=
  fun _ _ hP => (rt_mem_red hE hP r).2 (h _ _ hP)

theorem isTy_cumul {ℓ ℓ' : Nat} {A : Tm} (hl : ℓ ≤ ℓ') (h : IsTy E ℓ A) : IsTy E ℓ' A := by
  obtain ⟨P, hP⟩ := h; exact ⟨P, rt_cumul hl hP⟩

theorem isTy_nat {ℓ : Nat} : IsTy E ℓ nat := ⟨NatV E, RT.nat Red.refl (fun _ => Iff.rfl)⟩

theorem mem_nat_iff {t : Tm} : Mem E nat t ↔ NatV E t := by
  constructor
  · intro h; exact h 0 _ (RT.nat Red.refl (fun _ => Iff.rfl))
  · intro h ℓ P hP; exact (rt_nat_inv hP t).2 h

theorem isTy_eq {ℓ : Nat} {B x y : Tm} : IsTy E ℓ (eq B x y) :=
  ⟨_, RT.eq Red.refl (fun _ => Iff.rfl)⟩

theorem mem_eq_iff {B x y e : Tm} :
    Mem E (eq B x y) e ↔ (∃ B' x', Red E e (refl B' x')) ∧ Conv E x y := by
  constructor
  · intro h; exact h 0 _ (RT.eq Red.refl (fun _ => Iff.rfl))
  · intro h ℓ P hP; exact (rt_eq_inv hP e).2 h

theorem isTy_type {ℓ j : Nat} (hj : j < ℓ) : IsTy E ℓ (type j) :=
  ⟨_, RT.univ hj Red.refl (fun _ => Iff.rfl)⟩

theorem mem_type_iff {j : Nat} {T : Tm} : Mem E (type j) T ↔ IsTy E j T := by
  constructor
  · intro h
    obtain ⟨Q, hQ⟩ := h (j + 1) _ (RT.univ (Nat.lt_succ_self j) Red.refl (fun _ => Iff.rfl))
    exact ⟨Q, ((lowerRel_iff _ _ _ _).1 hQ).2⟩
  · rintro ⟨Q, hQ⟩ ℓ P hP
    obtain ⟨hj, e⟩ := rt_type_inv hP
    exact (e T).2 ⟨Q, (lowerRel_iff _ _ _ _).2 ⟨hj, hQ⟩⟩

/-- Introduction for `Pi`. -/
theorem isTy_pi (hE : EnvClosed E) {ℓ : Nat} {A B : Tm} (hA : IsTy E ℓ A) (hB : ∀ a, Mem E A a → IsTy E ℓ (inst B a)) :
    IsTy E ℓ (pi A B) := by
  obtain ⟨PA, hPA⟩ := hA
  refine ⟨fun f => ∀ a, PA a → Mem E (inst B a) (app f a),
    RT.pi (fun a t => Mem E (inst B a) t) Red.refl hPA ?_ (fun _ => Iff.rfl)⟩
  intro a pa
  obtain ⟨Q, hQ⟩ := hB a (mem_of hE hPA pa)
  exact rt_ext hQ (fun t => ⟨fun k => mem_of hE hQ k, fun k => k _ _ hQ⟩)

theorem mem_pi (hE : EnvClosed E) {A B f : Tm} (h : ∀ a, Mem E A a → Mem E (inst B a) (app f a)) : Mem E (pi A B) f := by
  intro ℓ P hP
  obtain ⟨A1, B1, PA, PB, rA, rB, hA1, hB1, e⟩ := rt_pi_inv hP
  refine (e f).2 (fun a pa => ?_)
  have ma : Mem E A a := mem_conv hE (mem_of hE hA1 pa) (Conv.symm (red_conv rA))
  exact mem_conv hE (h a ma) (red_conv (red_inst hE rB a)) _ _ (hB1 a pa)

/-- Elimination for `Pi`, for any type `T` convertible to `pi A B`. -/
theorem pi_elim (hE : EnvClosed E) {ℓ : Nat} {T A B f a : Tm} (hT : IsTy E ℓ T) (c : Conv E T (pi A B))
    (hf : Mem E T f) (ha : Mem E A a) : IsTy E ℓ (inst B a) ∧ Mem E (inst B a) (app f a) := by
  obtain ⟨P, hP⟩ := isTy_conv hE hT c
  have hf' := mem_conv hE hf c _ _ hP
  obtain ⟨A1, B1, PA, PB, rA, rB, hA1, hB1, e⟩ := rt_pi_inv hP
  have pa : PA a := mem_conv hE ha (red_conv rA) _ _ hA1
  have hb := hB1 a pa
  have back : Red E (inst B a) (inst B1 a) := red_inst hE rB a
  exact ⟨⟨_, rt_back back hb⟩, mem_conv hE (mem_of hE hb ((e f).1 hf' a pa)) (Conv.symm (red_conv back))⟩

end Sem

/-! ## Semantic contexts -/

/-- `σ` instantiates `Γ` (levels `Ls`) by members of its types (closed instances). -/
def SemCtx (E : Env) : Ctx → List Nat → (Nat → Tm) → Prop
  | [], [], _ => True
  | A :: Γ, l :: Ls, σ => SemCtx E Γ Ls (fun i => σ (i + 1)) ∧
      IsTy E l (A.subst (fun i => σ (i + 1))) ∧ Mem E (A.subst (fun i => σ (i + 1))) (σ 0)
  | _, _, _ => False

theorem lift_subst_eq (A : Tm) (k : Nat) (σ : Nat → Tm) :
    (A.lift k).subst σ = A.subst (fun i => σ (i + k)) := by
  simp only [Tm.lift, ren_subst]

theorem semCtx_var {E : Env} : ∀ {Γ : Ctx} {Ls : List Nat} {σ : Nat → Tm} {i : Nat} {A : Tm},
    SemCtx E Γ Ls σ → Γ[i]? = some A →
    IsTy E (Ls.getD i 0) ((A.lift (i + 1)).subst σ) ∧
      Mem E ((A.lift (i + 1)).subst σ) (σ i)
  | [], _, _, _, _, _, h => by simp at h
  | _ :: _, [], _, _, _, hs, _ => by simp [SemCtx] at hs
  | B :: Γ, l :: Ls, σ, 0, A, hs, h => by
    simp at h; subst h
    obtain ⟨_, h2, h3⟩ := hs
    rw [lift_subst_eq]
    exact ⟨h2, h3⟩
  | B :: Γ, l :: Ls, σ, i + 1, A, hs, h => by
    simp at h
    obtain ⟨h1, _, _⟩ := hs
    obtain ⟨k2, k3⟩ := semCtx_var h1 h
    rw [lift_subst_eq] at k2 k3 ⊢
    have e : (fun j => (fun k => σ (k + 1)) (j + (i + 1))) = (fun j => σ (j + (i + 1 + 1))) := by
      funext j; congr 1
    rw [e] at k2 k3
    exact ⟨k2, k3⟩

/-- `(B.subst (upSub σ))` instantiated with `a` is `B.subst (scons a σ)`. -/
theorem inst_upSub (B a : Tm) (σ : Nat → Tm) : inst (B.subst (upSub σ)) a = B.subst (scons a σ) := by
  simp only [inst, subst_subst]
  apply subst_ext; intro i
  cases i with
  | zero => rfl
  | succ i => simp only [upSub, scons, ren_subst]; exact subst_var _

theorem semCtx_cons {E : Env} {Γ : Ctx} {Ls : List Nat} {σ : Nat → Tm} {A a : Tm} {l : Nat}
    (hs : SemCtx E Γ Ls σ) (hA : IsTy E l (A.subst σ)) (ha : Mem E (A.subst σ) a) :
    SemCtx E (A :: Γ) (l :: Ls) (scons a σ) := ⟨hs, hA, ha⟩

/-! ## Fundamental lemma -/

/-- Semantic validity (in the full environment `E`) of the definitions of `env0`. -/
def EnvValid (E env0 : Env) : Prop :=
  ∀ (c : Nat) (T d : Tm), env0[c]? = some (T, d) →
    ∃ ℓ, ∀ σ : Nat → Tm, IsTy E ℓ (T.subst σ) ∧ Mem E (T.subst σ) d

/-- Every typing derivation (over a prefix `env0` of `E`) is sound for the logical relation,
for every closed-instance substitution, at one level `ℓ` uniform in `σ`. -/
theorem fundamental {E : Env} (hE : EnvClosed E) {env0 : Env} (hpre : ∃ r, E = env0 ++ r)
    (hV : EnvValid E env0) {Γ : Ctx} {t A : Tm} (h : HasType env0 Γ t A) :
    ∀ Ls, ∃ ℓ, ∀ σ, SemCtx E Γ Ls σ → IsTy E ℓ (A.subst σ) ∧ Mem E (A.subst σ) (t.subst σ) := by
  obtain ⟨r, hr⟩ := hpre
  induction h with
  | @type Γ u =>
    intro Ls
    refine ⟨u + 2, fun σ _ => ?_⟩
    simp only [Tm.subst]
    exact ⟨isTy_type (by omega), mem_type_iff.2 (isTy_type (by omega))⟩
  | @var Γ i A hi =>
    intro Ls
    exact ⟨Ls.getD i 0, fun σ hs => semCtx_var hs hi⟩
  | @const Γ c T d hc =>
    intro Ls
    obtain ⟨ℓ, hl⟩ := hV c T d hc
    refine ⟨ℓ, fun σ _ => ⟨(hl σ).1, ?_⟩⟩
    exact mem_back hE (hl σ).2 (red_single (Step.delta (by rw [hr]; exact lookup_append r hc)))
  | nat =>
    intro Ls
    refine ⟨1, fun σ _ => ?_⟩
    simp only [Tm.subst]
    exact ⟨isTy_type (by omega), mem_type_iff.2 isTy_nat⟩
  | zero =>
    intro Ls
    refine ⟨0, fun σ _ => ?_⟩
    simp only [Tm.subst]
    exact ⟨isTy_nat, mem_nat_iff.2 (NatV.zero Red.refl)⟩
  | @succ Γ n hn ih =>
    intro Ls
    obtain ⟨_, k⟩ := ih Ls
    refine ⟨0, fun σ hs => ?_⟩
    have k' := (k σ hs).2
    simp only [Tm.subst] at k' ⊢
    exact ⟨isTy_nat, mem_nat_iff.2 (NatV.succ Red.refl (mem_nat_iff.1 k'))⟩
  | @pi Γ A B u v hA hB ihA ihB =>
    intro Ls
    obtain ⟨_, kA⟩ := ihA Ls
    obtain ⟨_, kB⟩ := ihB (u :: Ls)
    refine ⟨max u v + 1, fun σ hs => ?_⟩
    have kA' := (kA σ hs).2
    simp only [Tm.subst] at kA' ⊢
    have hAσ : IsTy E u (A.subst σ) := mem_type_iff.1 kA'
    refine ⟨isTy_type (by omega), mem_type_iff.2 (isTy_pi hE (isTy_cumul (by omega) hAσ) ?_)⟩
    intro a ha
    have kB' := (kB (scons a σ) (semCtx_cons hs hAσ ha)).2
    simp only [Tm.subst] at kB'
    rw [inst_upSub]
    exact isTy_cumul (by omega) (mem_type_iff.1 kB')
  | @lam Γ A b B u hA hb ihA ihb =>
    intro Ls
    obtain ⟨_, kA⟩ := ihA Ls
    obtain ⟨ℓb, kb⟩ := ihb (u :: Ls)
    refine ⟨max u ℓb, fun σ hs => ?_⟩
    have kA' := (kA σ hs).2
    simp only [Tm.subst] at kA' ⊢
    have hAσ : IsTy E u (A.subst σ) := mem_type_iff.1 kA'
    refine ⟨isTy_pi hE (isTy_cumul (by omega) hAσ) (fun a ha => ?_), mem_pi hE (fun a ha => ?_)⟩
    · rw [inst_upSub]; exact isTy_cumul (by omega) (kb _ (semCtx_cons hs hAσ ha)).1
    · have st := red_single (env := E)
        (Step.beta (A := A.subst σ) (b := b.subst (upSub σ)) (a := a))
      rw [inst_upSub] at st ⊢
      exact mem_back hE (kb _ (semCtx_cons hs hAσ ha)).2 st
  | @app Γ f a A B hf ha ihf iha =>
    intro Ls
    obtain ⟨ℓf, kf⟩ := ihf Ls
    obtain ⟨_, ka⟩ := iha Ls
    refine ⟨ℓf, fun σ hs => ?_⟩
    have kf' := kf σ hs
    simp only [Tm.subst] at kf'
    rw [inst_subst]
    exact pi_elim hE kf'.1 Conv.refl kf'.2 (ka σ hs).2
  | @natrec Γ p b s n u hp hb hs hn ihp ihb ihs ihn =>
    intro Ls
    obtain ⟨ℓp, kp⟩ := ihp Ls
    obtain ⟨_, kb⟩ := ihb Ls
    obtain ⟨ℓs, ks⟩ := ihs Ls
    obtain ⟨_, kn⟩ := ihn Ls
    refine ⟨u, fun σ hσ => ?_⟩
    have kp' := kp σ hσ
    have kb' := kb σ hσ
    have ks' := ks σ hσ
    have kn' := kn σ hσ
    simp only [Tm.subst, lift_subst_upSub, lift2_subst_upSub2, upSub, Tm.ren] at kp' kb' ks' kn' ⊢
    have key : ∀ m, NatV E m →
        Mem E (app (p.subst σ) m) (natrec (p.subst σ) (b.subst σ) (s.subst σ) m) := by
      intro m hm
      induction hm with
      | zero rz =>
        have c : Conv E (app (p.subst σ) zero) (app (p.subst σ) _) :=
          Conv.symm (red_conv (red_app Red.refl rz))
        exact mem_back hE (mem_conv hE kb'.2 c)
          (Red.tail (red_natrec Red.refl Red.refl Red.refl rz) Step.natrecZero)
      | @succ m k rs hk ih =>
        have e1 := pi_elim hE ks'.1 Conv.refl ks'.2 (mem_nat_iff.2 hk)
        rw [natrec_s_inst] at e1
        have e2 := pi_elim hE e1.1 Conv.refl e1.2 ih
        rw [natrec_res_inst] at e2
        have c : Conv E (app (p.subst σ) (succ k)) (app (p.subst σ) m) :=
          Conv.symm (red_conv (red_app Red.refl rs))
        exact mem_back hE (mem_conv hE e2.2 c)
          (Red.tail (red_natrec Red.refl Red.refl Red.refl rs) Step.natrecSucc)
    exact ⟨mem_type_iff.1 (pi_elim hE kp'.1 Conv.refl kp'.2 kn'.2).2, key _ (mem_nat_iff.1 kn'.2)⟩
  | @eq Γ A x y u hA hx hy ihA ihx ihy =>
    intro Ls
    refine ⟨u + 1, fun σ _ => ?_⟩
    simp only [Tm.subst]
    exact ⟨isTy_type (by omega), mem_type_iff.2 isTy_eq⟩
  | @refl Γ A x u hA hx ihA ihx =>
    intro Ls
    refine ⟨0, fun σ _ => ?_⟩
    simp only [Tm.subst]
    exact ⟨isTy_eq, mem_eq_iff.2 ⟨⟨_, _, Red.refl⟩, Conv.refl⟩⟩
  | @eqrec Γ A x p px y e u v hA hx hy hp hpx he ihA ihx ihy ihp ihpx ihe =>
    intro Ls
    obtain ⟨_, ky⟩ := ihy Ls
    obtain ⟨ℓp, kp⟩ := ihp Ls
    obtain ⟨_, kpx⟩ := ihpx Ls
    obtain ⟨_, ke⟩ := ihe Ls
    refine ⟨v, fun σ hσ => ?_⟩
    have ky' := ky σ hσ
    have kp' := kp σ hσ
    have kpx' := kpx σ hσ
    have ke' := ke σ hσ
    simp only [Tm.subst] at ky' kp' kpx' ke' ⊢
    obtain ⟨⟨B', x', re⟩, cxy⟩ := mem_eq_iff.1 ke'.2
    refine ⟨mem_type_iff.1 (pi_elim hE kp'.1 Conv.refl kp'.2 ky'.2).2, ?_⟩
    have c : Conv E (app (p.subst σ) (x.subst σ)) (app (p.subst σ) (y.subst σ)) :=
      Conv.cong_app Conv.refl cxy
    exact mem_back hE (mem_conv hE kpx'.2 c)
      (Red.tail (red_eqrec Red.refl Red.refl Red.refl Red.refl Red.refl re) Step.eqrecRefl)
  | @conv Γ t A B ht c ih =>
    intro Ls
    obtain ⟨ℓ, k⟩ := ih Ls
    refine ⟨ℓ, fun σ hσ => ?_⟩
    have c0 : Conv E A B := by rw [hr]; exact conv_env_weaken r c
    have c' : Conv E (A.subst σ) (B.subst σ) := conv_subst hE c0 σ
    exact ⟨isTy_conv hE (k σ hσ).1 c', mem_conv hE (k σ hσ).2 c'⟩

theorem envValid_of_wf {E : Env} (hE : EnvClosed E) {env0 : Env} (hW : WfEnv env0) :
    (∃ r, E = env0 ++ r) → EnvValid E env0 := by
  induction hW with
  | nil => intro _ c T d h; simp at h
  | @snoc env T0 d0 u _ _ hd ih =>
    rintro ⟨r, hr⟩
    have hpre : ∃ r', E = env ++ r' := ⟨(T0, d0) :: r, by rw [hr]; simp⟩
    have hV := ih hpre
    intro c T d h
    rw [List.getElem?_append] at h
    by_cases hc : c < env.length
    · simp only [hc, ↓reduceIte] at h
      exact hV c T d h
    · simp only [hc, ↓reduceIte, List.getElem?_singleton] at h
      split at h
      · cases h
        obtain ⟨ℓ, k⟩ := fundamental hE hpre hV hd []
        refine ⟨ℓ, fun σ => ?_⟩
        have k' := k σ trivial
        rwa [cl_subst (ty_cl hd)] at k'
      · cases h

/-! ## Consistency -/

theorem closed_sound {E : Env} (hW : WfEnv E) {t A : Tm} (h : HasType E [] t A) :
    ∃ ℓ, IsTy E ℓ A ∧ Mem E A t := by
  have hE := wf_envClosed hW
  have hpre : ∃ r, E = E ++ r := ⟨[], by simp⟩
  obtain ⟨ℓ, k⟩ := fundamental hE hpre (envValid_of_wf hE hW hpre) h []
  have k' := k var trivial
  rw [subst_var, subst_var] at k'
  exact ⟨ℓ, k'⟩

/-- **Consistency.** In a well-formed program, no closed term proves `0 = 1`. -/
theorem consistency {E : Env} (hW : WfEnv E) {t : Tm} :
    ¬ HasType E [] t (eq nat zero (succ zero)) := by
  intro h
  obtain ⟨_, _, k⟩ := closed_sound hW h
  exact zero_ne_succ (wf_envClosed hW) (mem_eq_iff.1 k).2

/-- No closed term inhabits `Pi (A : Type 0), A` (it would prove `0 = 1`). -/
theorem consistency_pi_type_var {E : Env} (hW : WfEnv E) {t : Tm} :
    ¬ HasType E [] t (pi (type 0) (var 0)) := fun h =>
  consistency hW (HasType.app h (HasType.eq (u := 0) HasType.nat HasType.zero (HasType.succ HasType.zero)))

/-- No universe contains itself: `Type u : Type u` is not derivable (closed). This is where the
predicative universe rule `Type u : Type (u+1)` is used: the semantic universe `type u` only
contains types of level `< u + 1`. -/
theorem no_type_in_type {E : Env} (hW : WfEnv E) {u : Nat} : ¬ HasType E [] (type u) (type u) := by
  intro h
  obtain ⟨_, _, k⟩ := closed_sound hW h
  obtain ⟨P, hP⟩ := mem_type_iff.1 k
  exact absurd (rt_type_inv hP).1 (Nat.lt_irrefl u)

/-- Every closed `Nat` term of a well-formed program reduces to a numeral. -/
theorem closed_nat_numeral {E : Env} (hW : WfEnv E) {t : Tm} (h : HasType E [] t nat) :
    NatV E t := by
  obtain ⟨_, _, k⟩ := closed_sound hW h
  exact mem_nat_iff.1 k

/-- End to end: if the checker model accepts a program, none of its definitions states `0 = 1`
(or anything convertible to it). -/
theorem accepted_program_no_proof_of_zero_eq_one {fuel : Nat} {prog : List (Tm × Tm)}
    (h : checkProgramImpl fuel prog = true) {c : Nat} {T d : Tm} (hc : prog[c]? = some (T, d)) :
    ¬ Conv prog T (eq nat zero (succ zero)) := fun hT =>
  have hW := checkProgramImpl_sound h
  consistency hW (HasType.conv (wf_lookup hW hc).1 hT)

/-- ... nor `Pi (A : Type 0), A`. -/
theorem accepted_program_no_proof_of_pi_type_var {fuel : Nat} {prog : List (Tm × Tm)}
    (h : checkProgramImpl fuel prog = true) {c : Nat} {T d : Tm} (hc : prog[c]? = some (T, d)) :
    ¬ Conv prog T (pi (type 0) (var 0)) := fun hT =>
  have hW := checkProgramImpl_sound h
  consistency_pi_type_var hW (HasType.conv (wf_lookup hW hc).1 hT)

/-- ... nor `Type u : Type u`: no accepted definition whose body is convertible to `Type u`
can have a stated type convertible to `Type u`. -/
theorem accepted_program_no_type_in_type {fuel : Nat} {prog : List (Tm × Tm)}
    (h : checkProgramImpl fuel prog = true) {c : Nat} {T d : Tm} (hc : prog[c]? = some (T, d))
    {u : Nat} (hd : Conv prog d (type u)) : ¬ Conv prog T (type u) := by
  intro hT
  have hW := checkProgramImpl_sound h
  obtain ⟨w, hw1, hw2⟩ := conv_joinable (wf_envClosed hW) hd
  have hwu : w = type u := red_type_inv hw2
  subst hwu
  have htu : HasType prog [] (type u) T := subject_reduction_red hW (wf_lookup hW hc).1 hw1
  exact no_type_in_type hW (HasType.conv htu hT)

end TT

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

#assert_std_axioms TT.conv_iff_joinable
#assert_std_axioms TT.pi_inj
#assert_std_axioms TT.eq_inj
#assert_std_axioms TT.conv_rigid_ne
#assert_std_axioms TT.subject_reduction
#assert_std_axioms TT.subject_reduction_red
#assert_std_axioms TT.no_normal_closed_proof_of_zero_eq_one
#assert_std_axioms TT.no_normal_form_of_proof_of_zero_eq_one
#assert_std_axioms TT.no_normal_closed_proof_of_pi_type_var
#assert_std_axioms TT.no_normal_form_of_proof_of_pi_type_var
#assert_std_axioms TT.open_env_not_confluent
#assert_std_axioms TT.checkProgramImpl_sound
#assert_std_axioms TT.accepted_proof_of_zero_eq_one_has_no_normal_form
#assert_std_axioms TT.accepted_proof_of_pi_type_var_has_no_normal_form
#assert_std_axioms TT.fundamental
#assert_std_axioms TT.consistency
#assert_std_axioms TT.consistency_pi_type_var
#assert_std_axioms TT.no_type_in_type
#assert_std_axioms TT.closed_nat_numeral
#assert_std_axioms TT.accepted_program_no_proof_of_zero_eq_one
#assert_std_axioms TT.accepted_program_no_proof_of_pi_type_var
#assert_std_axioms TT.accepted_program_no_type_in_type
