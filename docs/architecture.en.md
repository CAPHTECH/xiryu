# xiryu Architecture & Trust Boundary

## 1. The Core Problem: Self-Satisfying AI Verification
When an AI generates both a specification/implementation and a custom verifier from scratch, shared biases cause false negatives (a buggy verifier approving a buggy system).

## 2. Two-Layer Separation (Dragon vs. Rhino)

| Layer | Component | Trust Level | Responsibility |
| :--- | :--- | :--- | :--- |
| **Frontend (Dragon)** | `xiryu-forge` | **Untrusted** | Translates requirements into `.xry` / `.xrytt`, compiles to CNF, runs SAT solvers, reconstructs counterexamples, runs mutation tests. |
| **Backend (Rhino)** | `xiryu-kernel`, `xiryu-tt` | **Trusted (TCB)** | Zero-dependency Rust checkers that mechanically validate DRAT certificates or dependent-type proof terms. |

## 3. Dual Trusted Kernels
1. **`xiryu-kernel` (DRAT / RUP Checker):** Validates UNSAT certificates produced by CaDiCaL using Reverse Unit Propagation. Its soundness is formally proved in Lean 4 (`xiryu-proof/XiryuSoundness.lean`), and its Rust implementation is verified against panics/OOB via Kani.
2. **`xiryu-tt` (Dependent Type Checker):** Implements a minimal Martin-Löf style type theory (`Type u`, `Pi`, `Lam`, `App`, `Nat`, `NatRec`, `Eq`, `EqRec`). Any proof term synthesized by an AI must pass type-checking to be accepted (`QED`).

## 4. Meta-Verification (Mutation Testing)
To guard against vacuous specifications or translation bugs in the Untrusted layer, `mutator.py` systematically removes `rule` and `trans` lines one by one and asserts that the pipeline transitions from `VERIFIED` to `VIOLATION`.
