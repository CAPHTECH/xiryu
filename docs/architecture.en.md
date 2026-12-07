# xiryu Architecture & Trust Boundary

## 1. The Core Problem: Self-Satisfying AI Verification
When an AI generates both a specification/implementation and a custom verifier from scratch, shared biases cause false negatives (a buggy verifier approving a buggy system).

## 2. Two-Layer Separation (龍 Dragon vs. 犀 Sai) & Five Language Surfaces

| Layer | Component | Trust Level | Responsibility |
| :--- | :--- | :--- | :--- |
| **Domain Layer (Declarative `.toml` — Standard)** | `declarative_domain.py`, `declarative_templates/*.toml`, `.dsl` | **Untrusted (Zero Python, Dual-Lowered)** | **Recommended** high-level domain layer (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, or custom single-file `.toml`). Parses `.dsl` once and lowers to Path A (`.xry`) and Path B (`BSemantics`), enforcing kernel-certified 1-step DRAT translation validation (`domain_tv.py`) plus budgeted explicit-state search (`explore` / `explore_induction` / `explore_ltl`) across `bmc`, `induction`, `ltl`, and `ltl_complete`. |
| **Domain Layer (Python DSFL — Escape Hatch)** | `domains/<name>/` (`domain_engine.py`, `domain_forge.py`) | **Untrusted (Live-Gated)** | **Canonical reference / escape hatch** when free-form domain syntax cannot fit a `.toml` schema (e.g. `domains/approval_flow/`). Every `domain verify` / `check --domain` runs the differential + `SEMANTIC_MUTANTS` corpus sufficiency (`>= 3` verdict-changing programs per value/position/context/boundary semantic mutant) + `faults.py` injection gate (source replacements & `.xry` output transforms; separating `verdict_mismatch`, `corpus_insufficient`, `fault_missed`, and `fault_maintenance`) live (or from an HMAC-authenticated pure-stdlib cache unless `--no-cache`) before executing the validated translator snapshot; each spec is evaluated by the independent `reference.py` snapshot and proved 1-step equivalent to `reference.py`'s `semantics()` (`domain_tv.py`: per-transition SAT obligations, UNSAT certified by `xiryu-kernel`); a verdict is reported only if these agree (`DOMAIN MISMATCH` exit 2 otherwise; reference over budget -> only a labelled 2-implementation verdict (`[xiryu] Assurance: translator+semantics`), only with a passing translation validation and inside the gate's size envelope, else INCONCLUSIVE exit 3 / exit 2). Executes domain Python locally without sandboxing. |
| **Frontend (龍, dragon)** | `xiryu-forge` (`bmc_compiler.py`, `refine.py`, `tt_bridge.py`, `mutator.py`, `declarative_meta.py`) | **Untrusted** | Compiles `.xry` and refinement obligations (`map.txt`) to CNF, runs SAT solvers, reconstructs counterexamples, synthesizes `.xrytt` boolean/macro equivalence & implication proofs (`tt_bridge.py`), and runs `.xry` / `.dsl` mutation tests. |
| **Backend (犀, sai)** | `xiryu-kernel` (~314-line checker core), `xiryu-tt` | **Trusted (TCB)** | Zero-dependency Rust proof checkers that mechanically validate RUP/DRAT UNSAT certificates (`xiryu-kernel`) or dependent-type proof terms (`xiryu-tt`). |

### Cohesion Across the 5 Language Surfaces

All five user-facing surfaces converge on the two minimal Rust TCB kernels (`xiryu-kernel` and `xiryu-tt`):

```mermaid
flowchart TD
    DSL["2. Declarative DSFL (.toml + .dsl)<br/>Recommended: workflow, state_machine,<br/>protocol, cluster, config_policy"]
    PYDSL["3. Custom Python DSFL (domains/&lt;name&gt;/, .aflow)<br/>Canonical Reference / Escape Hatch"]
    XRY["1. Core .xry IR<br/>Narrow-Waist State-Transition Spec<br/>(bmc / induction / ltl / ltl_complete)"]
    MAP["4. Refinement (map.txt / refine)<br/>.xry or Declarative .dsl Simulation"]
    XRYTT["5. Dependent-Type Proofs (.xrytt / prove)<br/>Standalone Proofs + tt_bridge.py<br/>(--equiv / --implies [--domain])"]
    K_SAT["xiryu-kernel (Rust TCB)<br/>~314-line RUP / DRAT Checker"]
    K_TT["xiryu-tt (Rust TCB)<br/>Dependent-Type Kernel"]

    DSL -->|"Path A (emit_xry) + Path B + 1-step DRAT TV"| XRY
    PYDSL -->|"translator.py + reference.py + 1-step DRAT TV"| XRY
    DSL -->|"refine --domain / --design-domain / --req-domain"| MAP
    XRY -->|"refine"| MAP
    XRY -->|"CNF + CaDiCaL UNSAT + DRAT"| K_SAT
    MAP -->|"Obligation CNFs + DRAT"| K_SAT
    DSL -->|"prove --equiv / --implies --domain"| XRYTT
    XRYTT -->|"Type-Check (NatRec / EqRec)"| K_TT
```

