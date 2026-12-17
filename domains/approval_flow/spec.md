# `approval_flow` DSFL Specification (`.aflow`)

A domain-specific formal language for finite-horizon safety verification of multi-stage approval workflows with role-based permissions (`deny`), named users holding multiple roles (`user`), actor tracking (`records` / `record` / `clear_record`), separation of duties (`actor != <slot>`, `separate`), boolean flags, bounded counters, and global assumptions.

Each `.aflow` file is lowered by `translator.py` into `.xry` intermediate representation (`mode bmc`) and verified by CaDiCaL + `xiryu-kernel` (DRAT).

## Lexical Rules
- One directive per line. Blank lines and `#` comment lines are ignored (no trailing `#` comments).
- Identifiers match `[A-Za-z_][A-Za-z0-9_]*`.
- When one or more `user` declarations are present: `user` names and `transition` names must not contain `__`, and `none`, `actor`, `record`, and `clear_record` are reserved identifiers that cannot be used as `user`, `records`, `flags`, or `counters` names. (Classic specs without `user` have no new reserved names.)

## Directives

| Directive | Required | Meaning |
| :--- | :---: | :--- |
| `horizon <N>` | No (default `5`) | Maximum step depth `N` (`0 <= N <= 12`) for bounded verification |
| `states <s1>, <s2>, ...` | Yes | Declared workflow states (`2..16` distinct identifiers) |
| `initial <state>` | Yes | Initial workflow state at step 0 (must be a declared state) |
| `roles <r1>, <r2>, ...` | Yes | Declared actor roles (`1..8` distinct identifiers) |
| `user <name>: <r1>, <r2>, ...` | No | Named actor (`0..6` users) holding a non-empty subset (`1..8`) of declared roles. User names must be disjoint from roles, states, flags, counters, records, `none`, and `actor` |
| `records <slot1>, <slot2>, ...` | No | Actor-tracking slots (`0..4` distinct identifiers; requires >= 1 `user`; all start `none` at step 0; disjoint from users, roles, flags, counters, `none`, `actor`) |
| `flags <f1>, <f2>, ...` | No | Boolean flags (`0..16` distinct identifiers; all start `false` at step 0) |
| `counter <name> <max>` | No | Bounded integer counter in `0..max` (`1 <= max <= 10`; starts at `0` at step 0) |
| `assume <guard>` | No | Global step invariant imposed at every reachable step `0..N` (contradicting initial values yields `VACUOUS`) |
| `deny <role\|user> <transition>` | No | RBAC rule blocking `<transition>`. **Role-only specs (no `user`)**: `<role>` must be a declared role; it blocks `<transition>` when its declared role is `<role>` (naming another declared role is a no-op). **User mode (`user` declared)**: `deny <role> <transition>` blocks every eligible user who holds `<role>` (**deny-overrides**, even if that user holds another allowed role on the transition), and `deny <user> <transition>` blocks that specific user |
| `transition <name>: <src> -> <dst> by <r1>[, <r2>, ...] [clauses...]` | No (<= 32 in user mode) | Named workflow step moving from `<src>` to `<dst>`. Multiple comma-separated roles are allowed in user mode (any user holding >= 1 listed role is eligible; in user mode, `transition` declarations must be `<= 32` and expanded `(transition, eligible_user)` actions must be `<= 64`). Unmodified flags, counters, and record slots keep their values automatically |
| `forbid_state <state> [when <guard>]` | >= 1 prop | Safety property: `<state>` (with `<guard>` if given) must never be reachable within `horizon` steps |
| `forbid_flag <flag> [when <guard>]` | >= 1 prop | Safety property: `<flag>` (with `<guard>` if given) must never hold within `horizon` steps |
| `require_before state:<S> <flag>` | >= 1 prop | Safety property: any reachable state in `<S>` where `<flag>` is `false` is forbidden |
| `require_before flag:<f1> <f2>` | >= 1 prop | Safety property: any reachable state where `<f1>` is `true` and `<f2>` is `false` is forbidden |
| `separate <slot1> <slot2>` | >= 1 prop | Separation of duties property (requires >= 1 `user` and two distinct declared `records` slots): forbids any reachable state where `<slot1>` and `<slot2>` hold the same declared user (`!= none`) |

## State-Space Limits
To keep both explicit reference exploration and CNF translation bounded:
- `horizon <= 12`, `states`: `2..16`, `roles`: `1..8`, `flags`: `0..16`, `counter max`: `1..10`.
- `user`: `0..6`, `records`: `0..4` (adds at most $(6+1)^4 = 2401$ actor-record combinations), and in user mode `transition` declarations `<= 32` and expanded actions `<= 64`.

## Guards & Transition Clauses

