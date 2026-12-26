# `sql_migration` DSFL Specification (`.sqlm`)

A domain-specific formal language for bounded concurrent verification of database schema migrations, rolling application deployments, online DDL lock safety (`postgres` and `mysql`), backfill/NOT NULL invariants, foreign-key referential integrity, soft-delete hazards, and application release rollback safety.

Users declare initial tables, application releases, and sequential DDL / rolling-deployment steps directly — without low-level `.xry` state variables or `next(...)` transition formulas. Each `.sqlm` file is lowered by `translator.py` into `.xry` (`mode bmc`) and verified via CaDiCaL + `xiryu-kernel` (DRAT), cross-checked against an independent explicit-state BFS oracle (`reference.py:evaluate`) and kernel-certified 1-step DRAT translation validation (`reference.py:semantics`).

## Lexical Rules
- UTF-8 text; `# ...` and `-- ...` start line comments running to the end of the line.
- Statements are delimited by newlines or optional `;`. Newlines are ignored inside `[ ... ]` lists and `( ... )` parameter lists.
- Identifiers match `[A-Za-z_][A-Za-z0-9_]*`.
- Integer literals are non-negative decimal integers without leading zeros (`0` or `[1-9][0-9]*`). In the native Rust engine (`xiryu-forge-rs/src/sql_migration/`), integer literals must fit in `usize` (huge integers exceeding `usize::MAX` are rejected fail-closed as an error).

## Top-Level Directives

| Directive | Required | Meaning |
| :--- | :---: | :--- |
| `dialect postgres \| mysql` | No (default `postgres`) | Target SQL engine lock and DDL validation semantics |
| `horizon <N>` | No (default `M + 4`) | Bounded verification step horizon `N` in `0..32` (`M` = expanded migration steps); explicit `N` must meet the minimum execution lower bound `M + (2 if releases and (allow_rollback or soft_deletes) else (1 if releases else 0))` (deeper interleavings may require a larger horizon, or omit `horizon` for default `M + 4`) |
| `table <t> { ... }` | Yes (`1..4` tables) | Baseline table declaration (`1..6` initial columns per table; `<= 12` total columns across `table`, `release`, and `migration`) |
| `release <r> { ... }` | No (`0..4` releases) | Application release I/O profile (`reads`, `writes`, `soft_deletes`, `hard_deletes`) |
| `initial_release <r>` | No (defaults to 1st `release`) | Initially deployed release at step 0 (forbidden when 0 releases are declared) |
| `migration [allow_rollback] { ... }` | No (`0..12` raw statements) | Ordered DDL and deployment sequence; `allow_rollback` enables concurrent `rollback_release` |
| `assume <atom> [and <atom> ...]` | No | Global state assumption enforced at every step `0..N` (lowered to `.xry` `rule`) |
| `check <policy>[, ...]` | No (default: all 5 policies) | Subset of safety policies to verify (`read_write_safety`, `backfill_safety`, `zero_downtime_lock`, `fk_integrity`, `soft_delete_integrity`) |

## Schema Block (`table <t> { ... }`)
- `col <c> [pk] [not_null | nullable] [default] [unique] [soft_delete]`
  - Default nullability is `nullable` unless `pk` or `not_null` is present (`pk` cannot combine with `nullable`).
  - `pk` implies `not_null` and `unique`.
  - Initial `has_null` is `true` iff initially `nullable` and `default` is absent, else `false`.
- `fk <c> -> <parent_t>.<parent_c> [on_delete cascade | restrict | set_null]`
  - `<c>` must be declared in `<t>`; `<parent_t>.<parent_c>` must be declared in `<parent_t>` and marked `pk` or `unique`; `(t, c) != (parent_t, parent_c)`. Default `on_delete` is `restrict`. At most one initial `fk` per child column `<t>.<c>`; total declared FK definitions across `table` and `migration` must be `<= 6` (derived renamed FK edges in `fk_universe` may expand up to `12`).