1. **Core `.xry` (`check`, `meta`, `forge`)**: the narrow-waist finite-state transition IR and direct specification language (`bmc`, `induction`, `ltl`, `ltl_complete`), supporting `var`/`enum`/`int`, `init`, `rule`/`assume`, `trans`, `action` (with `unchanged` and `havoc`), `forbid`/`invariant`, and LTL liveness/fairness.
2. **Declarative DSFL (`.toml` + `.dsl`)**: the **standard recommended** high-level domain layer (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, or project `.toml` files), dual-verified via Path A -> `.xry` + Path B explicit semantics + kernel-certified 1-step DRAT TV (`domain_tv.py`), with `domain extract` for infrastructure configs and `meta --domain` for reachability/mutation auditing.
3. **Custom Python DSFL (`domain_engine.py`, e.g. `domains/approval_flow/`)**: the **canonical reference / escape hatch** for free-form domain syntax backed by an independent `reference.py` (`evaluate()` + `semantics()`), acceptance gate, and 1-step DRAT TV. For standard project workflows, prefer declarative `workflow` or a custom `.toml` DSFL (zero untrusted Python, all 4 modes).
4. **Refinement (`map.txt` / `refine`)**: stuttering safety simulation check between two `.xry` or declarative `.dsl` (`--domain` / `--design-domain` / `--req-domain`) specs (pure `.xry`, both declarative, or mixed `.dsl` <-> `.xry`), enforcing 1-step DRAT TV on declarative specs and certifying every refinement obligation via DRAT + `xiryu-kernel`.
5. **Dependent-Type `.xrytt` (`prove`)**: standalone dependent-type theorem proving (`NatRec`, `EqRec`) **and** an active proof bridge (`prove --equiv` / `prove --implies [--domain ...] [--name ...] [-o OUT.xrytt]` in `xiryu-forge/tt_bridge.py`, plus `examples/poc_tt_bridge/macro_laws.xrytt`) that machine-checks propositional boolean and algebraic declarative `[exprs.*]` / `[properties.*]` macro laws over independent boolean atoms (<= 6 free boolean params, true nesting depth `<= 64` excluding flat associative `and`/`or`/`<->` chains, `<->` for unconstrained boolean equivalence and `==`/`!=` only when both sides are statically `Bool` — rejecting chained `a == b == c` and unprefixed `state_or_flag` operands unless `flag:`-prefixed — α-renaming prelude-colliding binders, and verifying `xiryu-tt` `QED [...]` output) in `xiryu-tt`.

