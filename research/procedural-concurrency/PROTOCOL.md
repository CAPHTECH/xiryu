# Procedural Concurrency DSFL PoC — Protocol & Semantics (#316)

This directory holds an isolated research prototype exploring a minimal procedural concurrency frontend that compiles finite, fixed-count processes under sequential consistency down to existing `.xry` models, leaving `xiryu-kernel`, `xiryu-forge-rs`, and the CLI untouched.

## 1. Execution Model & Transition Granularity

- **Finite state & fixed process instances**: `process Name(i in lo..hi)` statically instantiates `hi - lo + 1` processes. Local `const` bindings (e.g. `const j = 1 - i`) are folded per instance at compile time.
- **Sequential consistency**: global transitions interleave arbitrarily across enabled processes; no weak-memory store buffer is modeled implicitly.
- **Shared variables**: `shared name : bool|lo..hi = init` and fixed-size arrays `shared name[N] : bool|lo..hi = init`.
- **Statement granularity**:
  - Each top-level shared assignment (`flag[i] = true`, `turn = j`) is **one** atomic transition advancing that process's generated program counter (`pc_<Proc>_<i>`).
  - `await <expr>` evaluates `<expr>` and advances the PC in **one** transition (blocked when `<expr>` is false).
  - `atomic { stmt1; stmt2; ... }` merges the enclosed statements (an optional leading `await <expr>` followed by assignments) into **one** single transition and records an `atomic_block` assumption with source line span.
  - `critical { ... }` is an **observation-only section**: it adds **zero** implicit locks or exclusion. For `critical { skip }`, the process sits at its `critical` PC after entering and leaves `critical` on the next statement (e.g., `flag[i] = false`), matching the 1-transition exit+release granularity from Issue #316 (`10 / 20 / 32` reachable states). If `critical { ... }` contains non-`skip` statements, every PC inside the block is marked `in_critical`.
  - **Compound reads / expressions (explicit limit)**: in this minimal PoC, the expression on the RHS of an assignment or inside `await` is evaluated atomically within its statement transition. Splitting multi-variable reads into per-read temporary PCs is deferred follow-up work; when added, correspondence must project out temporary read PCs (weak bisimulation / stuttering equivalence on shared variables and user-visible control points).

## 2. Fairness & Properties

- **Safety (mutual exclusion)**: `invariant count(Worker.critical) <= 1` expands to pairwise `forbid pc_Worker_a==crit and pc_Worker_b==crit` clauses.
- **Deadlock freedom**: checked in Path B BFS (count of reachable states with zero enabled transitions).
- **Liveness (starvation freedom)**: fairness is an **explicit user assumption**, never enabled implicitly. In `mode ltl_complete`, the compiler adds explicit `p<i>_stay` stutter actions for idle/critical PCs, emits `weak_fair` **only** for the caller-specified processes, and checks `always_eventually pc_<Proc>_<i>==wait -> pc_<Proc>_<i>==crit`.
- **Verdict interpretation**:
  - `VERIFIED` (exit 0) in `mode bmc`: bounded only up to `steps` — NOT a proof beyond the horizon.
  - `VERIFIED` (exit 0) in `mode induction`: unbounded safety proof (DRAT-certified by `xiryu-kernel`).
  - `VERIFIED` (exit 0) in `mode ltl_complete`: complete fair liveness proof under the stated `weak_fair` assumptions.
  - `VIOLATION` (exit 1): concrete counterexample trace / lasso, reconstructed back to process IDs, source line numbers, statement text, shared-variable diffs, and paused-process interleaving spans.
  - `VACUOUS` (exit 3): contradictory assumptions (`assume`); NOT safety.
  - `INCONCLUSIVE` (exit 3): e.g. `k-induction` failed at the current `k` without helper invariants; NOT a violation and NOT safety.

## 3. Dual-Path Correspondence & Fault Injection

- **Path A (`.xry` lowering)**: `compile_to_xry()` lowers the AST to `.xry` and verifies it with the native `xiryu` binary (DRAT-certified via `xiryu-kernel`).
- **Path B (independent AST reference)**: `explore_ast_reference()` interprets the parsed procedural AST directly via BFS with **zero code shared** with `.xry` emission.
- An independent `.xry` BFS evaluator compares initial state, reachable state set, labeled transition edge set, deadlock set, and invariant violation verdict against Path B (exact 1-to-1 bijection).
- `run_path_a_fault_injection()` injects 3 compiler faults into Path A (`drop_await_guard`, `swap_atomic_or_seq_order`, `corrupt_assign_value`) and requires Path B correspondence to detect 3/3.

## 4. De-Atomization Diagnosis

For each `atomic { ... }` block, `analyze_atomicity()` tests:
1. `deatomized_declared`: split into individual transitions in source order.
2. `deatomized_reversed` (when the block holds 2 independent assignments): split in reversed order to expose store-reordering sensitivity.

Each block is classified with an explicit implementation assumption obligation:
- `REQUIRED_FOR_SEQUENTIAL_INTERLEAVING`: declared-order split violates safety → implementation MUST provide atomic execution (CAS, lock, or transaction).
- `SENSITIVE_TO_REORDERING`: declared-order split stays safe, reversed-order split violates safety → implementation need not fuse both writes under one lock, but MUST prevent store reordering (release-acquire / fence / SC).
- `REDUNDANT_UNDER_SC`: all tested splits stay safe under sequential consistency (still does not waive weak-memory checks outside this model).

## 5. Boundaries & Future Connections

- **Compositional verification (`#312` / `#313`)**: this frontend targets small finite subsystems; larger systems should expose each process's shared-variable interface as assume/guarantee contracts rather than flattening all instances into one monolithic `.xry`.
- **Execution-trace checking (`#29`)**: `ActionMap` binds every generated action ID to `(proc, pid, line, stmt_text, writes)`. Connecting to `xiryu trace check` / `conformance` requires instrumenting runtime events (writes, fences, critical entry/exit) with matching action labels and verifying that unobserved interleavings are reported explicitly rather than treated as safe.
- **No overclaiming**: model-level safety under sequential consistency does NOT establish that an implementation avoids data races, compiler/CPU reordering, or unmodeled behaviors.