- A `<guard>` is a conjunction joined by `and` over atoms:
  - `<flag>` (flag is `true`) / `!<flag>` (flag is `false`)
  - `<counter> <op> <K>` where `<op>` is `==`, `!=`, `<`, `<=`, `>`, `>=` and `K` is inside `0..max`
  - **User / record guard atoms** (valid when >= 1 `user` is declared):
    - `<slot> == none | <user> | <slot2>` and `<slot> != none | <user> | <slot2>` (comparing a record slot against `none`, a user, or another record slot)
    - `<slot> has_role <role>` and `!<slot> has_role <role>` (`true` iff `<slot> != none` and the recorded user holds `<role>`, or its negation)
    - `actor != <slot>` and `actor == <slot>` (**transition `when` clauses only**: compares the user executing the current transition against the user stored in `<slot>`)
- Optional `transition` clauses (each keyword at most once per transition, in any order):
  - `when <guard>`: transition is enabled only if `<guard>` holds.
  - `set <f1>, <f2>, ...` / `clear <f1>, <f2>, ...`: sets listed flags to `true` / `false`.
  - `inc <c1>, ...` / `reset <c1>, ...`: increments each listed counter (`c' = c + 1`, enabled only while `c < max`) / resets to `0`.
  - `record <s1>, <s2>, ...`: stores the executing user into each listed record slot (requires `user`).
  - `clear_record <s1>, <s2>, ...`: resets each listed record slot back to `none` (requires `user`).
- A transition cannot both `set` and `clear` the same flag, both `inc` and `reset` the same counter, nor both `record` and `clear_record` the same slot.
- Denied transitions (`deny <role|user> <transition>`) never fire. Deadlocking states do not stutter implicitly.

## Semantics & Warnings

- **`assume` warning**: `assume <guard>` is an **unchecked global assumption** (lowered to `.xry` `rule`) enforced at every step `0..N`. Any state or transition whose target violates an `assume` is excluded from exploration — so an overly strong or incorrect `assume` can **hide real violations** (see `examples/repro_assume_hides_violation.aflow`). Only add `assume` for constraints guaranteed by the environment.
- **Bounded verification**: `approval_flow` lowers to `.xry` `mode bmc`, so `VERIFIED` guarantees safety **only within `horizon` transitions** (`0..N` steps), not for unbounded executions.

## Translation correspondence (`.xry` names)

`check --domain` validates each translation against an independently parsed symbolic semantics (per-instance 1-step translation validation, see `docs/domain-dsl.en.md` §3.1). `domain.json` declares it **required** for this domain. Both sides use these `.xry` names:

| Domain element | `.xry` |
| :--- | :--- |
| bounded verification of `horizon N` | `mode bmc`, `steps N` |
| workflow state | `enum wf_state` with members `st_<state>` (one per declared state) |
| flag `<f>` | `var flg_<f>` |
| counter `<c> <max>` | `int cnt_<c> 0..<max>` |
| record slot `<s>` (with `users`) | `enum rec_<s> = u_none \| u_<u1> \| ...` |
| transition `<t>` (no `user`) | `action act_<t>` (one per transition, also for denied ones, which never fire) |
| transition `<t>` (with `user`) | `action act_<len(t)>_<t>__<u>` (provably injective over `(t, u)`) for each eligible user `u` in declaration order (with denied `(t, u)` disabled as `false => true`), or `action act_<t>` disabled if 0 users are eligible |
| `assume` | `rule` |
| properties | `forbid` (the union of all `forbid_state`, `forbid_flag`, `require_before`, and `separate` properties) |

One step of the workflow is exactly one transition (one `.xry` action per step). What is checked: the `.xry` declares exactly these state variables with exactly these value sets (a missing or differently typed/ranged one is a `DOMAIN MISMATCH`; an additional, auxiliary state variable makes translation validation not applicable, which for this domain is also a `DOMAIN MISMATCH`), exactly one action per transition (or per eligible user in user mode, using the injective `act_<len(t)>_<t>__<u>` name) with these names, `mode bmc` and `steps` = horizon. The `init`, `rule` and `forbid` lines, the action guards and effects, and any top-level `trans` lines (conjoined with every action) may be written in any form: they are compared semantically, obligation by obligation. (The shipped translator emits a top-level `trans false` only for programs without transitions.)