- `soft_delete <c>`
  - Marks declared column `<c>` in `<t>` as `<t>`'s soft-delete flag/timestamp column (equivalent to the `soft_delete` modifier on `col <c>`; at most one soft-delete column per table).

## Application Releases (`release <r> { ... }`)
Inside `release <r>`:
- `reads: [t.c, ...]` (optional, default `[]`)
- `writes: [t.c, ...]` (optional, default `[]`)
- `soft_deletes: [t, ...]` (optional, default `[]`)
- `hard_deletes: [t, ...]` (optional, default `[]`)

List items may be separated by commas and/or whitespace. Every referenced table `t` must be declared via `table <t>`. Any column `t.c` not in initial `table <t>` is added to the column universe with initial `exists = false` and `has_null = false`.

## Migration Block (`migration [allow_rollback] { ... }`)
Up to `12` raw statements (expanding to at most `M <= 24` steps). `rolling_deploy <r1> -> <r2> [(pods: <N>[, min_ready: <M>])]` validates `pods >= 1` and `min_ready <= pods` (informational deployment metadata) and deterministically expands into two sequential migration steps: `start_deploy <r1> -> <r2>` (mixed-pod window where both `<r1>` and `<r2>` are active) followed by `complete_deploy <r1> -> <r2>` (`<r1>` stops, `<r2>` remains active).

Supported statements (each `<t>` must be a declared table; total columns across the spec `<= 12`):
- `add_column <t>.<c> [nullable | not_null] [default] [unique]`: if already exists -> `err_rw`; else sets `exists = true`, `col_nn`, `col_def`, `col_uq`, resets `chk_nn = false, chk_valid = false`, sets `has_null = !default`, if `not_null` without `default` -> `err_null_constraint`, and if `unique` -> `err_blocking_lock` (inline `UNIQUE` creates a blocking index under table lock).
- `drop_column <t>.<c>`: if missing -> `err_rw`; if referenced as parent of any active FK -> `err_fk_integrity`; clears all column flags and any child FK on `<t>.<c>`.
- `rename_column <t>.<old_c> -> <new_c>` (or `-> <t>.<new_c>`): requires `<old_c> != <new_c>`; if `<old_c>` missing or `<new_c>` already exists -> `err_rw`; if `<old_c>` is referenced as parent of any active FK -> `err_fk_integrity`; atomically moves `<old_c>` to `<new_c>`, copying `<old_c>`'s `not_null`, `default`, `unique`, `has_null`, `chk_nn`, and `chk_valid` flags and preserving/transferring any active/valid child FKs from `<t>.<old_c>` to `<t>.<new_c>`.
- `backfill <t>.<c>`: if missing -> `err_rw`; else sets `has_null = false`.
- `set_default <t>.<c>` / `drop_default <t>.<c>`: if missing -> `err_rw`; else sets `col_def = true` / `false`.
- `add_check_not_null <t>.<c> [not_valid]`: if missing -> `err_rw`; else sets `chk_nn = true`; if `not_valid` sets `chk_valid = false`, else sets `chk_valid = !has_null`, sets `err_null_constraint` if `has_null`, and on `postgres` sets `err_blocking_lock`.
- `validate_check <t>.<c>`: if missing -> `err_rw`; else if `!chk_nn` or `has_null` -> `err_null_constraint`; else sets `chk_valid = true`.
- `set_not_null <t>.<c> [lock_none]`: (`lock_none` is MySQL-only; rejected as `SPEC ERROR` on `postgres`). If missing -> `err_rw`; else if `has_null` -> `err_null_constraint`, else sets `col_nn = true`. Lock rule when column exists: on `postgres`, sets `err_blocking_lock` unless `chk_nn and chk_valid`; on `mysql`, sets `err_blocking_lock` unless `lock_none`.
- `drop_not_null <t>.<c>`: if missing -> `err_rw`; else clears `col_nn = false`, `chk_nn = false`, `chk_valid = false`.
- `create_index <t>.<c> [unique] [concurrently] [lock_none]`: (`concurrently` is PostgreSQL-only and `lock_none` is MySQL-only; cross-dialect use is rejected as `SPEC ERROR`). If missing -> `err_rw`; else sets `col_uq = true` if `unique`, and sets `err_blocking_lock` on `postgres` without `concurrently` or on `mysql` without `lock_none`.
- `add_fk <t>.<c> -> <pt>.<pc> [on_delete cascade | restrict | set_null] [not_valid]`: (`not_valid` is PostgreSQL-only; `lock_none` is rejected as `SPEC ERROR` on both dialects — MySQL `ADD FOREIGN KEY` requires `LOCK=SHARED` with `foreign_key_checks=1`, incompatible with `LOCK=NONE`). Activates FK `(t, c, pt, pc, on_delete)` (replacing any prior FK on `t.c`) with `fk_valid = !not_valid`; if `t.c` or `pt.pc` does not exist or `pt.pc` is not `unique`/`pk` -> `err_fk_integrity`; on `postgres` without `not_valid` -> `err_blocking_lock`; on `mysql` -> always `err_blocking_lock`.
- `validate_fk <t>.<c>`: if an FK on `t.c` is active, sets `fk_valid = true`; else sets `err_fk_integrity`.
- `drop_fk <t>.<c>`: clears `fk_active` and `fk_valid` on `t.c`.
- `rolling_deploy <r1> -> <r2> [(pods: <N>[, min_ready: <M>])]`: expands to `start_deploy <r1> -> <r2>` + `complete_deploy <r1> -> <r2>`.
- `start_deploy <r1> -> <r2>`: guarded by `mig_pc == i` and `active(<r1>)`; activates `<r2>` alongside `<r1>` and records `prev_rel = <r1>` (when `allow_rollback` is active).
- `complete_deploy <r1> -> <r2>`: guarded by `mig_pc == i` and `active(<r1>) and active(<r2>)`; deactivates `<r1>` while keeping `<r2>` active.

