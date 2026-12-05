# xiryu Architecture & Trust Boundary

## 1. The Core Problem: Self-Satisfying AI Verification
When an AI generates both a specification/implementation and a custom verifier from scratch, shared biases cause false negatives (a buggy verifier approving a buggy system).

## 2. Two-Layer Separation (Dragon vs. Rhino)

| Layer | Component | Trust Level | Responsibility |
| :--- | :--- | :--- | :--- |
| **Domain Layer (Optional)** | `domains/<name>/` (`domain_engine.py`, `domain_forge.py`) | **Untrusted (Live-Gated)** | Translates domain-specific syntax into `.xry` IR. Every `domain verify` / `check --domain` runs the differential + `SEMANTIC_MUTANTS` corpus sufficiency (`>= 3` verdict-changing programs per listed semantic element) + `faults.py` injection gate live (fixed + fresh seeds, zero trusted `.gate.json`, heuristic AST/regex independence checks) before executing the validated translator snapshot. Executes domain Python locally without sandboxing. |
| **Frontend (Dragon)** | `xiryu-forge` | **Untrusted** | Translates requirements into `.xry` / `.xrytt`, compiles to CNF, runs SAT solvers, reconstructs counterexamples, runs mutation tests. |
| **Backend (Rhino)** | `xiryu-kernel`, `xiryu-tt` | **Trusted (TCB)** | Zero-dependency Rust checkers that mechanically validate DRAT certificates or dependent-type proof terms. |

Every UNSAT answer of the solver that leads to a verdict (`VERIFIED`, `INCONCLUSIVE`'s base cases, `VACUOUS`) is re-checked by `xiryu-kernel`. SAT answers (counterexample traces) are not kernel-checked.

## 3. Dual Trusted Kernels
1. **`xiryu-kernel` (DRAT / RUP Checker):** Validates UNSAT certificates produced by CaDiCaL. Added lemmas are checked by Reverse Unit Propagation only; RAT steps are not supported, which limits completeness (such a proof is `REJECTED`), not soundness. The Lean 4 file `xiryu-proof/XiryuSoundness.lean` (`cd xiryu-proof && lean XiryuSoundness.lean`, toolchain pinned to `leanprover/lean4:v4.36.0`) proves soundness of the abstract checker and of a Lean model of the implementation-level algorithm; the DIMACS/DRAT parsers are not modelled and the correspondence between that model and the Rust code is informal (`xiryu-proof/MODEL_GAP.md`). Kani (`cd xiryu-kernel && cargo kani`, 3 harnesses) checks only `is_rup` at small bounds (3 variables, clauses of up to 2 literals): no panics or out-of-bounds accesses (also for arbitrary `i32` literals), and bounded soundness (an accepted target is entailed). The DIMACS/DRAT parsers accept canonical tokens only: a header (any line whose first token is `p`) exactly `p cnf <nvars> <nclauses>` with unsigned decimal counts and any whitespace between the four tokens, a terminator that is exactly the token `0`, and nonzero literals `-?[1-9][0-9]*` (`-0`, `+0`, `00`, `+1`, `01` are input errors). `verify()` (the add/delete loop), the parsers and `main` are not covered by Kani; they are covered by unit/CLI tests and a brute-force oracle fuzz (`cargo test`).
2. **`xiryu-tt` (Dependent Type Checker):** Implements a minimal Martin-Löf style type theory (`Type u`, `Pi`, `Lam`, `App`, `Nat`, `NatRec`, `Eq`, `EqRec`). Any proof term synthesized by an AI must pass type-checking to be accepted (`QED`). Binders are alpha-renamed at parse time and duplicate definitions are rejected. There is no formal proof (Lean or Kani) for `xiryu-tt`; it is checked by tests only (`xiryu-kernel/tests/tt_cli.rs`). A file with no definitions is accepted vacuously, and very deeply nested terms overflow the stack (the process aborts; the input is not accepted).

## 4. Verification Pipeline (`check`)
1. Read the input once and parse + validate the `.xry` once (every literal is resolved to a typed atom: a `var`, or one value of an `enum`/`int`; each atom and step has its own CNF variable). Invalid input stops here: `[xiryu] SPEC ERROR: <msg>`, exit 2.
2. **Vacuity check:** `init` + all `rule`s at step 0 must be satisfiable. If CaDiCaL says UNSAT and the kernel certifies it, the result is `VACUOUS` (exit 3): every property would hold vacuously.
3. Verification phases, built lazily one at a time (a phase's CNF is constructed only when it is solved, so nothing deeper is built after the first SAT one):
   * `bmc`: one query per depth d = 0..N ("a `forbid` holds at exactly step d"), so a violation within N steps is found even if the run cannot be extended to N transitions, and the trace has the shallowest depth.
   * `induction`: the same base cases, then the inductive step (N+2 states without `init`, `forbid`s false at 0..N, some `forbid` at N+1). A base-case model is a `VIOLATION`; an inductive-step model is `INCONCLUSIVE` (counterexample to induction, possibly unreachable).
   * `ltl`: one lasso query (states 0..N, state N equal to an earlier state l, so Steps l..N-1 repeat forever). `VERIFIED` means only "no lasso within N steps"; a counterexample has exactly N transitions, not necessarily the shortest lasso.
4. A SAT answer is used only after its model is checked against the in-memory CNF (every variable assigned exactly once, every clause satisfied); otherwise `ERROR` (exit 2). For an UNSAT answer the kernel reads the compiled CNF bytes from stdin (`xiryu-kernel - proof.drat`), never the solver's working file or any other CNF file; only the (untrusted) DRAT proof is read from a file. Before the first certificate (or `xiryu-tt` proof) of a run, the runner checks that the binary speaks this protocol: `xiryu-kernel --protocol` must print exactly `xiryu-kernel protocol 2` (`xiryu-tt --protocol`: `xiryu-tt protocol 2`) and exit 0. Any other answer, e.g. the usage line (exit 2) of the older path-only kernel, which would open a file named `-` instead of reading stdin, is `ERROR` (exit 2: `kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build`), never a verdict.
5. If the kernel refuses any certificate: `REJECTED` (exit 4). A kernel that cannot be started, is killed by a signal or exits with an unexpected code is an `ERROR` (exit 2), not a rejection.

The full status / exit-code table is in the README ("Results and exit codes").

## 5. Meta-Verification (Mutation Testing)
To guard against vacuous specifications or translation bugs in the Untrusted layer, `mutator.py` requires the base spec to be `VERIFIED`, then removes `rule` and `trans` lines one by one. A mutant counts as caught only if it yields `VIOLATION`; `VERIFIED` is reported as `WARN` (the line is not needed for the property), and `INCONCLUSIVE` / `VACUOUS` / `REJECTED` / `SPEC ERROR` as `UNDECIDED`.
