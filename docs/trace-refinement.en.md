# Serial trace refinement with `xiryu trace refine`

```sh
python3 xiryu.py trace refine examples/trace_refine/approval.xry examples/trace_refine/obs.toml examples/trace_refine/good.json
python3 xiryu.py trace refine --jsonl --json-out report.json SPEC.xry obs.toml run1.jsonl run2.jsonl
python3 xiryu.py trace refine --require-action-coverage SPEC.xry obs.toml traces/*.json
```

`trace refine` checks that traces recorded from an implementation (raw JSON snapshots, one per step) refine an abstract `.xry` spec. It is the dynamic counterpart of [`xiryu refine`](refinement.en.md): instead of a design spec, the lower level is a finite set of observed runs, and instead of `map.txt`, a projection `obs.toml` maps each raw JSON snapshot to the abstract variables. This is Phase 1 of issue #29 (serial traces only; concurrent/linearizability checking, LCOV source attestation and the stdio driver are later phases).

**Assurance.** A pass is `CONFORMS`: every given trace is explained by the spec. It is not a proof (`refine` proves `REFINES` for all design states with DRAT certificates; `trace refine` only covers the observed runs), and it does not check the spec's properties: prove them on the spec with `check`, and use refinement transitivity (implementation trace ⊑ `.xry` ⊑ requirements) to carry them over. The checker is pure Python and runs no SAT solver or kernel.

## Trace input

JSON (default) `{"steps": [{"state": <any JSON>, "action": "<abstract action>" | null}, ...]}` or, with `--jsonl`, one `{"state": ..., "action": ...}` object per line. `state` is the raw snapshot; `action` optionally names the abstract action the implementation claims it performed (step 0 has none). JSON is parsed strictly: duplicate keys, `NaN` / `Infinity`, unknown keys and an empty trace are errors (exit 2). Numbers with a fraction or exponent are exact decimals (no binary floating point): `0.1 + 0.2 == 0.3` is true; such numbers must have a decimal exponent within ±1000, and arithmetic that would round is an error. Several TRACE files are checked independently; at most one may be `-` (stdin).

## `obs.toml`

```toml
schema = "xiryu-obs/v1"          # required
hidden = ["audited"]             # abstract variables the snapshot cannot show (belief tracking)
rank = "count($.jobs, not @.done)"   # optional ranking function over the concrete state (alias: "@rank")
ignore = ["$.id", "$.updated_at", "$.rows[*].ts"]   # JSON values deliberately not projected
unmapped_fields = "reject"       # default; "allow" disables the unmapped-field check

[map]                            # one entry per abstract variable that is not `hidden`
st = 'case { $.status == "DRAFT" -> draft; $.status == "PENDING" -> submitted; else -> approved }'
sod_ok = 'not is_null($.approved_by) and $.approved_by != $.requester_id'
ever_rejected = "ghost.was_rejected"
lines = "len($.lines)"

[ghost.was_rejected]             # history variable, updated across steps
type = "bool"                    # or "int" with range = [lo, hi], or "enum" with values = [...]
init = "false"                   # evaluated on step 0 (`$` only)
next = 'ghost.was_rejected or ($prev.status == "PENDING" and $.status == "DRAFT")'
```

Every abstract variable must be either mapped or `hidden`; unknown keys, unknown variables or ghosts, malformed expressions (including invalid string escapes and nesting deeper than 64) and malformed `#:` annotations in the spec are errors (exit 2). A non-integral or non-numeric `rank` value is an error (exit 2).

### Expressions

- Literals: integers, decimals (`12.50`), double-quoted JSON strings, `true`, `false`, `null`.
- Paths: `$` is the current snapshot, `$.a.b`, `$.items[0]`, `$["key with spaces"]`. `$prev` (previous snapshot) is allowed only in ghost `next`; `@` (current element) only inside the predicate of `count` / `any` / `all`. `ghost.NAME` reads a ghost (the previous value inside `next`, the current value elsewhere).
- Operators: `and`, `or`, `not` (boolean operands only, short-circuit left to right, so a type error in an operand that is not evaluated is not reported; `any`, `all` and `contains` also stop at the first decisive element), `==`, `!=` (scalars of the same kind, or `null`; comparing a string with a number, or arrays/objects, is an error), `<`, `<=`, `>`, `>=` (numbers), `+`, `-`, `*` (exact), unary `-`. Comparisons do not chain.
- Functions: `exists(path)`, `is_null(e)`, `coalesce(e1, e2, ...)` (first non-null argument, where only an argument that is itself a path may be undefined; an undefined path deeper inside an argument is still an error; all null/undefined gives `null`), `len(e)` (array, object or string), `count(arr, pred)`, `any(arr, pred)`, `all(arr, pred)`, `contains(arr, e)`, `clamp(e, lo, hi)`.
- `case { cond -> value; ...; else -> value }`: all conditions are evaluated; exactly one must hold (or none, with `else`). For an enum target a result may be a bare value name (`draft`); a string expression is also accepted if it names a declared value.