## Concurrent Interleaved Operational Semantics
At every `mig_pc` in `0..M`, enabled application traffic and rollback actions interleave nondeterministically with `act_mig_<i>`:
- `act_read_<r>` (guarded by `active(<r>)`): if any `(t, c)` in `<r>.reads` does not exist -> `err_rw`; if `<r>` reads child table `<t>` with an active FK to `<pt>` while `soft_deleted(<pt>)` holds and `<r>.reads` does not include `<pt>`'s `soft_delete` column -> `err_soft_delete`.
- `act_write_<r>` (guarded by `active(<r>)`): if any `(t, c)` in `<r>.writes` does not exist -> `err_rw`; for every table `t` written by `<r>` and every column `(t, c_other)` not in `<r>.writes`, if `exists` and `(col_nn or chk_nn)` and `!col_def` -> `err_rw`, and if `exists` and `!col_def` and `!col_nn` and `!chk_nn` -> sets `has_null = true` (re-introducing NULLs while an old writer is active).
- `act_sdel_<len(r)>_<r>__<t>` (for `t` in `<r>.soft_deletes`, guarded by `active(<r>)`): if `t` lacks an existing `soft_delete` column -> `err_rw`; else sets `soft_deleted(t) = true`, and if any active child FK to `t` uses `on_delete cascade` -> `err_soft_delete`.
- `act_hdel_<len(r)>_<r>__<t>` (for `t` in `<r>.hard_deletes`, guarded by `active(<r>)`): if any active child FK to `t` uses `on_delete restrict`, or uses `on_delete set_null` while the child column has `col_nn` or `chk_nn` -> `err_fk_integrity` (nullable `set_null` child columns become `has_null = true`).
- `act_rollback` (when `migration allow_rollback` and `>= 1` release exist; guarded by `mig_pc > 0` and `prev_rel != none`): switches active release exclusively back to `prev_rel` and resets `prev_rel = none`.

