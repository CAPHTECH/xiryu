# Source-execution attestation with `xiryu trace attest`

Phase 2 of issue #29. [`trace refine`](trace-refinement.en.md) shows that implementation traces are
explained by the actions of a `.xry` spec. It cannot tell whether the trace came from the production
code: a test harness that builds the same JSON snapshots from an in-memory fake passes just as well
(the "mock trap"). `trace attest` closes that gap without parsing any programming language: it links
spec actions to production source with `#: src:` annotations and checks those locations against the
LCOV coverage of the run that produced the trace.

```console
$ python3 xiryu.py trace attest order.xry obs.toml trace.json --lcov real.lcov --src-root .
[trace] Result: ATTESTED
...
$ python3 xiryu.py trace attest order.xry obs.toml trace.json --lcov mock.lcov --src-root .
[trace] Result: UNATTESTED_SOURCE_EXECUTION (UNATTESTED_ACTION)
...
[trace]   submit: UNATTESTED (certain, 1 step; SRC_NOT_EXECUTED)
[trace]     app/orders.py#@submit -> app/orders.py:22 hits=0 NOT_EXECUTED
...
```

`examples/source_attest/` is the complete example: `harness_real.py` drives `app/orders.py`,
`harness_mock.py` prints the identical `trace.json` without calling it, and `real.lcov` / `mock.lcov`
are the coverage of the two runs (produced by the stdlib tracer `tests/lcov_tracer.py`; a project uses
its own coverage tool).

## Command

```text
xiryu trace attest SPEC OBS TRACE... --lcov PATH [--lcov PATH ...]
                   [--src-root DIR] [--path-map FROM=TO ...]
                   [--jsonl] [--no-check-init] [--json] [--json-out PATH]
```

`SPEC`, `OBS`, `TRACE...`, `--jsonl` and `--no-check-init` mean exactly what they mean for
`trace refine`. All `--lcov` inputs are read and parsed first, so a malformed LCOV is exit 2 whatever
the traces say; then the refinement runs unchanged, and only then are `#: src:` locations resolved.

1. If some trace is `INVALID_TRACE` (exit 5) or `REFINEMENT_VIOLATED` (exit 1), that is the result and
   source execution is not judged (`actions` is `null`).
2. Otherwise every spec action that appears in the explanation of some step is **fired**. A step
   labelled with `action` is explained by that action only. An unlabelled step may have several
   explanations (`fired: "possible"`); all of them must be attested, so label steps in the trace
   when the spec allows several actions to produce the same abstract step. A rejected step
   (`outcome: "rejected"`), a stutter and a `trans` step fire nothing. Fired actions are read from the
   internal-name field of the refinement (`steps[].internal`). Before any of it is used, the refinement
   report is checked against attest's own copy of the inputs (exit 2, no verdict, on any mismatch):
   - the shape and types of every field the attest summary reads;
   - for a conforming run, each step's position, `outcome` and action (converted from its public name by
     attest itself) against the input trace, without `trace refine`'s belief tracking;
   - the whole report, every top-level field (`check_init`, `exit_code`, `coverage`, `hidden`,
     `premises`, ...) and every trace and step, against a second `trace refine` run on the same inputs
     with attest's own `--no-check-init` setting, key for key with equal types;
   - the explanation rule: a step labelled `a` is explained by `a` only, a rejected step by
     `<rejected>` only, an unlabelled step by a non-empty set of spec actions / `<stutter>` (`<stutter>`
     only when the observation is unchanged).

   A missing, mistyped, empty or contradicting field, or a label that is not an action of the spec, is
   therefore never read as "not fired". The second run uses the same `trace refine` code as the first,
   so a fault inside `trace refine` that repeats on both runs is caught only where the checks above do
   not depend on it: labelled and rejected steps are tied to the input, but the explanations of an
   unlabelled step are trusted to `trace refine` (label the steps to avoid relying on it).
3. A fired action is attested when it has at least one *checked* `#: src:` location and every checked
   location was executed. Otherwise the result is `UNATTESTED_SOURCE_EXECUTION` (exit 4) with a reason
   per action: `SRC_MISSING` (no `src:`), `SRC_NOT_CHECKABLE` (only URLs / bare paths),
   `SRC_NOT_EXECUTED` (a checked location is `NOT_EXECUTED`, `NOT_INSTRUMENTED` or
   `FILE_NOT_IN_LCOV`). If no step is explained by any action (only stutters), the result is also
   `UNATTESTED_SOURCE_EXECUTION` (`NO_FIRED_ACTION`): nothing can be attested.