Every UNSAT answer of the solver that leads to a verdict (`VERIFIED`, `REFINES`, `INCONCLUSIVE`'s base cases, `VACUOUS`, and 1-step `domain_tv` obligations) is re-checked by `xiryu-kernel`. SAT answers (counterexample traces) are checked against every CNF clause and replayed where applicable, not kernel-checked.

## 3. Dual Trusted Kernels
1. **`xiryu-kernel` (DRAT / RUP Checker):** Validates UNSAT certificates produced by CaDiCaL. Added lemmas are checked by Reverse Unit Propagation only; RAT steps are not supported, which limits completeness (such a proof is `REJECTED`), not soundness. The Lean 4 file `xiryu-proof/XiryuSoundness.lean` (`cd xiryu-proof && lean XiryuSoundness.lean`, toolchain pinned to `leanprover/lean4:v4.36.0`) proves soundness of the abstract checker and of a Lean model of the implementation-level algorithm; the DIMACS/DRAT parsers are not modelled and the correspondence between that model and the Rust code is informal (`xiryu-proof/MODEL_GAP.md`). Kani (`cd xiryu-kernel && cargo kani`, 3 harnesses) checks only `is_rup` at small bounds (3 variables, clauses of up to 2 literals): no panics or out-of-bounds accesses (also for arbitrary `i32` literals), and bounded soundness (an accepted target is entailed). The DIMACS/DRAT parsers accept canonical tokens only: a header (any line whose first token is `p`) exactly `p cnf <nvars> <nclauses>` with unsigned decimal counts and any whitespace between the four tokens, a terminator that is exactly the token `0`, and nonzero literals `-?[1-9][0-9]*` (`-0`, `+0`, `00`, `+1`, `01` are input errors). `verify()` (the add/delete loop), the parsers and `main` are not covered by Kani; they are covered by unit/CLI tests and a brute-force oracle fuzz (`cargo test`).
2. **`xiryu-tt` (Dependent Type Checker):** Implements a minimal Martin-Löf style type theory (`Type u`, `Pi`, `Lam`, `App`, `Nat`, `NatRec`, `Eq`, `EqRec`). Any proof term synthesized by an AI must pass type-checking to be accepted (`QED`). Binders are alpha-renamed at parse time and duplicate definitions are rejected. There is no formal proof (Lean or Kani) for `xiryu-tt`; it is checked by tests only (`xiryu-kernel/tests/tt_cli.rs`). A file with no definitions is accepted vacuously, and very deeply nested terms overflow the stack (the process aborts; the input is not accepted).

## 4. Verification Pipeline (`check`)
1. Read the input once and parse + validate the `.xry` once (every literal is resolved to a typed atom: a `var`, or one value of an `enum`/`int`; each atom and step has its own CNF variable). Invalid input stops here: `[xiryu] SPEC ERROR: <msg>`, exit 2.
2. **Vacuity check:** `init` + all `rule` / `assume` constraints at step 0 must be satisfiable. If CaDiCaL says UNSAT and the kernel certifies it, the result is `VACUOUS` (exit 3): every property would hold vacuously.
3. Verification phases, built lazily one at a time (a phase's CNF is constructed only when it is solved, so nothing deeper is built after the first SAT one):
   * `bmc`: one query per depth d = 0..N ("a `forbid` or negated `invariant` holds at exactly step d"), so a violation within N steps is found even if the run cannot be extended to N transitions, and the trace has the shallowest depth.
   * `induction`: the same base cases, then the inductive step (N+2 states without `init`, `forbid`s false / `invariant`s true at 0..N, some `forbid` or negated `invariant` at N+1). A base-case model is a `VIOLATION`; an inductive-step model is `INCONCLUSIVE` (counterexample to induction, possibly unreachable).
   * `ltl` / `ltl_complete`: `ltl` runs one fair lasso query (states 0..N, state N equal to an earlier state l, so Steps l..N-1 repeat forever; `VERIFIED` means only "no fair lasso within N steps"); `ltl_complete` adds a DRAT-certified simple product-path completeness query for unbounded fair liveness (`INFINITE-STEP VERIFIED (complete LTL, steps=N)`).
4. A SAT answer is used only after its model is checked against the in-memory CNF (every variable assigned exactly once, every clause satisfied); otherwise `ERROR` (exit 2). For an UNSAT answer the kernel reads the compiled CNF bytes from stdin (`xiryu-kernel - proof.drat`), never the solver's working file or any other CNF file; only the (untrusted) DRAT proof is read from a file. Before the first certificate (or `xiryu-tt` proof) of a run, the runner checks that the binary speaks this protocol: `xiryu-kernel --protocol` must print exactly `xiryu-kernel protocol 2` (`xiryu-tt --protocol`: `xiryu-tt protocol 2`) and exit 0. Any other answer, e.g. the usage line (exit 2) of the older path-only kernel, which would open a file named `-` instead of reading stdin, is `ERROR` (exit 2: `kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build`), never a verdict.
5. If the kernel refuses any certificate: `REJECTED` (exit 4). A kernel that cannot be started, is killed by a signal or exits with an unexpected code is an `ERROR` (exit 2), not a rejection.

The full status / exit-code table is in the README ("Results and exit codes").

## 5. Meta-Verification (Mutation Testing)
To guard against vacuous specifications, dead branches, or translation bugs in the Untrusted layer, `mutator.py` (for `.xry`) requires the base spec to be `VERIFIED`, then deletes `rule`, `assume`, `trans`, and fairness (`fair` / `weak_fair` / `strong_fair`) lines one by one and replaces each `action` guard with `true` (respecting trailing `#` comments and `include`d files). A mutant counts as caught only if it yields `VIOLATION`; `VERIFIED` is reported as `WARN` (the line is not needed for the property), and `INCONCLUSIVE` / `VACUOUS` / `REJECTED` / `SPEC ERROR` as `UNDECIDED`. For declarative `.dsl` specs, `declarative_meta.py` (`xiryu.py meta --domain`) adds a pre-mutation BFS reachability pass over Path B (`DEAD STATE` / `DEAD ACTION`) plus domain-level guard/conjunct/`apply`-effect/constraint/config mutations.