## Guarantee Scope
`xiryu-forge/delegate.py check --domain approval_flow` / `domain verify` report a verdict for a `.aflow` file only if the translator's `.xry` passes the per-instance translation validation described below (required for this domain), and, whenever the independent explicit-state reference (`reference.py` `evaluate()`) answers within its budget, it gives the same verdict as the translator pipeline (`.aflow` -> `.xry` -> CaDiCaL -> `xiryu-kernel`), within `horizon` steps, and for `VIOLATION` the same shallowest violating step. When the reference answers, the printed counterexample is the reference's own path (transitions, actor users/roles, states, true flags, counters, records); the `.xry` trace is hidden by default and shown with `--verbose` (as a translator-level trace that is not independently confirmed). In addition, the translator's `.xry` is proved 1-step equivalent (SAT + DRAT, certified by `xiryu-kernel`) to the symbolic semantics `reference.py` builds from the same text with its own parser (`semantics()`). Disagreement of either kind is refused as `DOMAIN MISMATCH` (exit 2). If the reference's explicit search exceeds its budget (default 60 s / 2048 MiB, `--reference-timeout` / `--reference-memory`), the verdict is still reported when the translation validation passed and the spec is within the sizes the gate exercised (`domain.json` `coverage`: at most 16 flags, 3 counters, counter max 10, 5 enum variables — i.e., `wf_state` plus up to 4 `records` slots —, 16 enum values, 15 `.xry` actions — in user mode, `transitions` counts expanded `(transition, eligible_user)` actions —, horizon 12), but as a **weaker 2-implementation verdict**: `[xiryu] Result: VERIFIED (2-implementation agreement; explicit reference skipped)` and `[xiryu] Assurance: translator+semantics (...)` (the counterexample is then the translator's trace replayed step by step against the independent semantics). It is only as good as the agreement of `translator.py` and `semantics()`: a mistake both make the same way is not caught. A larger spec, or any over-budget spec under `--require-reference`, is `INCONCLUSIVE` (exit 3). A translation for which translation validation is not applicable is refused (`DOMAIN MISMATCH`, exit 2), and if it cannot run to completion there is no verdict (exit 2). All checks follow this document, so a misreading shared by the translator and the reference (or an error in this document) is not detected.

Passing the live acceptance gate (`xiryu-forge/delegate.py domain check approval_flow`, or the automatic live gate on `domain verify` / `check --domain`) means:
1. ZERO verdict discrepancies were found against the independent explicit-state BFS oracle (`reference.py`) across all shipped examples and the tested generated corpus (fixed + fresh seeds).
1a. On every example and generated program, `reference.py` `semantics()` read by the engine's generic explicit-state interpreter gives the same verdict and shallowest violating step as `evaluate()`, and the translator's `.xry` passes translation validation. The generator includes programs at the declaration limits (16 flags, counter max 10, 16 states, 8 roles, 6 users, 4 records i.e. 5 enum vars, 64 expanded user-mode actions, horizon 12) and at the sizes the gate chose where this document has no limit (3 counters, 15 classic transitions); `domain.json` `coverage` makes the gate require them (`bool_vars=16, int_vars=3, int_max=10, enum_vars=5, enum_values=16, horizon=12, transitions=15`), and for every bool, int, enum variable, enum/int value, action position, and horizon step up to those targets a generic position mutant of the semantics data (`init-free-*`, `havoc-*`, `drop-*`, `truncate-horizon`) must change the interpreted verdict on at least 3 programs.
2. **Corpus Sufficiency (`SEMANTIC_MUTANTS`)**: all 96 listed semantic mutants in `reference.py` (transition clauses, `inc` upper bound, `deny` roles/users & deny-overrides, `user` multi-roles & 5th/6th user indices, `record`/`clear_record` including 4th record slot, `actor ==/!=` incl. `none`, `has_role` incl. `none` & multi-match, slot comparisons incl. `none`/`user`/`slot2` & both-`none`, `separate` incl. both-`none` & non-first user, `assume`, `forbid_state`/`forbid_flag`/`require_before` + guards, all 6 comparison operators, list-position `first-only`/`drop-last`, context/depth `skip-depth0`/`skip-in-initial`/`skip-final-depth`/`disable-self-loop`/`disable-from-initial`, `horizon`, initial values, frames, and counter boundary flips at `0`/`max`) actually change verdicts on at least 3 **distinct** corpus programs (deduplicated by exact spec text). What this does **not** guarantee: bugs arising from arbitrary multi-element interactions, or semantic nuances not listed in `SEMANTIC_MUTANTS`.
3. EVERY specific fault listed in `faults.py` (`F1..F25`, covering both `translator.py` source replacements and `.xry` output-transform callables) was detected (at least one discrepancy on the generated corpus or the shipped examples; `domain check` prints `gen=` / `ex=` counts), with gate failures classified explicitly into `verdict_mismatch`, `corpus_insufficient`, `fault_missed`, `fault_maintenance`, and `structure_or_independence`. This provides empirical evidence within the generated corpus and listed faults, **not** a mathematical proof that `translator.py` is bug-free on arbitrary `.aflow` inputs. Once lowered to `.xry`, UNSAT certificates are still mechanically checked by `xiryu-kernel`.
Note that running the gate executes `translator.py`, `reference.py`, `generator.py`, and `faults.py` locally without sandboxing.