Actions that never fire are listed (`unfired_actions`) but not checked.

## `#: src:` locations

The `src:` value is parsed by the existing annotation reader (relative paths are resolved from the
declaring file into paths relative to the spec's directory). `trace attest` interprets the entries of
fired actions:

| Form | Checked against | Drift |
| :--- | :--- | :--- |
| `path:LINE` (`:COL` ignored) | `DA` hits of `LINE` | moves when lines are inserted above; a line past the end of the file is an error |
| `path#@NAME` | `DA` hits of the single line containing the marker `xiryu-anchor: NAME` (`NAME` a dotted identifier, matched as a whole word: `xiryu-anchor: NAME-old`, `xiryu-anchor: NAME.x` or `notxiryu-anchor: NAME` are not this anchor) | follows edits; the marker is plain text, so any comment syntax works |
| `path#fn:NAME` | `FNDA` (or `FNA`) hits of the LCOV function `NAME` | follows edits; uses the coverage tool's own symbol names (e.g. `OrderService.pay` from Python, mangled names from some compilers) |
| URL (`://`), bare `path` | not checked (listed as `UNCHECKED`) | |

A bare `path` is an entry without `#` and without any `:` (apart from a leading Windows drive such
as `C:/`). Everything else must be one of the checked forms: a `:` that is not exactly `:LINE` or
`:LINE:COL` at the end (`a.py:21:`, `a.py:`, `a.py:x`, `a.py:1:2:3`, `a:b.py`), any other `#anchor`
(for example `#L42`), `path:LINE#anchor` and a line number that is not ASCII digits (at most 9) are
errors for a fired action, so a malformed location is never silently treated as an unchecked bare
path.

Source files are read as UTF-8 and split at LF (CRLF is fine). A file that contains another line
break (a lone CR, U+2028, U+2029, U+0085) is an error: some coverage tools count those as line breaks,
so their line numbers would not match.

Put an anchor as a trailing comment on a statement that runs **only when the action runs** (the
assignment that performs the state change, a repository call, ...). The anchored line must be
instrumented: a marker on a comment-only line is `NOT_INSTRUMENTED`. Do not anchor `def` / `class` /
`function` header lines: many languages execute them at import time, so they are hit even when the
action never ran (in `examples/source_attest/mock.lcov` the `def approve` line has a hit while the
method body has none). `#fn:` uses the function hit count exactly as the coverage tool reports it;
with `tests/lcov_tracer.py` it is the number of times that function's own body was entered (calls,
plus resumes for generators; a lambda in a default argument on the `def` line counts for the lambda,
not for the function), but check what your tool counts (a tool that
marks a function hit when its definition runs would make `#fn:` as weak as a `def`-line anchor) and
prefer `#@NAME` when in doubt. A function hit is in any case coarser than a line inside it.

## LCOV input

`--lcov PATH` may be repeated (e.g. the test-runner process and an API server in a container); the
hits of all inputs are summed per file and line. Records: `TN`, `VER`, `SF`, `DA`, `FN`, `FNDA`,
`FNF`, `FNH`, `FNL`, `FNA` (lcov 2.x), `BRDA`, `BRF`, `BRH`, `MCDC`, `LF`, `LH`, `end_of_record`, plus
blank lines and `#comment` lines anywhere. `VER:` (a per-file version ID, inside a section in lcov
2.x; also tolerated before one) is accepted and ignored. `TN:` must come before its `SF:`.

Parsing is fail-closed (exit 2, no report, no `--json-out`): unknown records, records outside
`SF:` ... `end_of_record`, a missing `end_of_record` (truncated file), a file without any record,
non-integer or negative counts and numbers longer than 19 digits, an `FN`/`FNL` end line before its
start line, `FNDA`/`FNA` for an undeclared
function, `LF` / `LH` that disagree with the `DA` records, and `FNF` that disagrees with the `FN`
records (`FNH` is compared with the `FNDA` hits when every function name is unique; with lcov 2.x
`FNL`/`FNA` records only `FNH <= FNF` is checked). `BRDA` is validated but not used:
a line hit says nothing about which branch of that line was taken.

