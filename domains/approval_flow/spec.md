# `approval_flow` Domain DSL Specification (`.aflow`)

A domain-specific formal language for finite-horizon safety verification of multi-stage approval workflows with role-based permissions (`deny`), boolean flags, bounded counters, and global assumptions.

Each `.aflow` file is lowered by `translator.py` into `.xry` intermediate representation (`mode bmc`) and verified by CaDiCaL + `xiryu-kernel` (DRAT).

## Lexical Rules
- One directive per line. Blank lines and `#` comment lines are ignored (no trailing `#` comments).
- Identifiers match `[A-Za-z_][A-Za-z0-9_]*`.

## Directives

| Directive | Required | Meaning |
| :--- | :---: | :--- |
| `horizon <N>` | No (default `5`) | Maximum step depth `N` (`0 <= N <= 12`) for bounded verification |
| `states <s1>, <s2>, ...` | Yes | Declared workflow states (`2..16` distinct identifiers) |
| `initial <state>` | Yes | Initial workflow state at step 0 (must be a declared state) |
| `roles <r1>, <r2>, ...` | Yes | Declared actor roles (`1..8` distinct identifiers) |
| `flags <f1>, <f2>, ...` | No | Boolean flags (`0..16` distinct identifiers; all start `false` at step 0) |
| `counter <name> <max>` | No | Bounded integer counter in `0..max` (`1 <= max <= 10`; starts at `0` at step 0) |
| `assume <guard>` | No | Global step invariant imposed at every reachable step `0..N` (contradicting initial values yields `VACUOUS`) |
| `deny <role> <transition>` | No | RBAC rule blocking `<transition>` when its actor has `<role>` |
| `transition <name>: <src> -> <dst> by <role> [clauses...]` | No | Named workflow step moving from `<src>` to `<dst>` performed by `<role>`. Unmodified flags/counters keep their values automatically |
| `forbid_state <state> [when <guard>]` | >= 1 prop | Safety property: `<state>` (with `<guard>` if given) must never be reachable within `horizon` steps |
| `forbid_flag <flag> [when <guard>]` | >= 1 prop | Safety property: `<flag>` (with `<guard>` if given) must never hold within `horizon` steps |
| `require_before state:<S> <flag>` | >= 1 prop | Ordering property: reaching state `<S>` while `<flag>` is `false` is forbidden |
| `require_before flag:<f1> <f2>` | >= 1 prop | Ordering property: `<f1>` becoming `true` while `<f2>` is `false` is forbidden |

## Guards & Transition Clauses

- A `<guard>` is a conjunction joined by `and` over atoms:
  - `<flag>` (flag is `true`)
  - `!<flag>` (flag is `false`)
  - `<counter> <op> <K>` where `<op>` is one of `==`, `!=`, `<`, `<=`, `>`, `>=` and `K` is a literal inside `0..max`.
- Optional `transition` clauses (each keyword at most once per transition, in any order):
  - `when <guard>`: transition is enabled only if `<guard>` holds.
  - `set <f1>, <f2>, ...`: sets listed flags to `true`.
  - `clear <f1>, <f2>, ...`: sets listed flags to `false`.
  - `inc <c1>, ...`: increments each listed counter (`c' = c + 1`); transition is enabled only while `c < max`.
  - `reset <c1>, ...`: resets each listed counter to `0`.
- A transition cannot both `set` and `clear` the same flag, nor both `inc` and `reset` the same counter.
- Denied transitions (`deny <role> <transition>`) never fire. Deadlocking states do not stutter implicitly.

## Guarantee Scope
Passing `xiryu.py domain check approval_flow` means ZERO verdict discrepancies were found against the independent explicit-state BFS oracle (`reference.py`) across the shipped examples and deterministic generated programs, and EVERY fault in `faults.py` was caught. This provides empirical confidence within the generator and fault suite, **not** a mathematical proof that `translator.py` is bug-free on arbitrary `.aflow` inputs. Once lowered to `.xry`, UNSAT certificates are still mechanically checked by `xiryu-kernel`.