## Assumptions (`assume`) & Policy Selection (`check`)
- `assume` atoms (optional `!` negation, joined by `and`): `col_exists(t.c)`, `has_null(t.c)`, `not_null(t.c)`, `has_default(t.c)`, `is_unique(t.c)`, `check_nn(t.c)`, `check_valid(t.c)`, `fk_active(t.c)`, `fk_valid(t.c)`, `active(r)`, `soft_deleted(t)`. **`assume` trust boundary**: lowered to `.xry` `rule` as a **trusted, unchecked** environment assumption across steps `0..N`; contradicting step 0 yields `VACUOUS`, and overly strong assumptions can silently prune reachable violations.
- `check` policies map 1-to-1 to `.xry` `forbid` error latches:
  - `read_write_safety` -> `err_rw`
  - `backfill_safety` -> `err_null_constraint`
  - `zero_downtime_lock` -> `err_blocking_lock`
  - `fk_integrity` -> `err_fk_integrity`
  - `soft_delete_integrity` -> `err_soft_delete`

## Translation Correspondence (`.xry` Names)
`domain.json` sets `"translation_validation": "required"` (`coverage`: `bool_vars=31, int_vars=1, int_max=10, enum_vars=1, enum_values=5, horizon=10, transitions=12`). Both `translator.py` and `reference.py:semantics()` use this exact correspondence (`S(t, c) = "<len(t)>_<t>__<c>"`):
- `mode bmc`, `steps <horizon>`
- `int mig_pc 0..<M>`
- `enum prev_rel = rel_none | rel_<r0> | ...` (present iff `allow_rollback` and `>= 1` release)
- `var err_rw`, `var err_null_constraint`, `var err_blocking_lock`, `var err_fk_integrity`, `var err_soft_delete`
- `var rel_active_<r>` (per release in declaration order)
- `var tbl_sd_<t>` (per table in declaration order participating in `soft_delete` / `soft_deletes` / `assume soft_deleted`)
- `var col_ex_<S>`, `col_nn_<S>`, `col_def_<S>`, `col_uq_<S>`, `col_null_<S>`, `col_chknn_<S>`, `col_chkval_<S>` (per column `(t, c)` in first-seen order across `table`, `release`, `migration`)
- `var fk_act_<k>`, `var fk_val_<k>` (per distinct `(ct, fkc, pt, pc, on_delete)` FK in first-seen order across `table`, `migration`)
- Actions: `act_mig_<i>`, `act_read_<r>`, `act_write_<r>`, `act_sdel_<len(r)>_<r>__<t>`, `act_hdel_<len(r)>_<r>__<t>`, and `act_rollback` (or `trans false` when 0 actions exist).

## Bounded Verification & Guarantee Scope
`VERIFIED` guarantees safety within `0..horizon` steps (`mode bmc`), cross-checked by 1-step DRAT translation validation (`xiryu-kernel`) and explicit-state BFS (`reference.py:evaluate`), calibrated across 34 semantic mutants (`SEMANTIC_MUTANTS`) and 19 injected translator faults (`FAULTS`). Note that native `xiryu guard postgres|mysql` runs DRAT-certified BMC + 1-step DRAT TV (Path A `.xry` ≡ Path B `BSemantics`) without invoking Python; explicit-state BFS cross-checking (`reference.py:evaluate()`) and the acceptance gate run via `xiryu domain check sql_migration` / `xiryu check --domain sql_migration`. Note that `min_horizon = M + (2 if releases and (allow_rollback or soft_deletes) else (1 if releases else 0))` is only a minimum execution lower bound; deeper concurrent interleavings may require a larger explicit `horizon` (or omitting `horizon` to use the default `M + 4`).