`SF:` paths are matched to the `src:` files by their canonical absolute path (no basename guessing):

- an absolute `SF:` path is used as is;
- a relative `SF:` path needs `--src-root DIR` (the directory the coverage tool ran in), otherwise
  exit 2;
- `--path-map FROM=TO` rewrites an `SF:` prefix first (component-wise, first match wins; `FROM` `/`
  maps every absolute path), e.g.
  `--path-map /app=.` with `--src-root .` for a server whose checkout is mounted at `/app` in a
  container.

A `src:` file that is not in the LCOV at all is `FILE_NOT_IN_LCOV` (the run never loaded it), which
is unattested, not an error. A missing file behind a checked entry (`:LINE`, `#@`, `#fn:`) is an
error; bare paths and URLs are not opened.

### Stale coverage

The LCOV must be produced from the same source revision as the annotations. `trace attest` rejects
(exit 2) an LCOV that refers past the end of the current file (a `DA`, `BRDA` or `MCDC` line, or a
function start or end line) and a
`src:` line past the end of the file, but it cannot detect every edit (an insertion that keeps the
file long enough is invisible). Generate the coverage and run `trace attest` in the same CI job.

## Recommended operation

- **Per-case coverage (against cumulative hits).** Hits are cumulative over the LCOV inputs, so a
  line hit by another test case also counts. For the strongest evidence run one `trace attest` per
  test case with the coverage of that case only (reset the counters before the case, e.g.
  `coverage erase` or a fresh `c8` / `llvm-cov` profile per case).
- **Separate processes / containers.** Collect the server's coverage too: run it under the coverage
  tool, stop it gracefully so it flushes (e.g. `SIGTERM` handlers that write the profile, or
  `coverage` with `sigterm = true`), copy the LCOV out of the container and pass both files with
  `--lcov`, mapping container paths with `--path-map`.
- **Trace source.** Prefer traces extracted from production middleware or a DB audit log over
  snapshots assembled inside the harness; the harness then cannot fabricate the states.
- **Lock the links.** Treat the spec (with its `#: src:` lines) and `obs.toml` as reviewed artifacts:
  removing a `src:` line turns the action into `SRC_MISSING`, but moving an anchor onto an
  always-executed line would weaken the gate.

## Report and exit codes

| Exit | Status |
| :--- | :--- |
| 0 | `ATTESTED` |
| 1 | `REFINEMENT_VIOLATED` (from the refinement; source execution not judged) |
| 2 | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` (no report) |
| 4 | `UNATTESTED_SOURCE_EXECUTION` |
| 5 | `INVALID_TRACE` (from the refinement; source execution not judged) |

The text output ends with one `[xiryu] Scope: <scope>; unmodeled: <unmodeled>` line. `--json` prints
the `xiryu-trace-attest/v1` report as one compact line, `--json-out PATH` writes it indented
(`--json-out -` prints only the indented JSON). Top-level keys: `schema, status, exit_code,
reason_code, assurance, check_init, refinement, lcov, actions, unattested_actions, unfired_actions,
scope, unmodeled`. Each entry of `actions` has `action, fired, steps, at, status, reason_code,
locations`, and each location `src, kind, checked, file, line, function, anchor, hits, result`
(`result`: `HIT`, `NOT_EXECUTED`, `NOT_INSTRUMENTED`, `FILE_NOT_IN_LCOV`, `UNCHECKED`).

`ATTESTED` is dynamic evidence that the annotated production locations ran during the covered run,
never a proof: it does not show that those executions produced the traced states, and it says
nothing about runs other than these traces.

Specs with `map` / `set` (Issue #119) are supported: a fired indexed-action instance is reported by its
public name (`lock(alice)`) and checked against the `#: src:` of its `action lock(k in m)` line, which every
instance inherits; the trace and `obs.toml` use public names as in `trace refine`.

## Not in Phase 2

`trace check` (abstract-state traces) and `.dsl` specs are not supported by `trace attest`; per-case
differential coverage is an operating pattern (one invocation per case), not built in; DA checksums
are accepted but not verified.