### Fail-closed projection

| Situation | Result |
| :--- | :--- |
| A path does not resolve (missing key, index out of range, field of a non-object) outside `exists` / `coalesce` | `ERROR`, exit 2 (names trace, step, item and path) |
| Type error (e.g. `len` of a number, string compared with number, non-boolean `and` operand, string for a `bool` variable) | `ERROR`, exit 2 |
| `case` with two true branches, or none and no `else`; int outside the declared range (no implicit saturation, use `clamp` explicitly); non-integral number for an int; string outside an enum; int ghost outside its `range` or enum ghost outside its `values` | `INVALID_TRACE` `MAP_NOT_TOTAL`, exit 5 |
| A JSON value that no mapping, ghost or `rank` expression references through a `$` path (a referenced path covers its whole subtree; `$prev` paths do not cover the current snapshot; a JSON key named `*` is an ordinary key) and that is not under an `ignore` pattern; empty arrays/objects count as values | `INVALID_TRACE` `UNMAPPED_FIELD`, exit 5 |

Totality and exclusivity are checked on every observed snapshot, not statically for all possible JSON.

## Step semantics

For each trace the checker keeps a belief set: all abstract states (values of the `hidden` variables enumerated, at most 4096 combinations) consistent with the projected observation, the spec's `assume` / `rule` constraints, and, at step 0, `init` (skipped with `--no-check-init`). A step `s -> s'` between belief states is admissible when

- the action is labelled: its guard holds in `s`, its effect (with the automatic frame) and every `trans` line hold on `(s, s')`;
- the action is not labelled: `s' == s` (abstract stutter), or some action matches as above (inferred), or, for a spec without actions, `s' != s` and `trans` holds;
- with `rank`: a step with `s' == s` additionally needs `rank` to decrease strictly (like `StutterDecreases` in `refine`, this also applies to a labelled abstract self-loop). `rank` must be `>= 0` in every state (`RankNonNeg`).

As in `refine`'s `Step` obligation, an abstract stutter need not satisfy `trans`. The next belief set is every `s'` reachable by an admissible step. When it becomes empty, the trace fails at that step: the reported prefix (`failing_prefix_length`) is the shortest prefix that cannot be explained. With no `hidden` variables the belief set has at most one state.

Reason codes: `INIT_VIOLATED`, `ASSUME_VIOLATED`, `GUARD_FALSE` (labelled action's guard is false in every belief state), `EFFECT_MISMATCH`, `NO_MATCHING_TRANSITION`, `STUTTER_NOT_DECREASING`, `RANK_NEGATIVE` (exit 1); `MAP_NOT_TOTAL`, `UNMAPPED_FIELD` (exit 5). A labelled action not declared in the spec is an error (exit 2). Belief tracking stops with exit 2 after 500000 state-pair checks per trace.

After a trace conforms, belief states and steps that lie on no complete explanation are pruned backwards; each step then reports its possible explanations (`<stutter>`, `<trans>` or action names), the unique abstract state if there is one, ghost values and `rank`.

## Coverage

Over the traces that conform, an action counts as covered when it is the unique explanation of some step (`actions_covered`); actions that only appear in ambiguous steps are `actions_possibly_covered`. With `--require-action-coverage`, an otherwise conforming run exits 3 (`COVERAGE_INSUFFICIENT`) unless every action is covered. The report also counts certain stutter steps and distinct abstract states / transitions.

## Exit codes and report

`0` `CONFORMS`, `1` `REFINEMENT_VIOLATED`, `2` error (no report), `3` `COVERAGE_INSUFFICIENT`, `5` `INVALID_TRACE`. Across several traces `INVALID_TRACE` takes precedence over `REFINEMENT_VIOLATED`, which takes precedence over coverage. `--json-out PATH` writes the `xiryu-trace-refine/v1` report (`--json-out -` prints only the JSON).

## Not in Phase 1

`.dsl` specs (`--domain`), DRAT certificates for non-conformance, liveness/fairness on lassos, concurrent (interval) traces and the stdio driver are not implemented. LCOV source attestation (Phase 2) is a separate command, [`trace attest`](source-attestation.en.md); `trace refine` itself does not read LCOV.
