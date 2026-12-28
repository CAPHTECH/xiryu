# Trace refinement (`xiryu trace refine`) and whole-map projection

## When to use

Use `xiryu trace refine` (native Rust for serial runs since Issue #457 Step 1; `--concurrent` remains delegated to Python) to check whether recorded raw JSON / JSONL implementation snapshots refine an abstract `.xry` spec (or declarative `--domain` `.dsl` spec) through a fail-closed `obs.toml` observation projection. For a log that already has every variable in the names of the spec, use [`trace check`](trace-check.md).

When a spec declares 1-arg finite `map` / `set` state (`.xry` `map`/`set` or declarative `--domain` Phase 2 `map`/`set` and per-field record-valued maps / pools), use whole-map JSON object projection `m = 'object($.path, value_expr[, default = expr])'` in `obs.toml` `[map]` instead of hand-writing one `[map]` entry per cell. The same `obs.toml` works across `xiryu trace refine`, `xiryu trace attest` (native Rust since Issue #457 Step 2; `source_attest.py` retained as parity reference), `xiryu conformance`, and `xiryu distinguish`.

## Syntax (`obs.toml` `[map]`)

```toml
schema = "xiryu-obs/v1"

[map]
locked = 'object($.locks, @)'                              # bool/enum/int directly under $.locks[k]
status = 'object($.users, @.status)'                       # nested field per key
counts = 'object($.users, @.n, default = 0)'               # explicit default for missing keys
"u.status" = 'object($.users, @.status, default = active)' # DSFL 1-arg record-map field (bare enum ok)
```

- First argument: a `$...` JSON path (`$` or `$.a.b` or `$["key"]`).
- Second argument (`value_expr`): evaluated for each key `k` present in the JSON object with `@` bound to `json_obj[k]`. Supports `@`, `@.field`, comparisons (`@ == "held"`), `case { ... }`, `coalesce`, `exists`, `is_null`, `count`/`any`/`all`/`contains`, `$` paths, and `ghost.NAME`.
- Optional third argument (`default = default_expr`): supplies the cell value when a declared key `k ∈ dom(m)` is absent from the JSON object. `@` is forbidden inside `default`; literal/constant defaults are statically type- and range-checked at `obs.toml` load time (exit 2 on mismatch).

### Static rejections (exit 2)

- Using `object(...)` on a scalar variable, undeclared name, multi-argument `map`/`rel`, or bare record-valued DSFL `map` (project each field as `"u.<field>" = 'object(...)'` instead).
- Mixing whole-map `m = 'object(...)'` with per-cell `[map]` (`"m[alice]"`) or `hidden` (`"m[alice]"`) entries for the same map, or listing a whole map in `hidden`.
- First argument not a `$...` path, `@` outside `count`/`any`/`all`/`object(...)` value expression, nested `object(...)`, or invalid `default` syntax / type / enum / int range.

## Runtime contract and exit codes

| Exit | Status | Meaning |
| :--- | :--- | :--- |
| `0` | `CONFORMS` | Every trace is explained by the spec through `obs.toml` (dynamic conformance of the observed traces only; not a proof). |
| `1` | `REFINEMENT_VIOLATED` / `PROPERTY_VIOLATED` | A trace step violates `init`, `assume`/`rule`, action guard/effect/frame, `trans`, `rank`, `outcome`, or (`--check-properties`) reaches a `forbid`. |
| `2` | `ERROR` | Static `obs.toml` / spec / CLI error, undefined `$` path outside `exists`/`coalesce`, or `--strict-obs` audit failure. |
| `3` | `COVERAGE_INSUFFICIENT` | `--require-action-coverage` failed because at least one declared action was never uniquely explained. |
| `4` | `REJECTED` | `xiryu-kernel` rejected a DRAT proof for a failing-prefix UNSAT obligation (`--emit-certificate`; all certificate writes are deferred, so zero certificate files are written across the run, including if another trace fails with `INVALID_TRACE` `5`). |
| `5` | `INVALID_TRACE` | Projection failed on a snapshot: `MAP_NOT_TOTAL` or `UNMAPPED_FIELD`. |

### `MAP_NOT_TOTAL` (exit 5) for `object(...)`

- **Missing or non-object base path:** `$path` missing or not a JSON object (`null`, number, array, string) → `INVALID_TRACE` (`MAP_NOT_TOTAL`, exit 5).
- **Extra/unknown keys:** any key in the JSON object not in `dom(m)` ALWAYS fails with `MAP_NOT_TOTAL` (exit 5), **even when `default` is specified**.
- **Missing keys:** any key `k ∈ dom(m)` absent from the JSON object fails with `MAP_NOT_TOTAL` (exit 5) unless `default = ...` is explicitly given.
- **Canonical integer keys:** for integer key domains (e.g. `-1..2`), JSON object keys must match exact canonical decimal strings (`"-1"`, `"0"`, `"1"`, `"2"`). Non-canonical spellings such as `"007"`, `"01"`, `"+1"`, or `"-0"` are rejected as unknown keys (`MAP_NOT_TOTAL`, exit 5). Label domains match literally (`"007"` and `"7"` remain distinct).
- **Cell target mismatch:** if `value_expr` (or `default_expr`) evaluates to a value outside the cell's `bool` / `enum` / `int` domain, the snapshot fails with `MAP_NOT_TOTAL` (exit 5).

### Read-path-only unprojected-field coverage (`UNMAPPED_FIELD`, exit 5)

Unlike ordinary `$` paths (which cover their entire JSON subtree), `object($path, value_expr)` covers **only the exact leaf paths read through `@`** (and empty containers traversed along those paths):

- `locked = 'object($.locks, @)'` covers only scalar leaves at `$.locks[*]`, NOT nested fields if `$.locks.alice` is an object.
- `status = 'object($.users, @.status)'` covers only `$.users[*].status`; an unprojected sibling field like `$.users.alice.secret` still fails with `UNMAPPED_FIELD` (exit 5) under `unmapped_fields = "reject"` unless mapped or explicitly listed in `ignore = ["$.users[*].secret"]`.

## Verified runnable example

```bash
XIRYU="./xiryu-forge-rs/target/release/xiryu"
tmp="$(mktemp -d)"

cat > "$tmp/locks.xry" <<'EOF'
mode bmc
steps 4
map locked : alice | bob -> bool = false
var busy
init not busy
action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy
action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy
forbid locked[alice] and locked[bob]
EOF

cat > "$tmp/obs.toml" <<'EOF'
schema = "xiryu-obs/v1"

[map]
locked = 'object($.locks, @.held, default = false)'
busy = '$.busy'
EOF

# 1. Conforming trace (missing key bob filled by default = false) -> exit 0 (CONFORMS)
cat > "$tmp/good.json" <<'EOF'
{"steps": [
  {"state": {"locks": {}, "busy": false}},
  {"action": "lock(alice)", "state": {"locks": {"alice": {"held": true}}, "busy": true}},
  {"action": "unlock(alice)", "state": {"locks": {"alice": {"held": false}}, "busy": false}}
]}
EOF
"$XIRYU" trace refine --strict-obs "$tmp/locks.xry" "$tmp/obs.toml" "$tmp/good.json"
# expect exit 0, [trace] Result: CONFORMS

# 2. Extra key outside dom(locked) even with default -> exit 5 (INVALID_TRACE / MAP_NOT_TOTAL)
cat > "$tmp/extra_key.json" <<'EOF'
{"steps": [{"state": {"locks": {"alice": {"held": false}, "carol": {"held": false}}, "busy": false}}]}
EOF
"$XIRYU" trace refine "$tmp/locks.xry" "$tmp/obs.toml" "$tmp/extra_key.json" || test "$?" = 5
# expect exit 5, INVALID_TRACE (MAP_NOT_TOTAL)

# 3. Unprojected sibling field under $.locks.alice -> exit 5 (INVALID_TRACE / UNMAPPED_FIELD)
cat > "$tmp/unmapped.json" <<'EOF'
{"steps": [{"state": {"locks": {"alice": {"held": false, "secret": 1}}, "busy": false}}]}
EOF
"$XIRYU" trace refine "$tmp/locks.xry" "$tmp/obs.toml" "$tmp/unmapped.json" || test "$?" = 5
# expect exit 5, INVALID_TRACE (UNMAPPED_FIELD)
```

## What this establishes and what remains unchecked

- **Establishes:** every observed snapshot projects totally onto the finite abstract map domain with no silent dropping of extra keys, no silent default without `default = ...`, no silent key normalization on integer keys, and no silent swallowing of unprojected sibling/nested JSON fields; every observed step is explained by the spec's transitions.
- **Unchecked:** runs not in the observed traces, implementation state covered by `ignore` or `unmapped_fields = "allow"`, the spec's own `forbid`/`invariant` unless proven with `xiryu check` (or checked on the trace with `--check-properties`), dynamic/unbounded keys outside the declared finite domain (use `partition_by` for independent entities or a fixed finite domain for cross-entity checks), and `trace refine --concurrent` on `.xry` map specs (rejected with exit 2).
