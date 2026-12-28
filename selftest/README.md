# Test xiryu with its own DSFL

Run `python3 -B selftest/reach/check.py` after building to compare eight
[reach diagnostics](../research/reach/README.md) with the workflow model.

After building, run `python3 -B selftest/relations/check.py` to check five
diagnostic outcomes against [workflow requirements](relations/requirements.dsl).
This replays the current mixed Plan and uses a controlled old report by default.
See [historical replay and limits](../research/auto-relations/README.md).

Start at the repository root with Python 3.11+, Rust and CaDiCaL on PATH.
Use a checkout with its own binaries. The test drivers operate on disposable fixtures.

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
python3 -B tests/test_selftest.py
python3 -B tests/run_tests.py -p 'test_selftest*.py' -v
```

The first Python command runs the payment smoke case. The second includes the feedback checks and remaining
checks discovered by manual QA. Expect exit 0 with no skips. To inspect the two
inner verdicts directly, run these commands separately.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
for limit in 2 1; do
  "$x" conformance --domain workflow examples/api/payment_v2_design.dsl \
    examples/api/payment_diff_obs.toml --plan "$p/plan.json" --check-properties \
    --cmd "python3 -B $p/payment.py $limit"
  echo "exit=$?"
done
```

| Limit | Inner result | Independent driver log |
|---|---|---|
| 2 | CONFORMS, exit 0, both cases pass | Two resets, nine operations, last operation rejected |
| 1 | CONFORMANCE_VIOLATED, exit 1, ENABLED_REJECTED on step 4, second case NOT_RUN | One reset, four operations, no later work |

The outer [plan](conformance/plan.json) selects inputs. Its
[driver](conformance/driver.py) calls the inner CLI once per input, reads its JSON
and projects the actual observations. The inner command always targets the payment
service. The outer result must be CONFORMS. The [test](../tests/test_selftest.py)
also compares the full order of operations with a hand-written sequence.

A third outer input uses limit 1 and resets the service on rejection inside
the payment callback. It expects REJECTED_STATE_CHANGED at step 4 with the
same operation counts as the ordinary limit 1 case. The outer DSFL checks
both reasons. See the [before and after experiment](../research/project-adapter/README.md#自己テストへの適用).

The [mixed Plan study](conformance/comparison.md) checks attribution when a probe rejects an enabled action before an undriven step. Run `python3 -B tests/test_selftest.py SelfConformance.test_mixed_probe` for the two controls (exit 0).

## What each check covers

- **Models.** Run `$x check --domain workflow selftest/pipeline/requirements.dsl`
  and `$x capability --domain workflow --capability 'parse -> solve -> accept_first -> accept_second -> finish' selftest/pipeline/requirements.dsl`.
  Expect VERIFIED and SATISFIED, each exit 0. Safety alone would allow an implementation
  that never finishes. [Reachability tests](../tests/test_selftest_models.py) check the
  required paths and a model that stops prematurely. A witness establishes existence.
- **Verdicts.** [CLI tests](../tests/test_selftest_cli.py) compare actual process status,
  text and applicable JSON with fixed cases and the [workflow](verdict/requirements.dsl).
  A rejected check exits 4, a rejected proof exits 1. An unavailable conformance driver
  exits 2 and emits a diagnostic without a JSON report.
  [Contradictory initial constraints](verdict/empty.xry) yield VACUOUS and a
  [failed induction step](verdict/cti.xry) yields INCONCLUSIVE. Both exit 3.
  The [adapter experiment](../research/project-adapter/verdict_check.py) checks
  whether a consumer distinguishes them.
- **Evidence.** For [one bounded check](pipeline/ok.xry), wrappers forward solver and
  kernel calls, log protocol negotiation and pair each proof check with its completion.
  The two acceptances may arrive in either order. Parsing and final status are inferred
  from the CLI and evidence. The test checks both acceptances before recognizing success.
  It also exercises a SAT witness, malformed input, a stale kernel protocol and an empty
  certificate passed to the real kernel. A solver may already have started other work
  when a certificate fails. The failure must prevent VERIFIED.
- **Logs of a DSFL.** [Requirements](trace_domain/requirements.dsl) say what `trace check --domain` answers for every
  kind of log, name, option and translation result, also for a spec with `steps 0`.
  `python3 -B tests/test_trace_check_domain.py Requirements` runs the CLI on such inputs, records the answers and
  checks each record with `trace check --domain` against these requirements.
  The checks against a hand-written `.xry` in the same file do not depend on that command being right.
- **Lowering.** [Retries](compiler/retries.dsl) has 16 assignments (two states,
  two flag values, four counter values) and three actions. Check initial and forbidden
  sets and all 48 source/action pairs including unreachable sources and empty successor
  sets. Compare both the parsed Core relation and the declarative semantics with the
  independent finite table. Translation validation runs before enumeration.
- **Refinement.** The [map](refinement/map.txt) allows created → waiting to stutter.
  The test checks REFINES/0, the invalid waiting → paid step and wrong initialization
  (exit 1) and a malformed map (exit 2). It compares the reported endpoints and
  mapped pair with a hand-written authorization table. This covers safety only.

The [replay helper](model.py) uses the existing Rust compiler and checked declarative
relation. The compiler paths share a frontend. Keep the independent logs, finite
tables, golden tests, kernel tests and Lean checks. These tests cannot establish the
soundness of the binaries or the completeness of the requirements.

## Mutation checks

```sh
xiryu-forge-rs/target/release/xiryu meta --domain workflow --strict --verify-mutants-tv selftest/compiler/retries.dsl
```

Expect VERIFIED, three CAUGHT results and exit 0. The counter can represent 3,
so deleting the limit can actually violate the cap of 2. Stage enters the active
state before start, so dropping the started guard has an observable effect.
A fourth step is needed to exercise the third retry. Inspect survivors and
inconclusive results separately. The following controls also run in the Python suite.

| Changed input or observation | Expected detection | Test |
|---|---|---|
| Extra reset after the stopping point in the recorded events | Operation order differs | SelfConformance.test_payment |
| Rejection exit codes swapped or JSON inconsistent | Illegal verdict transition or inconsistent process result | Verdict.test_bad_reports |
| Proof bypass in the model or acceptance deleted from the real log | Safety violation or missing acceptance | Models.test_bypasses, Pipeline.test_evidence |
| Collection launches the CLI, NOT_RUN becomes success or a second invocation occurs | Illegal SDK trace | Models.test_sdk_mutants |
| Stricter guard or missing increment in the DSFL | Different retry successors | Compiler.test_table |
| Early capture in the design, or passing output substituted for the violation | Illegal mapped step or missed illegal capture | Refinement.test_refine |

These are targeted changes to fixtures, models and observations. They do not rewrite
production sources. The tests require specific failures. An unavailable executable,
timeout or unrelated exception does not count as detecting a mutant.

## v0.14.0 dogfooding (`selftest/v014/`)

Alongside the independent legacy models above (kept intact so a bug in a new feature cannot hide
behind itself), [v014/](v014/) dogfoods all Milestone #49 features (`#421`–`#426`):

- **`pipeline_sequence.{toml,dsl}`**: named `sequence` + nested `[steps.*]` typed step macros
  (`certify_step` with `role = "synthetic"`, `two_cert_pipeline`) with `[[examples]]` verified by
  `xiryu domain check` and `xiryu-contract.toml`.
- **`tier2_plugin_contract.{toml,dsl}`**: Tier 1/2 `VerifiedDomain` and `--frontend-plugin`
  verdict, exit-code, and `--emit-xry` suppression contract (`[exprs.emit_allowed]`,
  `[steps.record_outcome]`), replayed against real `sql_migration` runs via `trace check`.
- **`generated_verdict_contract.dsl`**: `#: x.frontend.origin`, `#: x.meta.role: user|synthetic`,
  and `#: x.meta.group` annotations checked with `meta` default filtering and `--include-synthetic`.
- **`plugin/`**: zero-dependency `xiryu-frontend/v1` Tier 1 and Tier 2 stdio self-audit plugin
  over `verdict_matrix.vspec` (including negative `VIOLATION` and `DOMAIN MISMATCH` controls).

Run `PYTHONPATH=tests python3 -B -m unittest -v tests/test_selftest_v014.py` (included in
`tests/run_tests.py --smoke`) and `xiryu contract check xiryu-contract.toml`.

## Real SDK runners

Install and build the chosen package using the [SDK guide](../sdk/README.md).
Use the same Python environment as pytest for the pytest command. From the root,
run each selected command separately and retain its output and exit status.

```sh
python3 -B selftest/sdk/matrix.py pytest
python3 -B selftest/sdk/matrix.py vitest
python3 -B selftest/sdk/matrix.py jest
python3 -B selftest/sdk/matrix.py rust
python3 -B selftest/sdk/matrix.py go
python3 -B selftest/sdk/matrix.py swift
python3 -B selftest/sdk/matrix.py kotlin
```

Each command requires all nine [SDK scenarios](../sdk/contracts/scenarios.json)
and exits 0 only when the observed runner outcomes and launch counts match.
The SDK workflow replays all nine scenarios, distinguishing an undriven environment from an invalid projection.
The two case reports and the total launches check sharing at suite granularity.
They cannot establish precise timestamps for individual cache reads.
NOT_RUN is a skip in pytest, Go and JUnit, and a diagnostic failure in the other runners.
The coverage case can fail while both payment cases pass.

pytest, Rust and Vitest use native discovery. The other four check the bridge list
separately, so framework-specific discovery side effects there remain unchecked.
pytest, Go, Rust, Jest and Vitest also select only second_retry and check that the
underlying plan still ran both cases. Swift and JUnit run the whole parameterized
suite. These toolchain checks are separate from Python CI. Missing tools fail
the selected command. Record unselected environments as untested.

## Feedback checks

[The workflow](feedback/requirements.dsl) gives four legal paths through PBT
and requirement review. The [tests](../tests/test_selftest_feedback.py) replay
observations from the built CLI through the translation-validated relation.
The main smoke suite runs the four paths. Manual QA additionally checks safety,
reachability and three deliberate bypasses of the model.

* For payment, the target rejects the second retry. A separate [driver](feedback/record.py)
  writes the reset, requested actions and outcomes of each process. The first three
  launches must be the target, the original and the target again. Shrinking must
  reproduce the exported sequence twice on the target and run that sequence on
  the original before export. The unstable original passes the sampled sequence
  and rejects the reduced one. Neither that run nor a zero budget may leave a
  regression or an SDK regression suite.
* For the [outbox](../research/observation/outbox), two variants omit the message
  and one of them also omits the receipt. The original projection sees only a
  saved order. Both observation gaps must earn zero initial detections. The
  ranking must keep the same order on a held-out missing receipt, count the two
  identical message histories once for priority and avoid double-counting the
  overlap. Only for this fixture, the test accepts the first proposed projection
  in a temporary directory and reruns the independent requirement. It must now
  detect both variants. This gives no evidence that a real business requirement
  should require a particular side effect.

## Automatic mutations and candidate review

The [mutation workflow](mutation/requirements.dsl) checks the evidence required to
select an improved plan. [The tests](../tests/test_selftest_mutation.py) compare
the initial, sampled and reviewed detection sets, replay candidate plans on the
original, exercise isolated observation changes and reject tradeoffs and uncertain
comparisons. A separate control automatically mutates the production reducer in
a copy. Changing its minimum budget check from less than two to at most two
prevents the required two calls. Run `python3 -B tests/run_tests.py -p 'test_selftest_mutation.py'`
and expect exit 0. See the [usage guide](../skills/xiryu/references/test-plans.md#implementation-mutations)
for application projects. The tests check these contracts on finite fixtures.

## Saved reports, interrupts and output files

`python3 -B tests/run_tests.py -p test_selftest_artifacts.py` drives the built commands
through four specifications. Expect exit 0 and ten tests. Windows runs only the last
specification and two of the other tests.

- [reports](artifacts/reports.dsl): which edited reports `test plan guide`, `extract` and
  `minimize` may use as evidence.
- [interrupt](artifacts/interrupt.dsl): what SIGTERM leaves at each moment of a run, from the
  start of the implementation to a blocked output.
- [outputs](artifacts/outputs.dsl): what is at the output path afterwards, also when that path
  is the specification itself, a link to it, a file it includes, or a file found in a directory.

- [programs](artifacts/programs.dsl): which started programs and temporary folders remain after
  Ctrl-C, SIGTERM, SIGHUP or a forced end. The solver, Python, LLM command and implementation are
  stand-ins that never end by themselves.

Set `XIRYU_UNDER_TEST` to drive another binary. The maintainer settled these answers, which no
document gave: a report of another release is accepted, `extract` and `minimize` accept a report
whose plan digest differs or whose rows lack `state` or `candidates`, and a run without a verdict
keeps an old report at `--json-out`. An output never replaces a file that the command reads, even when
the specification that includes it has errors. A request to end also ends the solver and the LLM
command. After a forced end, started programs may stay on Linux and macOS but not on Windows.

## Isolated implementation mutations

With the Linux release builds above, run from the repository root.

```sh
python3 -B selftest/feedback/mutate.py > /tmp/xiryu-feedback.jsonl
```

The [experiment](feedback/mutate.py) applies one source edit at a time to a
temporary copy. It rebuilds the Rust CLI offline, uses fresh Python processes
without bytecode caches, and preserves the tests, driver and requirements.
The original and restored controls must pass. Each edit runs twice. Build
failures, timeouts, test errors, skips or inconsistent assertions invalidate the
run. Discard partial output on nonzero exit.

Compare the existing PBT, diagnosis and ranking modules with the four new
feedback tests on the same edits. Each JSON line records the condition, CLI
digest, edited source digest where applicable, test counts, sum of individual
test durations in seconds and failed assertions per group. The tests run in
parallel, so the sum excludes compilation and differs from wall time. Count a
detection only after checking that the repeated assertion matches the intended
change. A failure in both groups counts once in the union. Report survivors
separately. The comparison measures these examples and these tests only.
