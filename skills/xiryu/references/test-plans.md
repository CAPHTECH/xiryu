# Serial implementation test plans

> **Standard vs. exploratory tiering ([adoption guidance](../../../docs/dsfl-adoption.ja.md)):**
> - **Standard implementation verification:** fixed regression `conformance --plan` runs (plus [`trace check --domain`](trace-check.md) and [differential comparison against an existing oracle](adequacy-review.md#compare-with-an-existing-implementation)).
> - **Optional / exploratory `xiryu test` workflows** (`test plan guide/compare/reduce`, `test source`, `test diagnose`, `test rank`, `test triage`, `test mutate`): research-derived adequacy and mutation tools, not default CI gates. Treat their suggestions as hypotheses requiring replay and human review.

Use a fixed plan to reach a specific boundary repeatedly across languages. Use random
`conformance` separately to explore other sequences. `conformance`, `test plan`, `test triage` and
`test diagnose` need CaDiCaL, the kernels and Forge, but no Python and no checkout. `test source` and `mutate`
also need Python 3.11+, and so does `test rank` for its source review. The examples below use fixtures and Python drivers of a checkout.
Use an isolated disposable target. Each case resets the fixture and can perform writes.

`xiryu test source` takes the arguments of `scripts/dsfl_source.py`. Spell options of the other tools except
`mutate` out in full.
For your own tooling, `xiryu test plan inspect --domain DOMAIN [--graph] SPEC OBS` prints the input digests, actions, roles
and written variables as JSON. `--graph` adds the reachable transitions of a model with at most 1024 states.
Exit 0 describes the model and says nothing about its requirements or an implementation.
When replaying from another directory, pass an absolute custom domain TOML path.
A plan holds digests of its input files as bytes. Keep the same line endings on every system, for example with
`eol=lf` in `.gitattributes`. Otherwise a replay on Windows can report changed inputs (exit 2).
A violation before the target action was attempted still fails conformance (exit 1)
but earns no mutation credit (`not_attempted`).

## Test multiple components

Use [a composed protocol fixture](composition.md#generate-implementation-tests) to check
one deterministic SAFE model against a serial driver. Run
`xiryu test plan generate --compose examples/composition/system.toml --out NEW_DIR`.
For deeper or larger products, repeat the `compose` options `--depth N` and
`--max-tuples N`. Exit 3 means incomplete exploration. A plan exceeding the
serial replay check budget exits 2 before output, including repeated prefixes.
Read `mapping.json` before wiring the driver. Generation alone runs no implementation.

To target one difference between two SAFE products, add
`--against OLD --observe OWNER` and optionally `--refusals` or
`--suggest-observations`. [Replay one difference](composition.md#replay-one-difference)
describes the shared sequence, the separate `old/` and `model/` plans and
when generation stops without a plan. Add
[`--shortest-common`](composition.md#find-the-shortest-shared-input) to
search both directions for a shortest shared input, counting hidden steps.
NoCommonDifference and CommonLimit both exit 3. Only the former exhausts
the search for the chosen view.

Use [`--cover-differences`](composition.md#cover-multiple-differences)
for a suite. Both plans have the same ordered case IDs and input groups.
Each strict probe starts from reset. Match each plan's results to
`cases[].id` in the generation report. A single case can cover multiple
differences. If replay stops at a violation, later cases are unchecked.
To drive later cases too, [continue after a case violation](#continue-after-a-case-violation).
Keep the generated directory, including `suite.json`, and save each
replay with `--json-out`. Use
[`test plan summarize DIR OLD_REPORT MODEL_REPORT`](composition.md#summarize-paired-replays)
to read both verdicts per difference without driving either implementation
again. Counts refer to differences. Multiple rows can share one failed case.

## Compare targets

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
"$x" conformance --domain workflow "$s" "$o" --plan "$p/plan.json" --check-properties \
  --cmd "python3 -B $p/payment.py"
```

Expect CONFORMS (0), two resets, eight applied operations and one rejection.
The first case must apply two gateway retries. The second observes a third rejection.
Changing the command to `python3 -B $p/payment.py 1` yields ENABLED_REJECTED (1)
at step 4. Substitute `node $p/payment.mjs` (Node.js 18+ recommended) or
`xiryu-forge-rs/target/release/examples/payment_stdio` after
`cargo build --release --manifest-path xiryu-forge-rs/Cargo.toml --example payment_stdio`.
Each accepts the same optional retry limit. Check the runtime exists before claiming coverage.
To add a language, implement the serial handshake, reset and step protocol in
[the driver guide](../../../docs/conformance-driver.en.md). Share the plan and observation
map. Compare projected states, rejection behaviour and reset boundaries with these examples.

## Continue after a case violation

Use `--continue-on-violation` with a fixed `--plan` when cases are
independent and the fixture can safely reset after a failure. This example
deliberately disables retries. Run it from a built checkout.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
"$x" conformance --domain workflow examples/api/payment_v2_design.dsl \
  examples/api/payment_diff_obs.toml --plan "$p/plan.json" \
  --continue-on-violation --cmd "python3 -B $p/payment.py 0" --json
```

Expect CONFORMANCE_VIOLATED (1), two resets and eight steps. Read
`plan.results` in case order. The first case (`second_retry`) fails with
`ENABLED_REJECTED` at `failure_step` 3 on `failure_action`
`retry_gateway_timeout`. Its fourth step is skipped. The same process
resets before `reject_third_retry`, which runs five steps. It gets
`NEVER_APPLIED` because the driver never accepted an enabled retry across
the run. This run-wide finding has no single failing step. It can replace
a contributing case's incomplete result but preserves a direct violation.
An `applied` answer that fails the transition check still counts in the
driver statistics, but cannot satisfy a probe's acceptance requirement.

The report sets `settings.continue_on_violation` to true. Each case stops
at its first violation. Step 0 means reset and has no action. The top-level
`violation` keeps the first direct violation, including its log, even if a
later case passes or is incomplete. Other failures have case summaries.
An invalid projection (5) or a driver-reported `IMPLEMENTATION_ERROR` (1)
stops execution and takes precedence at the top level. Later cases remain
`NOT_RUN`. The run-wide `NEVER_APPLIED` check is skipped on these terminal
findings, so a prior case's `PASS` covers only its local checks.
Protocol, timeout, resource and process errors give no verdict or report
(2), even after earlier violations. The checking budget spans the run. Only driven steps are
checked. A reset does not undo external side effects.

## Generate, replay and reduce

Keep the business requirements independent of the design. Use fresh output paths.
Continue with the variables above.

```sh
work=$(mktemp -d)
"$x" test plan generate --domain workflow \
  --req examples/api/payment_v2_capabilities.txt --boundaries retry_gateway_timeout \
  "$s" "$o" > "$work/plan.json" || exit $?
"$x" conformance --domain workflow "$s" "$o" --plan "$work/plan.json" \
  --cmd "python3 -B $p/payment.py" --check-properties
"$x" conformance --domain workflow "$s" "$o" --plan "$work/plan.json" \
  --cmd "python3 -B $p/payment.py 1" --check-properties --json-out "$work/failure.json" || test "$?" = 1
"$x" test plan extract "$work/failure.json" > "$work/replay.json"
"$x" test plan minimize "$work/failure.json" "$s" "$o" \
  --cmd "python3 -B $p/payment.py 1" --budget 30 > "$work/short.json"
"$x" conformance --domain workflow "$s" "$o" --plan "$work/short.json" --cmd "python3 -B $p/payment.py"
```

The generator invokes native `capability --test-paths --json`. A model failure preserves
the native exit and diagnostic on stderr and emits no plan. A successful payment run
covers one witness, eight conditional obligations and 23 boundary cases (175 requests).
Reducing the implementation limit alone fails the obligation at retry count 1.
Reducing both limits in the design and implementation still fails the independent
model requirements. Always inspect that verdict before testing the implementation.

Extract and minimize operate on single-episode violations. A saved report with a repeated key,
another schema or an exit code that contradicts its status is refused (2). They preserve the property
setting and input digests. Minimize verifies the original twice and tries deleting
one prefix action at a time. For 16 or more actions it first tries deleting contiguous blocks with up to half the remaining budget. It accepts only repeated matches of reason, last action,
observed state and sampled belief. Forbidden states also match the conditions and shared state. It can miss shorter cases, especially with
nondeterminism. The original report is retained. Budget counts new executions.
The repaired target above should pass the extracted and reduced plans (exit 0).

## Stateful property testing

Use a disposable driver with deterministic reset. Run from a built checkout with CaDiCaL.
The example deliberately limits retries to one on the second run.

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
d="python3 -B examples/conformance/payment/payment.py"
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --pbt "$w/good" \
  --episodes 100 --depth 12 --seed 7 --require-action-coverage
"$x" conformance --domain workflow "$s" "$o" --cmd "$d 1" --pbt "$w/bad" \
  --episodes 100 --depth 12 --seed 42 --shrink-budget 30
# Expect CONFORMANCE_VIOLATED (1) above. Replay on the repaired target.
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --plan "$w/bad/regression.json"
```

Expect CONFORMS (0), ENABLED_REJECTED (1), then CONFORMS (0). The reduced case
submits a payment, dispatches checks and retries twice. For SDKs set
`XIRYU_SUITE="$w/bad/regression-suite.json"` in the test runner environment.

- Use a new directory under an existing parent. Keep `--json-out` outside it.
  Only serial declarative domains with reset checks are supported. Omit
  `--plan`, `--export-contracts`, `--no-check-init` and nonzero parallel rates.
  Selection uses the current possible model states and action coverage, including
  negative requests. Inputs are public actions from the compiled model. There is
  no arbitrary payload generation. A seed repeats choices given the same model,
  runtime and responses. Use the recorded plan for exact requests.
- Each episode checks initialization, guards, effects, rejection state and
  mandatory acceptance of certainly enabled requests. All `forbid` conditions
  are checked at reset and after each successful conformance check. If every
  possible state violates a prohibition, the verdict is FORBID_REACHED (1).
  Mixed evidence yields PROPERTY_UNCERTAIN (INCOMPLETE, 3). Exploration stops
  on the first violation or incomplete case. Check `pbt.properties` for the
  number of prohibitions. Zero leaves only the conformance checks.
- `report.json` records the original run, seed, `plan.results`, `coverage.plan`
  and `pbt.shrink`. `plan.json` records attempted requests. `suite.json` keeps
  the optional action coverage gate (3 if insufficient). Repeat that flag when
  replaying the full plan directly. SDK suites use absolute spec and observation
  paths. Adjust them when moving fixtures. Use the same checkout version.
  The SDK bridge uses its own 30-second whole-suite timeout. For longer runs,
  set the suite's `timeout` in integer seconds (1–3600).
- A single-episode violation saves `failure.json` (with a reference, only after detection is confirmed). The default budget is 30 extra
  target launches for reduction. Use 0 to disable or at least 2 to confirm. Two matching fresh runs
  of the original and of each accepted deletion are required. The comparison
  includes the triggering step at the end of the candidate, failure reason,
  action, observation, sampled belief and, for FORBID_REACHED, the forbidden
  conditions and shared state. Block deletions (16+ actions) and the final single-action pass retain the last trigger
  and may stop at the budget. This does not guarantee a shortest sequence.
- Each trial launches a fresh process with its own checking budget. The CLI
  can reuse a validated translation within one reduction when the model is
  self-contained. Includes and inherited domains trigger fresh validation.
  Editing the root spec or projection between trials stops reduction with
  exit 2 and `replay_error`. Keep inputs stable through the last trial.
- Only reproduced cases produce `regression.json` and `regression-suite.json`.
  These check the isolated case without a whole-run coverage requirement.
  An unconfirmed violation still returns 1. A driver error during reduction
  returns 2 and leaves the initial report marked `replay_error`. An invalid
  observation mapping returns 5. Coverage counts confirmed transitions without
  a known denominator. Passing covers sampled behavior only. Check temporal
  properties and independent requirements separately.

### Guided exploration and surviving mutants

Use `--pbt-strategy coverage` to explore more state/action combinations.
Use `mutation` when a surviving implementation variant and the public action
affected by its edit are available. The following example supplies a variant
via the payment fixture's retry limit. The CLI never edits application code.

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
d="python3 -B examples/conformance/payment/payment.py"
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --pbt "$w/coverage" \
  --pbt-strategy coverage --episodes 12 --depth 12 --seed 7
"$x" conformance --domain workflow "$s" "$o" --cmd "$d 1" --pbt "$w/mutant" \
  --pbt-strategy mutation --mutation-action retry_gateway_timeout \
  --reference-cmd "$d" --episodes 12 --depth 12 --seed 7
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --plan "$w/mutant/regression.json"
```

Expect CONFORMS (0), CONFORMANCE_VIOLATED (1, mutation detected), then
CONFORMS (0). The six-request failure reduces to four requests.

- The default `random` retains the seeded policy. `coverage` counts requests
  per unambiguous model state and action. It favors new enabled actions,
  less-tried requests and negative probes including requests just disabled by
  the preceding step. `mutation` additionally tries the affected action once
  from each new state, even when disabled. Ambiguous beliefs use the random
  policy. See `coverage.guidance` for source states, attempted pairs and guided
  requests. Confirmed applied transitions remain in `coverage.plan`. These
  counts do not establish exhaustive coverage or application line coverage.
- `--cmd` is the variant and `--reference-cmd` is the clean implementation.
  Both must support the same stdio protocol and be isolated. The latter flag
  can also assess random or coverage runs. Mutation mode requires both commands
  and one drivable `--mutation-action`. The user supplies this mapping.
- Inspect `pbt.mutation.status` in report.json. Count only `detected`. The
  original passes the sampled plan (reference.json) and a fresh variant repeats
  the same violation at the same episode and step (confirmation.json).
  `survived` describes this sample only. `not_attempted`, `inconclusive` and
  `unconfirmed` give no detection credit. A target-reported IMPLEMENTATION_ERROR
  gives no credit. The exit code still describes target conformance. A failing
  reference or a process error aborts with 2.
- Full-plan checks run even with `--shrink-budget 0`. That budget covers variant
  reduction trials only. A reduced plan must also pass the reference before
  publication. A failure depending on previous resets may reproduce only with
  plan.json. In that case preserve the whole plan. Keep build and mutation IDs
  separately. Neither the mutation site nor code execution is attested.

## Plan contract

`xiryu-test-plan/v1` contains a domain and an ordered nonempty array of cases with unique
IDs, purpose and nonempty steps (a strict_probe may contain only reset with zero steps). Each step has one public action name. See
[the hand-written plan](../../../examples/conformance/payment/plan.json).
It follows the path to the retry limit. The separate [rejections plan](../../../examples/conformance/payment/rejections.json)
probes a retry before the checks start and a second submission. Replay both plans on a changed payment driver.
Limits are 10,000 cases and 1,000 steps per case. Only declarative domains and serial
execution are supported. Do not combine with seed, depth, episode count, nonzero parallel
rate, --require-enabled, --no-check-init or contract export. The target command belongs
on the command line. The plan cannot supply a command.

| Purpose | Meaning |
|---|---|
| required_path | Require every step. Refusing a certainly enabled step is a violation. |
| witness | Try a model execution. A legal refusal leaves the path incomplete. |
| must_enable | Reach the exact matching pre-state in `before`, then require the final action. |
| boundary | Reach `before`, then probe the named action, including disabled cases. |
| strict_probe | Reject refusal of a certainly enabled request. Allow legal rejections and continue. |
| probe | Drive all requests under the ordinary conformance policy. |

Plans generated from requirements carry requirement names and a requirements file digest. The runner
checks recorded spec, domain definition, compiled model and observation digests before
launch. Regenerate after editing any input, including independent requirements.
A hand-written plan without digests evaluates the current inputs. Preserve the target
revision, fixture configuration and runtime versions separately. A replay checks new
responses and cannot reproduce uncontrolled environment effects.

The optional boundary generator enumerates up to 65,536 assignments in a small
finite model, with a shortest prefix per reachable state and a probe of one action.
It can exhaust the checking budget. It does not enumerate all paths. The report
lists requested cases and observations separately, including projected state, candidate
count, step outcome, unmet cases and distinct confirmed transitions. The denominator
is unknown. Hidden states or alternate branches can prevent confirmed coverage.
Run-level NEVER_APPLIED applies when a probe tried a certainly enabled action
and that action was never applied across the run. The overall exit is 1.
Each contributing probe reports CONFORMANCE_VIOLATED, even if a later
step left that case incomplete. The run-level episode remains null. Read
the observations for the actual steps. A witness refusal alone cannot
establish this obligation. Unrelated incomplete cases retain their reasons.

| Exit | Interpretation |
|---|---|
| 0 | CONFORMS for driven observations only |
| 1 | CONFORMANCE_VIOLATED, including ENABLED_REJECTED or FORBID_REACHED |
| 2 | Invalid inputs, launch, protocol, timeout or resource error, no verdict |
| 3 | INCOMPLETE for missing environment control, ambiguous property or unreached target, or COVERAGE_INSUFFICIENT |
| 5 | INVALID_TRACE for an invalid projection |

By default the first violation stops execution. An incomplete case can be followed by another reset.
Read `plan.results` as well as the overall status. `--check-properties` checks safety
forbids at reset and after each accepted observation. If only some candidate states
violate a property, the result is incomplete. Live progress, unobserved external
effects and other executions remain unchecked. Treat reports as sensitive test data.
Plan reports omit target argv and raw snapshots but can include model values and diagnostics.

## Local HTTP fixture

Run `python3 -B examples/conformance/webhook/fixture.py` in a separate terminal.
Set PORT to the printed port. Only use the disposable loopback fixture.

```sh
w=examples/conformance/webhook
"$x" conformance --domain workflow "$w/webhook.dsl" "$w/obs.toml" \
  --plan "$w/plan.json" --check-properties --cmd "python3 -B $w/adapter.py $PORT $w/binding.json"
```

Expect CONFORMS (0), eight steps. Stop the fixture after use. For a repeatable
fault test run `cd tests && python3 -B -m unittest test_dsfl_plan.PlanTest.test_loopback_and_deadline`.
The test creates and stops its own server. It checks duplicate billing and expiry
after three virtual ticks, separately from transport timeouts.

The binding maps public actions to HTTP operations. Reset clears references and
creates a fresh isolated fixture. A response field saved as `order` can be used in
`/orders/{order}` or via `{"ref":"order","type":"id"}` in a body. IDs must be nonempty
strings. Unknown fields or missing references fail before that request. Only 403 and
409 on actions are business refusals. The snapshot endpoint returns elapsed virtual
time, phase and charge count even after rejection. The adapter does not retry writes.
A separate GET is meaningful here because the fixture changes only on driven events.
Do not assume that for an independently advancing production service.

## Framework SDKs

Use the [monorepo SDKs](../../../sdk/README.md) for native test discovery and reporting.
They use a built checkout and the existing conformance command. Run only the package you need.
For example, in a Python 3.11+ environment with pytest 8+ installed, run from the checkout:

```sh
(cd sdk/python && python3 -m pytest --collect-only -q)
(cd sdk/python && python3 -m pytest -v)
(cd sdk/python && PAYMENT_LIMIT=1 python3 -m pytest -v -rs)
```

Collection lists two IDs without starting the target. Expect two passes (exit 0),
then second_retry fails at retry_gateway_timeout step 4 with ENABLED_REJECTED
and reject_third_retry is NOT_RUN (pytest exit 1). Use the unfiltered runner for a suite verdict.
`whole_plan: true` explicitly permits all operations when a selected case starts.
A green filtered view cannot establish that all cases passed. Missing tooling, invalid output,
insufficient coverage and incomplete execution are not successful conformance.
Framework exit codes differ from the CLI's. Run `python3 sdk/verify.py pytest` after setup
to check error paths too. It returns 0 when the expected positive and negative outcomes agree.

- **Swift prerequisite and override:** Run `swift build --product PaymentDriver` in `sdk/swift`
  before `swift test`. Set `XIRYU_DRIVER` to override the driver executable path when running from
  Xcode or a custom build directory. Run `swift test -v --filter XiryuTestingTests` separately for
  the conformance and cancellation suite.
- **Swift case identification:** `swift test -v` shows parameterized `id` arguments on the console;
  Xcode displays them in Test Navigator and Test Report.
- **Host boundary:** The Swift SDK relies on `Foundation.Process` (macOS/Linux host only); in-app
  execution on iOS simulators or physical devices is outside scope.
- **Observed macOS arm64 CI evidence (`.github/workflows/sdk-swift-macos.yml`, commit `e30e288`, run `52390767618`, all 17 steps green):**
  `macOS 26.7.3 (25G342)` (`arm64`), `Apple Swift version 6.3.3 (swiftlang-6.3.3.1.3 clang-2100.1.1.101)`,
  `Xcode 26.6 (Build version 17F113)`, `Testing Library Version: 1902`, `CaDiCaL 2.1.3`, `xiryu 0.14.1`.
  Strict builds with `-Xswiftc -warnings-as-errors` passed with zero errors (`PaymentDriver` 10.35s,
  tests 11.12s); `XiryuTestingTests` passed 10/10 in 0.441s (actor isolation, async refusal vs.
  thrown error, waiter cancellation, inherited-stdout post-exit cancel 0.083s, `SIGKILL` escalation
  0.290s, real bridge cancellation 0.441s); `PaymentTests` passed `second_retry` and
  `reject_third_retry` at limit 2 (0.402s) and failed non-zero at `PAYMENT_LIMIT=1` with
  `Caught error: second_retry CONFORMANCE_VIOLATED ENABLED_REJECTED step=4 retry_gateway_timeout auth_retries=1`
  and `Caught error: reject_third_retry NOT_RUN`; `XIRYU_DRIVER` wrapper override passed (marker
  verified, 0.411s); `python3 sdk/verify.py swift` passed 9/9 scenarios (0 CLI launches for `absent`,
  1 for the other 8); `python3 -B selftest/sdk/matrix.py swift` passed 9/9 scenarios against
  `selftest/sdk/requirements.dsl`. The final R4 head commit re-runs the workflow in PR CI.
  Unchecked / out of scope: Xcode IDE GUI, iOS / simulator / real-device execution, Windows Swift,
  external registry publishing, and individual case-ID filtering for Swift Testing and JUnit 5.
- **Filtering across the six languages:** `selftest/sdk/matrix.py` verifies individual case-ID
  filtering for pytest, Vitest, Jest, cargo test, and Go (checking that the whole plan still runs
  once a case starts). Swift Testing and JUnit 5 are tested with the whole parameterized suite;
  individual case-ID filtering remains unverified on those two runners (see `selftest/README.md`).

## Self-tests and mutation checks

Use these commands in a checkout after building the release kernels and Forge with
CaDiCaL available. Run from the repository root.

```sh
python3 -B tests/test_selftest.py
python3 -B tests/run_tests.py -p 'test_selftest*.py'
xiryu-forge-rs/target/release/xiryu meta --domain workflow --strict --verify-mutants-tv selftest/compiler/retries.dsl
```

Run `python3 -B tests/test_selftest.py SelfConformance.test_mixed_probe` in a built checkout. Exit 0 checks the rejection and acceptance controls against the [attribution workflow](../../../selftest/attribution/requirements.dsl). The inner exits are 1 and 3. These serial payment examples do not cover every cause of incompleteness.

The first two commands exit 0 when the checks pass. The outer payment test requires
both inner CONFORMS/0 and CONFORMANCE_VIOLATED/1 with the expected stopping point.
Inspect the failing test and inner diagnostics before attributing a failure to the model.
The last command checks guard weakening. Expect base VERIFIED and three caught mutants
(exit 0). A surviving mutant can reflect a redundant guard or missing requirements.
An inconclusive mutant gives no detection evidence. The finite table also checks a
stricter retry limit and a lost update, which guard deletion alone cannot cover.

The feedback workflow checks actual driver launches before a reduced case is
published. A failed reference recheck or disabled shrinking must leave no
regression suite. It also reruns an observation proposal on a disposable outbox
fixture, keeping training and holdout results separate. A proposal alone earns
no baseline credit.

For the optional Linux source mutation experiment run
`python3 -B selftest/feedback/mutate.py > /tmp/xiryu-feedback.jsonl` with Cargo,
Python and CaDiCaL on PATH. See `selftest/README.md` for the comparison sets and
how to interpret the output. No SDK toolchains are needed for this experiment.

These are selected model and implementation checks. Shared parsing and finite observations
limit independence. For the separate real-runner checks use
`python3 -B selftest/sdk/matrix.py pytest` with pytest installed, or another runner
from the checkout's `selftest/README.md`. An unavailable tool is an error.

## Diagnose requirement gaps

### Source review

Starting from code without a trusted model? [Recover the implementation first](recovery.md), then replay alternatives without promoting guesses into required behavior.

Before running a driver, look for operations and effects absent from a declarative model.

```sh
p=research/observation/outbox
python3 -B scripts/dsfl_source.py --domain protocol --source "$p/service.py" "$p/initial.dsl" "$p/initial.toml"
```

Expect exit 3 and `xiryu-source-review/v1` JSON. Inspect the source lines, review the
`queued` declaration and expose `receipt` if the contract requires it. Repeat
`--operation Class.method=action` to align different names. Omit the alias for new actions.
Use `--driver FILE` for separate step and snapshot functions. The script parses
source without importing the target. It checks direct assignments, selected mutator names
and simple snapshot references. Helpers, aliases, dynamic calls and complex mappings can
hide effects. Local writes may be irrelevant. A capability example requires an action
and a reviewed initial path. Review types, initialization, guards, effects and mappings
before replay. Exit 0 means no hints, 2 means error. Static results give no detection credit.
See the [walkthrough](../../../docs/requirement-diagnosis.ja.md#python).

Python uses the standard library. TypeScript (including TSX), Rust, Go, Kotlin and
Swift use an optional Tree-sitter environment. From a built checkout with uv, run:

```sh
v=$(mktemp -d)
uv venv --python 3.12 "$v/env"
uv pip install --python "$v/env/bin/python" -r scripts/source_review/requirements.txt
p=research/observation/outbox
"$v/env/bin/python" -B scripts/dsfl_source.py --domain protocol \
  --source "$p/languages/orders.rs" "$p/initial.dsl" "$p/initial.toml"
```

Expect exit 3. `Orders.submit` suggests declaring queued and observing receipt.
`Orders.cancel` lacks a matching action. Switch to orders.ts, orders.go, orders.kt
or orders.swift to compare. Run `"$v/env/bin/python" -B scripts/source_review/verify.py`
to check the six examples and errors. This suite also runs the disposable Python
order driver to compare rankings from each language. It does not execute the
non-Python examples. The source extension selects the parser.
Override with `--language python|typescript|tsx|rust|go|kotlin|swift`. Use unique
function names per owner. Overloads and unsupported syntax can stop analysis (2).
Mapping looks at simple names in step assignments and snapshot literals. A name
match cannot establish data flow or coverage. Verify effects on a disposable driver.

### Rank observation candidates

Use a disposable original and one or more independently prepared implementation variants.
Supply the source options above and the same model, mapping and strict PBT plan used for the original.
For non-Python sources set `XIRYU_PYTHON` to the Python of the Tree-sitter environment.

```sh
p=research/observation/outbox
d="python3 -B $p/service.py"
w=$(mktemp -d)
xiryu-forge-rs/target/release/xiryu conformance --domain protocol "$p/model.dsl" "$p/obs.toml" \
  --cmd "$d" --pbt "$w/sample" --pbt-strategy coverage --episodes 3 --depth 4 --seed 7
xiryu-forge-rs/target/release/xiryu test rank --domain protocol --source "$p/service.py" \
  --req "$p/required.txt" --cmd "$d" --pbt-plan "$w/sample/plan.json" \
  --variant saved "$d unsaved" --variant message "$d missing_message" \
  --variant receipt "$d missing_receipt" --variant both "$d both" \
  --variant retry "$d lost_on_retry" \
  --out "$w/rank" "$p/model.dsl" "$p/obs.toml"
```

Generation conforms (0). Ranking returns 3. Read `$w/rank/report.json` and `source.json`.
Of five prepared faults, the baseline detects one. Adding queued detects three more,
including lost_on_retry on the second submit. Receipt detects two, one shared with
queued. The greedy ranking credits one further detection. For each field,
count distinct failing histories among newly detected variants. Multiply by
`--importance FIELD N` and divide by `--cost FIELD N` (positive integers up to
1000000, both default to 1). Ties prefer more distinct histories overall, then
field name. The same action, outcomes, visible states and reason up to the
first confirmed failure count once per field. A matching history does not
prove equivalent behavior. `priority` lists the scores and rates. The times
in `elapsed_ms` include reference and confirmation runs and do not affect order.

To evaluate a held-out set, replace `--variant retry "$d lost_on_retry"` above with
`--holdout retry "$d lost_on_retry" --importance receipt 3 --cost receipt 2`.
Use a fresh output directory. Receipt ranks first (1.5 vs 1). The held-out
failure is detected only by queued, and the order remains fixed. Inspect
`holdout.priority` for rates and unseen histories. Use different names and
commands across sets and verify build independence separately. Candidates reference line numbers and independent replay
files in their own directories. Inspect their attempt stage, reason and witness.

Each variant name represents one trial. Use one name per distinct mutation.
Only hidden variables with matching ignored direct paths and static hints are tried.
New operations and state definitions need review first. Each candidate is evaluated
separately on baseline survivors. Any unresolved trial removes that variant from
the common comparison set. Rates are null for an empty set. The union of separate
detections does not establish the result of a combined projection. Recheck it.
Exit 0 requires a complete baseline with no outstanding work. Exit 3 means gains,
survivors, exclusions or deferred hints. Input or tool errors return 2.
Original nonconformance stops scoring and preserves its verdict. Source analysis
does not establish which build the driver ran. See the [worked example](../../../docs/requirement-diagnosis.ja.md#ranking).

### Replay and diagnosis

Add `--pbt-plan DIR/plan.json` or a reduced `regression.json` to `test diagnose` to exercise remaining variants.
Use strict probes with property checks and matching inputs. The original must pass a fresh replay.
With `--audit-obs` the same actions can also expose an observation gap. These findings do not increment
`detected`. For `FULL_PLAN_ONLY`, replay the entire saved plan. An isolated case did not confirm the failure.
Review any proposed rule independently. See the [payment example](../../../docs/requirement-diagnosis.ja.md#pbt).

Use `test diagnose` when requirements already drive a serial implementation and you
want evidence about missed behaviours. Run the examples from the root of a checkout after building the CLI and kernel.
Use disposable fixtures that reset deterministically. The tool runs commands multiple times,
including requests outside model guards. Do not point it at live payment services.

Start with an intentionally incomplete requirement for one retry. The two comparison
drivers use the same application with the limit changed to one or three.

```sh
w=$(mktemp -d)
p=examples/conformance/payment
d="python3 -B $p/payment.py"
diagnose_payment() {
  xiryu-forge-rs/target/release/xiryu test diagnose --domain workflow --cmd "$d" \
    --variant one "$d 1" --variant three "$d 3" \
    examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml "$@"
}
diagnose_payment --req "$p/first_retry.txt" --extend retry_gateway_timeout \
  --depth 2 --out "$w/first" || test "$?" = 3
cat "$w/first/review-1.txt"
```

Expect exit 3, zero detections on the initial plan, ACCEPTANCE_GAP for one and
MISSING_PATH for three. Review the independent product requirement. In this example
two retries should be allowed and a third refused. Only after that review, try the
suggested exact pre-state and generate both allowed and refused boundary probes.

```sh
diagnose_payment --req "$w/first/review-1.txt" --boundaries retry_gateway_timeout \
  --out "$w/rechecked"
```

Expect exit 0 and two DETECTED results. The original passes and the variants fail at
steps 4 and 5 respectively. The suggested rule applies to one pre-state. Compare the
broader independently maintained rule in `examples/api/payment_v2_capabilities.txt`.
Do not assume every detail of the observed state belongs in the requirement.

### Evidence and scope

- Start with `--cmd` alone to run generated cases with property checks. Add any number of
  named `--variant NAME COMMAND` options for separately built drivers speaking the same
  protocol. No source mutation or build is performed. Confirm which implementation is
  loaded separately. The commands are passed to conformance as argv strings.
- A failing model obligation stops generation before the driver starts and preserves
  the capability diagnostic and exit. The original must conform under each requested
  check. A GUARD_FALSE on an applied path can indicate either a restrictive model or
  an implementation error. The proposed capability records a question for review.
- Repeat `--extend ACTION` to select the alphabet. Append suffixes of length 1 through
  `--depth` (default 1) to reset and initial case prefixes. Skip identical action paths.
  The default extra-case budget is 100. A length or case cutoff is reported. These probes
  can include rejected requests. `--boundaries ACTION` instead includes existing model
  boundaries in the initial plan. `--timeout` sets the per-driver-operation limit in seconds.
- For a second check on the original requirement paths, supply `--audit-obs FILE` with
  additional mappings for hidden variables. Keep all old mappings and settings. Remove
  ignored paths only for newly mapped fields. Both drivers must already expose those
  fields. The first actionable stage wins, so run the observation check separately if
  exploration found an earlier difference.
- Alternatively, pass `--suggest-obs` to the same script. Each simple hidden name with
  an exact ignored `$.name` path gets its own `review-obs-N.toml`. For example, expose
  a returned receipt and a recorded outbox event as separate booleans in the model
  and driver. Replay the same requirements and optional PBT cases with one more
  observation at a time. See the [outbox example](../../../docs/requirement-diagnosis.ja.md#outbox).
  Use `observation_candidates` to locate the projections tried. A confirmed
  OBSERVATION_GAP links the first successful `proposal.observation` and `proposal.mapping`
  in the variant's attempts. Review, combine and rerun as primary input. Exit 3 for
  review, 2 for no matching names. Use manual audit for ghost tables, nested paths
  or joint observations. This cannot discover effects the driver never exposes.
- Read `report.json` (also stdout, schema `xiryu-diagnosis/v1`). The original input files
  are unchanged. Use a new directory each run. Only rely on candidates linked from a
  completed report. A driver or protocol error can leave partial artifacts. Reports omit
  commands and raw snapshots. Plans and proposals may contain model state values.
- `plan.json` is the initial suite. A variant counts as DETECTED only if that plan
  reports a case violation confirmed by replay. The standalone candidate must pass on
  the original and reproduce twice on the variant. Match the first reason, step, final
  action, observed state and sampled belief. A required path proposal must reproduce an
  enabled refusal at the specified step. Use the corresponding projection for replay.
- MISSING_PATH points to an extra probe. ACCEPTANCE_GAP tests a stronger acceptance
  requirement when a variant refuses a call. An incomplete witness stays incomplete
  in the initial result. Where possible, a unique scalar pre-state yields a proposed
  `must_enable` rule. A linked proposal has passed generation and original replay, then
  failed twice on that obligation on the variant. OBSERVATION_GAP identifies a failure
  exposed with the additional mappings. None of these count as initial detections.
- ALLOWED_DIFFERENCE needs a decision about permitted alternatives. SURVIVED means
  no distinguishing evidence on the tested paths. UNCONFIRMED and UNRESOLVED include
  unstable replays, implementation-reported errors and failures without a responsible
  episode. No result proves semantic equivalence, requirement completeness or reachability
  of a changed source line.
- After successful generation the original's nonzero verdict takes precedence (1 violation,
  3 incomplete, 5 invalid trace). A tool or protocol error gives 2. With a conforming
  original, only an untruncated run with all supplied variants initially detected returns
  0. Otherwise review the findings at exit 3. No variants means original checks only.

## Implementation mutations

Use `xiryu test mutate` to compare a fixed requirement plan and a coverage-guided
PBT sample on the same source edits. Optionally include an ordinary test adapter.
Use a built checkout, CaDiCaL and a trusted disposable project. Drivers, adapters
and build scripts have normal process access. Source copies do not isolate files
outside the copy, network services or persistent state. Reset the fixture each time.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
w=$(mktemp -d)
"$x" test mutate --project "$p" --source payment.py --function step --unit unit.py \
  --domain workflow --req "$p/first_retry.txt" --out "$w/run" \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml
```

Expect exit 3 and `xiryu-mutation/v1` on stdout and in `report.json`. The initial
unit and fixed plans each detect one of five edits. PBT detects all five. Two
rounds add an acceptance condition and boundary checks, raising the fixed-plan
count to five. Inspect `review.selection` and each round's diagnosis before
editing requirements. Paths are relative to the output directory. Null means
keep the input. These are proposals evaluated on the same edits used to derive
them. Require independent review before adoption.

Choose a project-relative UTF-8 source file and one unambiguous function.
Python uses the source as a stdio driver unless `--driver FILE` is supplied.
An optional project-relative `--unit FILE` Python adapter runs in each copy
and emits only `{"status":"pass"}` with exit 0 or `{"status":"failed","test":"name"}`
with exit 1 for an actual assertion. Rust requires `--bin NAME`, the grammar pack
in `scripts/source_review/requirements.txt`, a lockfile and cached dependencies.
Each build uses its own target directory. The driver inherits the CLI working
directory. Read project files relative to the copied script or binary.

Use `--limit` to bound edits, `--seed`, `--episodes` and `--depth` for PBT,
`--rounds 0` for measurement alone and `--suggest-obs` for matching hidden fields.
Only a strict increase in the detected set with a passing original and no
unresolved comparisons advances the loop. The first qualifying change wins.
Check `baseline.excluded` before interpreting rates. Failures must repeat and
all methods use the same comparable cohort. An empty denominator yields null.
`baseline.gain_over_unit` divides extra detections from fixed and PBT together
by the cohort size (null without unit tests). `gain_over_fixed` does the same
for PBT additions to fixed. Neither includes the review rounds.
Exit 0 requires every enumerated edit detected by the initial fixed plan, with
no exclusions or truncation. Exit 2 signals invalid inputs or failed setup.
Exit 3 includes survivors, exclusions or truncation. Surviving tests cannot
establish source coverage or equivalence. See the [Japanese guide](../../../docs/implementation-mutation.ja.md)
for the Rust example and available edits.

### Held-out implementation edits

Choose source lines before looking at outcomes. Add `--holdout-lines 23,26,29`
to the payment command above with a fresh output directory. Expect exit 3.
Only line 25 supplies edits for diagnosis. The three reserved edits go from
1/3 to 3/3 detections. PBT already detects all three. Line numbers refer to
the first byte of each replacement, starting at line 1. Check the file after
refactoring. Every requested line must have an edit within the global limit,
and at least one development edit must remain.

Read `baseline` and `review` as development results only. Before building any
reserved copy the tool writes `selection.json` with the chosen artifacts and
hashes. `holdout` compares the original fixed plan, PBT, optional unit tests
and selected plan on one comparable cohort. `combined` excludes the selection.
Check `excluded`, `added`, `lost`, `net_gain` (selected minus fixed) and, with
units, `net_gain_with_unit` (unit + selected minus unit + fixed). Empty rates
are null. A miss in either group's original fixed plan still means exit 3.
These are separate source edits in the same project. Similar behaviors can
occur in both groups. After examining the results use fresh edits for any
further independent evaluation.

### Historical OSS comparisons

Use the [historical replay guide](../../../research/oss-blind/reproduce.md) in
a built checkout to compare frozen plans with past OSS fixes. Use a disposable
environment for upstream test code. Keep the parent's ordinary tests separate
from the fix's regression tests. The latter are evidence for adjudication only.
Run `python3 -B research/oss-blind/compare.py cachetools WORK/a/raw.json` after
the replay, substituting the actual work directory. Exit 0 and `matched 14 pairs`
mean the recorded observations match apart from timing, including expected
failures. This does not establish 14 bugs, a detection rate, or that all tests
passed. Read the inclusion decisions before citing a denominator. Never use
opened cases as new blind evidence for a tuned model.

### Python API coverage

Use `test source --api-coverage` when a passing model may omit public
operations. This mode returns `xiryu-api-coverage/v1`. Ordinary `test source`
still returns its source review. From a built checkout:

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/api/coverage
"$x" test source --api-coverage --domain protocol --source "$p/queue.py" \
  --driver "$p/queue.py" --operation Queue.enqueue=submit "$p/model.dsl" "$p/obs.toml"
```

Expect COVERAGE_INSUFFICIENT (3). The Python source is parsed without
importing it. Queue.enqueue is NOT_MEASURED. Queue.count and Queue.__ior__
(the in-place union operator) are UNMODELED. Each `--operation SYMBOL=ACTION`
overrides one binding and keeps all other candidates. Unknown or duplicate
bindings are errors (2). With no override, a matching method or function
name is a hypothesis. Check that the model action has the intended meaning.

To sample the trusted, disposable driver twice, run in the same shell:

```sh
"$x" test source --api-coverage --domain protocol --source "$p/queue.py" \
  --operation Queue.enqueue=submit --structure --probe-python python3 \
  --driver "$p/queue.py" "$p/model.dsl" "$p/obs.toml"
```

Expect COVERAGE_INSUFFICIENT (3) with one OBSERVED and two UNMODELED.
The single submit transition also leaves no enabled action, so the
separate strict structure audit reports FAIL. See the probe limits below.
Do not combine this mode with `--propose`.

Read `counts` and `operations` by qualified symbol. `lines` contains
definition starts including decorators. `binding` is explicit, name or
none. `observed_via` lists every sampled action that called the symbol,
including indirect calls and rejected steps.

|Status|Interpretation|
|---|---|
|UNMODELED|No action matched, even if another action called the symbol.|
|NOT_MEASURED|Matched without a probe, or a built-in, inherited candidate or alias without a distinct Python entry frame.|
|UNEXERCISED|No call seen on the associated action, including actions that never ran.|
|REJECTED_ONLY|Calls on that action occurred only during rejected steps.|
|OBSERVED|At least one call on that action during an applied step.|

Any gap yields COVERAGE_INSUFFICIENT (3). If all candidates are OBSERVED,
strict structure failure, rejected probes, differing observations or
unavailable law paths yield REVIEW_REQUIRED (3). Otherwise CALLS_OBSERVED
(0) means sampled dispatch only. The probe does not check conformance or
verify return values, effects, argument coverage or every definition.
Review the bindings and replay `probe.plan` with conformance and a stdio
driver when checking behavior. The example driver only exposes probe hooks.

This inventory covers one Python file. It includes public module functions
and methods of top-level public classes,
including common operators, context managers and container protocols.
Module hooks reset, step and snapshot are excluded only when --driver
names the same file. Setters and deleters have [setter] and [deleter]
suffixes. Simple aliases of local functions, alias chains, lambdas and
`property(...)` assignments can appear as `origin=alias_candidate`.
These have no separate traceable definition in this report. Both branches of
`if` definitions contribute to a single symbol. It also suggests callable
methods from the review interpreter for direct bases spelled dict, list or
set, including parameterized forms (`origin=builtin_candidate`, empty lines). A source definition takes
precedence. Shadowed names and inactive branches can overstate the surface.
By default, other inheritance, class aliases, dynamic attributes, re-exports, nested
classes, attribute assignments and arbitrary call results such as
`send = wrap(_send)` can leave gaps. The protocol list excludes e.g.
`__init__`, `__new__`, `__setattr__` and `__copy__`. A call on another
thread or outside step is not sampled.

### Suggest tests for API gaps

Add `--suggest-tests` to `test source --api-coverage` to turn gaps into
reviewable test cases. It adds `test_candidates` to the JSON. It does not
change coverage, run the suggestions, write files or import the source.
An explicit `--probe-python` still runs the trusted driver twice. Without
`--api-coverage`, the option is an input error (2).

From a built checkout, inspect the queue example with jq:

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
"$x" test source --api-coverage --suggest-tests --domain protocol \
  --source "$p/queue.py" --driver "$p/queue.py" --operation Queue.enqueue=submit \
  "$p/model.dsl" "$p/obs.toml" >"$w/queue.json" || test "$?" = 3
jq '.test_candidates.items[] | {symbol, status, case_id, assumption, python}' "$w/queue.json"
```

Expect COVERAGE_INSUFFICIENT (3) with three suggestions. Queue.enqueue
has a submit case. The two UNMODELED methods have no case. Review the
assumptions before copying any code. For Queue.count, initialize a fresh
queue with items [7, 7] and call the suggested `check(queue)`. Discard the
mapping union suggestion for Queue.__ior__ because this queue extends a
list. A matching method name alone cannot establish a contract.

- Each item preserves the symbol, action and status and gives a review step.
  OBSERVED symbols are omitted. The four fixed Python examples cover
  multiplicity and absence for count, mapping identity and key iteration
  for `__ior__`, empty then nonempty `extend` and reversed empty-slice
  assignment for `__setitem__`. They take a prepared subject and may mutate it. Other
  operations have null python and assumption fields.
- The shared `plan` is an ordinary fixed plan with one shortest available
  input sequence per bound action with a coverage gap. Each sequence
  ends in the corresponding action. Multiple items
  may refer to one case. Without a probe it uses the same bounded model
  search described below. With a probe it reuses sampled sequences, so a
  case can reproduce a gap already seen. Check the driver binding and the
  observed effects before interpreting results.
- A null case_id means no replay case was generated. Unbound operations
  need an action or a separate test. Check `plan_note` for unreachable
  actions or probe limits. A model-wide probe limit prevents all replay cases,
  even for otherwise simple actions. A null plan means no cases. A probe explicitly
  requested outside its supported limits still fails with exit 2.

In a small SortedList evaluation (M28, research/candidate-holdout), the
fixed Python examples missed all three directly reproduced defects.
Try larger inputs, membership after assignment and changes to a shallow
copy. A failure on both revisions does not identify the bug fixed between them.

For a replay with a trusted stdio driver, continue in the same shell:

```sh
p=research/observation/outbox
"$x" test source --api-coverage --suggest-tests --domain protocol \
  --source "$p/service.py" --driver "$p/service.py" \
  "$p/model.dsl" "$p/reviewed.toml" >"$w/review.json" || test "$?" = 3
(
jq -e '.test_candidates.plan' "$w/review.json" >"$w/plan.json" || exit $?
"$x" conformance --domain protocol "$p/model.dsl" "$p/reviewed.toml" \
  --plan "$w/plan.json" --cmd "python3 -B $p/service.py"
"$x" conformance --domain protocol "$p/model.dsl" "$p/reviewed.toml" \
  --plan "$w/plan.json" --cmd "python3 -B $p/service.py missing_message"
)
```

Expect source COVERAGE_INSUFFICIENT (3), then CONFORMS (0) and
CONFORMANCE_VIOLATED (1). The latter intentionally omits the notification.
This comparison covers only the sampled submit and its projected effects.
CONFORMS cannot establish that a specific Python symbol ran. Recheck the
binding and run an explicit probe to measure dispatch after a change.

### Collection boundaries and follow-up operations

Use `--suggest-sequences` with `test source --api-coverage` to include
`--suggest-tests` and add `test_candidates.sequences`. It is an input
error (2) without API coverage. This option leaves the verdict and replay
plan unchanged. Generation does not execute the checks or the source.
An explicit probe still runs its driver.

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
printf 'class Bag(set): pass\n' >"$w/bag.py"
"$x" test source --api-coverage --suggest-sequences --domain protocol \
  --source "$w/bag.py" "$p/model.dsl" "$p/obs.toml" >"$w/bag.json" || test "$?" = 3
jq '.test_candidates.sequences[] | {symbol, assumption, python}' "$w/bag.json"
```

Expect COVERAGE_INSUFFICIENT (3) and two sequence suggestions for
`Bag.add` and `Bag.discard`. Each snippet defines `check(make)`. After
reviewing a snippet, copy it into a trusted test and call `check(Bag)`
with the class in scope. The factory must build a fresh collection from
an iterable. In contrast, the single-operation examples in `items` take
a prepared instance. Never execute arbitrary report text automatically.

For uncovered methods the four fixed cases check:

- `__getitem__` checks endpoints, negative and invalid indices at sizes
  0, 1, 2, 999, 1000, 1001 and 1500, plus position 1200 at size 1500.
- `__setitem__` replaces a singleton value and checks membership and iteration.
- `add` updates a shallow copy and checks both collections.
- `discard` removes an absent, present and then already removed value.

Matching uses method names. Review the actual contract, especially for
collections with extra methods. Unsupported or already observed operations
produce no sequence. These finite examples cannot establish coverage,
correctness on other sizes, or rollback after a rejected update. In M29
the selected checks missed both confirmed SortedSet fixes. A later check
of indexed assignment exposed one of them (research/sequence-holdout).

### Select checks from the API

Use `test source --api-coverage --select-checks` to screen the collection
checks above against each class's public inventory. This implies
`--suggest-tests`. Add `--suggest-sequences` to also see the unfiltered
sequences. The verdict, exit code and replay plan stay the same.
Without API coverage the option is an input error (2).

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
cat >"$w/items.py" <<'PY'
class Items(list):
    def __setitem__(self, index, value):
        proposed = list(self)
        proposed[index] = value
        if proposed != sorted(proposed):
            raise ValueError("out of order")
        super().__setitem__(index, value)

class Partial:
    def add(self, value):
        pass
PY
"$x" test source --api-coverage --select-checks --domain protocol \
  --source "$w/items.py" "$p/model.dsl" "$p/obs.toml" >"$w/items.json" || test "$?" = 3
jq '.test_candidates.selection' "$w/items.json"
```

Expect COVERAGE_INSUFFICIENT (3). Under `selected`, Items has one
`sequence` each for indexed reads and writes, plus a separate
`rejected_slice` for writes. Under `deferred`, Partial.add has a reason
and no code. The selection uses the following rules.

- Only supported methods without OBSERVED status are targets. All
  statuses can supply supporting operations on the same class.
- Iteration can use `__iter__` or `__getitem__`. Replacement needs
  iteration. The copy/add, discard and rejected slice checks also need
  `__len__`. A `keys` method defers sequence-style indexing and assignment.
- Static names can miss inherited operations or suggest incompatible
  methods. Inspect the assumptions for each selected check. The CLI
  does not run generated code.

After review, run each selected snippet separately as `check(Items)`.
The rejected slice example applies only if replacing the first item of
[1, 2] with [3] must raise ValueError and leave the collection unchanged.
Skip it for ordinary lists. It checks length, iteration order and
membership of 1, 2 and 3 before and after the exception. A different
exception propagates. Passing this case gives no guarantee about other
errors, internal state or external effects.

In a small trial of five operations (M31, research/cross-project-checks),
no checks were selected for two confirmed fixes. For two others, the
selected checks passed on both revisions. Including deferred checks did not
recover any. Check inherited methods manually and track renames between
revisions. Use `--suggest-sequences` to inspect the unfiltered examples.
If both revisions fail a check, investigate the contract and the observed
state separately. For example, `copy.copy(x)` and `x.copy()` can behave
differently. Add direct checks for the actual operation, such as membership
after pop, positions after extend or reverse, and state after a failed insert.

### Compare inherited operations with list

With `test source --api-coverage`, add `--include-inherited` to look for
methods inherited from named classes in the same file, including private
bases, and from [standard list bases](#limits-of-the-inherited-scan).
This is a static inventory. An
`inherited_candidate` has empty lines. Even a traced call on the base
cannot identify the receiver as the child. A bound inherited candidate is
NOT_MEASURED and an unbound one is UNMODELED. The larger inventory can
change a successful result to COVERAGE_INSUFFICIENT (3).

Add `--compare-list` to include both inherited candidates and
`--suggest-tests`. Each entry in `test_candidates.list_comparisons`
contains a symbol, assumption and a Python snippet defining `check(make)`.
Both options require API coverage (otherwise exit 2). The CLI does not
import the target or execute generated code. A separately requested probe
still executes its driver.

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
printf 'class _Base(list): pass\nclass Items(_Base): pass\n' >"$w/items.py"
"$x" test source --api-coverage --compare-list --domain protocol \
  --source "$w/items.py" "$p/model.dsl" "$p/obs.toml" >"$w/compare.json" || test "$?" = 3
jq '.test_candidates.list_comparisons[] | {symbol, assumption, python}' "$w/compare.json"
jq '.test_candidates.list_reinitializations[]' "$w/compare.json"
```

Expect COVERAGE_INSUFFICIENT (3) and four entries in `list_comparisons` for Items. Check
the assumptions and review each of those four snippets before running it as
`check(Items)` in a trusted test. Supply a factory that accepts an iterable
of distinct integers and returns a fresh collection. Use only operations
whose documented behavior matches Python list for the example inputs.

- `reverse` checks order after reversal and restoration.
- `extend` checks state after successive appends of new values.
  Its snippet also defines `check_self_extend(make)`. Only call it if
  duplicates are allowed and extending a sequence with itself should
  append its original elements once. The ordinary `check(make)` never
  calls this second function.
- `pop` checks returned values and removal, then attempts an empty pop.
- `insert` first uses an overflowing index, then a valid insertion.

Targets need a gap, `__len__` and either `__iter__` or `__getitem__` on the
same class. A visible `keys` excludes mapping-like owners. A visible
`discard` without `__getitem__` excludes unordered sets. These are name
heuristics. At each step,
compare the return value and its type or the exception type. A subclass of
the exception that `list` raises also matches. Also compare
length, order, membership of integers 1 through 4 and positions of present
items when index is callable, initially and after each step including
rejection. The ordinary inputs use distinct values. These checks do not
cover all indices, exception messages, internal state or external effects.

For the Items example above, review the generated Python before running
this Linux example in the same shell. It combines the two class definitions
with the reviewed snippet and calls only the self-extension check.

```bash
(
set -eo pipefail
cat "$w/items.py" >"$w/items_check.py"
jq -er '.test_candidates.list_comparisons[] | select(.symbol == "Items.extend") | .python' "$w/compare.json" >>"$w/items_check.py"
echo 'check_self_extend(Items)' >>"$w/items_check.py"
ulimit -v 262144
timeout -s KILL 10 python3 -I -S -B "$w/items_check.py"
)
```

Expect exit 0 and no output. An implementation that iterates over its
growing receiver can exhaust memory. The snippet sets no limits itself.
Limit memory and enforce a timeout from outside the Python process.
A timeout or resource failure is inconclusive. The self-extension check
propagates MemoryError. Aliasing through iterators is untested.

The call should return normally. It compares `x.extend(x)` starting from
`[1, 2]` against list, including a None return and state `[1, 2, 1, 2]`.
If available, index must report the first occurrence. An AssertionError
reports a mismatch under these assumptions.

#### Check reinitialization on the same object

With `--compare-list`, `test_candidates.list_reinitializations` contains
one entry per class represented in `list_comparisons`, in first appearance
order. Without comparisons the array is empty, for example when all
relevant operations have already been observed. An empty array provides
no evidence about reinitialization. Each entry has `owner`,
`assumption` and `python`. This suggestion does not add `__init__` to
the API inventory or change the coverage verdict.

Use it only when the class promises that calling `__init__()` again with
no arguments clears its contents. Repeating initialization can reopen files
or register callbacks twice. Use only trusted classes without external
side effects during initialization. Review the generated code and the
contract before running the example below with the Items files above.

```bash
(
set -eo pipefail
cat "$w/items.py" >"$w/reset.py"
jq -er '.test_candidates.list_reinitializations[] | select(.owner == "Items") | .python' "$w/compare.json" >>"$w/reset.py"
echo 'check_reinitialize(Items)' >>"$w/reset.py"
python3 -I -S -B "$w/reset.py"
)
```

Expect exit 0 and no output. The check constructs one fresh instance
from `[1, 2]`, verifies its initial state, calls `x.__init__()` on that
instance and compares against list. It expects a None return, zero length,
empty iteration and no membership for 1 through 4. An AssertionError
indicates a mismatch under these assumptions. Required arguments or a
different reset contract make the example inapplicable. This does not test
reinitialization from another iterable, private metadata or external effects.

#### Check result types for addition and slicing

`--compare-list` adds `test_candidates.list_result_types` with a symbol,
assumption and Python snippet for each eligible gap in `__add__` or
`__getitem__`. The same sequence name filters apply as for the four
mutators, but no mutator gap is required. A visible `__getitem__` alone
does not establish slice support. Review the API contract before use.

For this example, assume addition promises an instance of Batch and
slicing promises exactly Batch. Generate the suggestions and inspect them.

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
cat >"$w/batch.py" <<'PYTHON'
class Batch(list):
    def __add__(self, other):
        return Batch(super().__add__(other))

    def __getitem__(self, key):
        value = super().__getitem__(key)
        return Batch(value) if isinstance(key, slice) else value
PYTHON
(
set -e
code=0
"$x" test source --api-coverage --compare-list --domain protocol \
  --source "$w/batch.py" "$p/model.dsl" "$p/obs.toml" >"$w/types.json" || code=$?
test "$code" = 3
jq -e '.test_candidates.list_result_types[]' "$w/types.json"
)
```

Expect COVERAGE_INSUFFICIENT (3) and two result type suggestions. Run
each reviewed snippet in its own test. Both define `check_result_type`.
Use trusted classes in isolated processes with time and memory limits
as in this Linux example.

```bash
(
set -eo pipefail
ulimit -v 262144
for method in __add__ __getitem__; do
  cat "$w/batch.py" >"$w/test_type.py"
  jq -er --arg symbol "Batch.$method" '.test_candidates.list_result_types[] | select(.symbol == $symbol) | .python' "$w/types.json" >>"$w/test_type.py"
  if [[ $method == __add__ ]]; then
    echo 'check_result_type(Batch, Batch, exact=False)' >>"$w/test_type.py"
  else
    echo 'check_result_type(Batch, Batch, exact=True)' >>"$w/test_type.py"
  fi
  timeout -s KILL 10 python3 -I -S -B "$w/test_type.py"
done
)
```

Expect exit 0 and no output. Supply a factory for a fresh sequence and
the class the API promises. Use `exact=True` for class identity or
`exact=False` for `isinstance`. A plain list subclass may return list
for both operations. Inheritance alone gives no reason to require the
subclass. Skip a check if the operation or class promise is unspecified.

The checks start with `[1, 2]` and require support for adding a plain list
(`x + [3]`) or taking a slice (`x[1:]`), respectively. They compare lengths
and elements in order against list, check the inputs retain their values
and test the requested result type. A mismatch raises AssertionError.
Each comparison reads at most one element beyond the expected count.
Operations can still hang or raise exceptions. A timeout or resource
failure is inconclusive. Passing these inputs does not establish behavior
for other slices, reflected addition, nested values or metadata.

#### Check that a shallow copy is independent

`--compare-list` adds `test_candidates.list_shallow_copies` with one entry
per class that shows `append` and passes the same sequence name filters.
Each entry has `owner`, `assumption` and `python`. `copy.copy` is not part
of the API inventory, so the entry appears even if every listed operation
was observed. It does not change the counts, verdict or exit code.

Use it only when the API promises that `copy.copy(x)` returns an
independent outer container. Views and handles that share storage on
purpose do not make this promise. By default `copy.copy` copies instance
attributes by reference, so a wrapper that holds a list shares that list
with its copy. This Log class has the problem.

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
cat >"$w/log.py" <<'PYTHON'
class Log:
    def __init__(self, items=()):
        self.items = list(items)

    def __len__(self):
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def append(self, item):
        self.items.append(item)
PYTHON
(
set -e
code=0
"$x" test source --api-coverage --compare-list --domain protocol \
  --source "$w/log.py" "$p/model.dsl" "$p/obs.toml" >"$w/copy.json" || code=$?
test "$code" = 3
jq -e '.test_candidates.list_shallow_copies[]' "$w/copy.json"
)
```

Expect COVERAGE_INSUFFICIENT (3) and one entry with owner Log. Review the
snippet, then run it in an isolated process as in this Linux example.

```bash
run_copy_check() (
  set -eo pipefail
  ulimit -v 262144
  cat "$w/log.py" >"$w/test_copy.py"
  printf '\n' >>"$w/test_copy.py"
  jq -er '.test_candidates.list_shallow_copies[] | select(.owner == "Log") | .python' "$w/copy.json" >>"$w/test_copy.py"
  echo 'check_shallow_copy(Log)' >>"$w/test_copy.py"
  timeout -s KILL 10 python3 -I -S -B "$w/test_copy.py"
)
run_copy_check
```

Expect exit 1 and an AssertionError starting with
`original after appending to the copy`. Give the copy its own list and run
the same check again.

```bash
cat >>"$w/log.py" <<'PYTHON'

    def __copy__(self):
        return type(self)(self.items)
PYTHON
run_copy_check
```

Expect exit 0 and no output. The check builds `[1, 2]`, calls `copy.copy`,
compares both objects with `[1, 2]`, appends 3 to the copy, then requires
`[1, 2, 3]` in the copy and `[1, 2]` in the original. The label in the
AssertionError names the state that differed. Each comparison reads at most
one element beyond the expected count. Other exceptions, a timeout or a
resource failure are inconclusive.

`x.copy()` is a separate operation and may behave differently. Passing does
not cover it, appends to the original, other mutators, nested values, the
result type or other instance attributes.

#### Check item assignment and deletion

`--compare-list` adds `test_candidates.list_item_edits` with a symbol,
assumption and Python snippet for each eligible gap in `__setitem__` or
`__delitem__`. Each snippet defines two functions.

- `check(make)` uses integer indices. It starts with indices just outside
  both ends, which list rejects with IndexError, then edits the first and
  last items.
- `check_slices(make)` uses slices. Call it only if the API promises list
  semantics for slices. Assignment covers a value that is not iterable
  (TypeError), an iterator, an insertion, an extended slice with a wrong
  (ValueError) and a right size, and an empty replacement. Deletion covers
  a prefix, an extended slice, an empty range and the two remaining items
  with `del x[:]`.

After every step the snippet compares the exception type (a subclass of the
list exception also matches), length, order,
membership and, if index is callable, positions with list. Return values of the two methods are ignored, as in
`x[i] = v` and `del x[i]`.

This Track class wraps a negative index but does not reject one that is too
small. `del x[-5]` on four items silently removes the last one.

```sh
x=xiryu-forge-rs/target/release/xiryu
w=$(mktemp -d)
p=examples/api/coverage
cat >"$w/track.py" <<'PYTHON'
class Track(list):
    def __delitem__(self, key):
        if isinstance(key, int) and key < 0:
            key += len(self)
        super().__delitem__(key)
PYTHON
(
set -e
code=0
"$x" test source --api-coverage --compare-list --domain protocol \
  --source "$w/track.py" "$p/model.dsl" "$p/obs.toml" >"$w/edits.json" || code=$?
test "$code" = 3
jq -e '.test_candidates.list_item_edits[] | {symbol, assumption, python}' "$w/edits.json"
)
```

Expect COVERAGE_INSUFFICIENT (3) and entries for `Track.__delitem__` and
`Track.__setitem__`. Review the snippet, then run it in an isolated process
as in this Linux example.

```bash
(
set -eo pipefail
ulimit -v 262144
cat "$w/track.py" >"$w/test_edits.py"
jq -er '.test_candidates.list_item_edits[] | select(.symbol == "Track.__delitem__") | .python' "$w/edits.json" >>"$w/test_edits.py"
echo 'check_slices(Track); check(Track)' >>"$w/test_edits.py"
timeout -s KILL 10 python3 -I -S -B "$w/test_edits.py"
)
```

Expect exit 1 and an AssertionError starting with `step 1:` that names
IndexError. The slices pass. After adding these two lines below
`key += len(self)`, the same command exits 0 without output.

```python
            if key < 0:
                raise IndexError("index out of range")
```

The checks do not cover other indices or slices, index objects other than
int, negative steps, nested values, notifications or validation rules. An
operation that was observed has no entry, even if only integer indices were
tried. Both functions propagate MemoryError. A timeout or resource failure
is inconclusive.

#### Limits of the inherited scan

The inherited scan follows earlier named bases in this file, built-in
`list`, `dict` and `set`, and these standard bases.

| Module | Names |
|---|---|
| `collections.abc` and the legacy `collections` spelling | `Sequence`, `MutableSequence` |
| `typing` | `Sequence`, `MutableSequence`, `List` |
| `collections` | `UserList` |

Subscripts such as `List[int]`, import aliases and qualified names such as
`typing.List`, `collections.UserList` or `abc.MutableSequence` after
`from collections import abc` also work. Names re-exported by a
project module, such as `from project._compat import UserList`, are not
followed. The abstract methods of `Sequence` and `MutableSequence`, such as
`__len__`, are candidates even if no visible class defines them, because a
usable class must implement them somewhere. Suggestions go by method names, so a class that
defines `append` or `insert` only to reject changes also gets them. Discard those. Without `--include-inherited` or `--compare-list` the inventory
ignores these imports. With them, more visible operations can turn CALLS_OBSERVED (0) into
COVERAGE_INSUFFICIENT (3). The scan combines candidate names without
resolving runtime method order. Dynamic definitions, shadowing, branches
and other imports can give extra or missing candidates. The four M31
regressions were used to design these checks. The general detection rate is unknown.

In M33 (research/list-comparison), the four ordinary examples passed on
both sides of 47 changes to FrozenList and BoxList. They missed all four
confirmed BoxList fixes. M34 uses the known self-extension case as a
regression with an external bound on append calls. M35 replays the known
reinitialization fix separately. M36 uses the two known fixes for
addition and slicing with the upstream class requirements. All four
are regression examples.

M37 (research/userlist) compared five CPython UserList changes. The
ordinary checks missed both confirmed fixes. The added slice check
distinguished one fix with both exact and isinstance matching. A plain
list result was already visible in the starting version. Excluding
that known difference, the only confirmed fix concerned shallow copying,
which all eight checks missed. M38 replays that fix with
[check_shallow_copy](#check-that-a-shallow-copy-is-independent) as a
regression example and leaves the M37 scores unchanged.

M39 (research/unseen-lists) fixed its sample, checks and scoring before
opening 39 changes to four classes not used before. Of five confirmed
fixes, the suggested checks distinguished one and all nine checks run
without regard to suggestions distinguished two. Both were shallow copy
fixes. The other eight checks distinguished none. The three misses were
deletion at an index below the start, assignment of a non-iterable to a
slice and assignment of an iterator to a slice. None of the nine checks
calls these operations. M41 adds them as
[item edits](#check-item-assignment-and-deletion) and distinguishes all
three as known regressions, which does not change the M39 scores. Five fixes are too few to estimate a general detection rate.

In M39 one copy fix was missed by the suggestions because its class
inherited from `typing.MutableSequence`. M40 follows that base and
`typing.List` and `UserList`, and now suggests the check. The M39 scores
are unchanged because this fix was already known.

M42 (research/unseen-lists-2) repeated the measurement on 285 changes to
seven classes from five other projects, again fixing the sample, checks and
scoring first. Of fourteen confirmed fixes, twelve in two projects, the
suggested checks distinguished three: a shallow copy, deletion at index -1
and assignment of an iterator to a slice. The M39 version distinguished
only the first. One more slice assignment was distinguished only by a check
that was not suggested. The misses were reads and deletions with negative slice
bounds or steps, `insert` at a negative index, `index` bounds, `==`, `extend` with
a non-iterable, `pop` while iterating and index arguments that are not plain
integers. The list checks do not call these operations, so passing them is no
evidence there. One of these fixes also repaired self-extension.
`check_self_extend` reached the resource limit only on its parent, which the
scoring does not count, and was not suggested.

M42 also found two defects in the checks, which M43 fixes. A class that raised its own
subclass of IndexError or TypeError failed although handlers for the base
class work. The list comparisons and item edits now accept such a subclass. A class that inherited
`__len__` from a base in another file got no list suggestions even if it
also inherited MutableSequence. It now gets them. The M42 scores are unchanged.

If a class has list semantics through a base that the scan does not
follow, a missing entry is no evidence. Generate the snippets from a
stand-in `class Items(list): pass`, review their assumptions and call
them with the real class.

### Structural review

Use this when actions may be missing or an abstraction merges materially different states.
Add `--structure` to `test source` for the native strict audit plus static review. Python includes
indexing methods and suggests input boundaries. This alone does not execute the target.
With a trusted, resettable, disposable Python project, explicitly opt into runtime tracing:

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/observation/outbox
w=$(mktemp -d)
"$x" test source --structure --domain protocol --source "$p/service.py" \
  --driver "$p/service.py" --probe-python python3 \
  "$p/initial.dsl" "$p/initial.toml" >"$w/report.json"
jq '.probe.plan' "$w/report.json" >"$w/plan.json"
"$x" conformance --domain protocol "$p/initial.dsl" "$p/initial.toml" \
  --plan "$w/plan.json" --cmd "python3 -B $p/service.py" --check-properties
```

Expect source exit 3 (review), strict structure FAIL, submit observed and replay CONFORMS / 0.
Exit 0 from source means no hints, 2 means an error. The example has no repeatable pairs.
Check `operations[].dispatch`, `boundary_sites`, `observed_inputs` and `probe.calls` for gaps.
Tracing records same-thread Python calls in the specified file during step, including indirect calls.
The driver runs with normal permissions twice (30 seconds each). At stdin EOF it must expose reset,
step and a JSON snapshot function named snapshot. Use one initial state, deterministic inputs only,
up to 16 actions and 1024 state assignments. For each stuttering or commuting law, compare raw
snapshots from one jointly enabled prefix. Optionally include a finite, side-effect-free, JSON-compatible
global sequence with `--watch-sequence NAME`. Inspect `probe.differences`, rejected cases and
no_path separately. A difference need not matter to the contract. A missing call may reflect limited
sampling. See the [Japanese guide](../../../docs/structure-source.ja.md) for a historical replay.

### Review a requirement against the implementation

Start with an independently expected effect, its source and the cases that
must remain possible. Record a hypothesis if the source is missing. Write
a DSFL for the relevant state and transitions. Use `check` for safety and
`capability` for required sequences. A witness shows one possible outcome.
Check the expected effects separately, including rejected calls.

| Evidence | Next action for the user's AI |
|---|---|
| Different orders or owners have the same total | Add an identifier, per-object observation or ordered log. Recheck both examples. |
| An expected effect has no recorded value | Extend the driver and observation map. Distinguish absent, null and unobserved values. |
| A reachable operation was never tried | Supply the binding and arguments. Exercise the boundary and one more call, including retry or reentry if supported. |
| Two paths promise the same effect | Compare [equivalent paths](ambiguity.md#compare-equivalent-api-paths) and apply the direct expectation to both. |
| A previously allowed example disappears | Check for overconstraint and lost coverage before accepting any gain. |

Try this in a built checkout with the trusted disposable buffer example.
The first pass uses a presence flag. For the second, inspect the supplied
count model and its observation map. It models a capacity of three, a
hypothesis here. In your project write your own candidate separately.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/structure-review
w=$(mktemp -d)
review_buffer() {
  "$x" test source --structure --domain protocol --source "$p/app/buffer.py" \
    --driver "$p/app/buffer.py" --probe-python python3 --watch-sequence data \
    --req "$p/required.txt" --project "$p/app" --function put \
    "$@" "$p/model.dsl" "$p/obs.toml"
}
review_buffer --propose "$w/before" || test "$?" = 3
"$x" test source --read-review "$w/before" --focus gaps
review_buffer --candidate "$p/count" --propose "$w/after" || test "$?" = 3
"$x" test source --read-review "$w/after" --focus decision
```

Both proposals exit 3. The lookups exit 0. The initial summary requires
manual review. Inspect the repeated put and the parity mismatch at step
four. The count model catches two sampled edits previously missed. Its
check is VERIFIED and replay CONFORMS, but strict structure still reports
FAIL. The candidate is on hold. Confirm that the fourth put should be
accepted without increasing size, and whether clear and refill are allowed.
Stop adoption while evidence is missing. Keep the original, replay protected
cases and compare added, lost and excluded detections. Evaluate on fresh
examples before claiming improvement beyond these edits. See [proposal
feedback](#proposal-feedback) for limits and evidence files.

### Proposal feedback

When two concrete states collapse into one protocol state, start with the command below
without `--candidate "$p/count"`. Run only with a trusted disposable Python driver. For a second
pass, use a fresh directory and supply a separately written model, as shown here.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/structure-review
w=$(mktemp -d)
"$x" test source --structure --domain protocol --source "$p/app/buffer.py" \
  --driver "$p/app/buffer.py" --probe-python python3 --watch-sequence data \
  --req "$p/required.txt" --project "$p/app" --function put \
  --candidate "$p/count" --propose "$w/report" "$p/model.dsl" "$p/obs.toml"
```

Exit 3 means review even with no proposals. Exit 2 means an input or execution error.
Read stdout (`review.md`) first. Consult `source.json` for calls and traces, `report.json`
for proposal evidence and mutation IDs, and individual `check.json`, `structure.json`
and `*.failure.json` for verdicts and counterexamples. No model service is contacted.
Mechanical edits support one simple init, Boolean flags, single-line actions and a flat
observation map. They fit at most eight differences. Some observations apply only on
specific paths. API drafts still need a contract and driver binding.

Ask what an observed difference means to users. Here a parity toggle fails on the fourth
put. Model capacity three using a count in a separate `model.dsl` with `obs.toml`
(`$.review_length` reads the watched sequence length). Optional `required.txt` adds
obligations to the original `--req`. Check that observations and invariants still cover
the intended contract. The original driver runs repeatedly. A candidate directory never selects a script to run.
Both `--candidate` and optional paired `--project` / `--function` require `--req`.
Keep both Python files inside the project and the new output directory outside it.

Expect VERIFIED, CONFORMS and a remaining strict structure FAIL for the count model.
The fixed plans, original probes and eight sampled episodes detect 0/2 versus 2/2 edits.
Compare added, lost and excluded IDs. An unconfirmed alternative earns no comparison.
This measures the entire proposal including added cases, with up to eight edits in one
function. Review independent examples before adoption. It establishes neither semantic
equivalence nor generalization to new defects.

### Serial plan adequacy

When the question is which reachable states and operation orders a successful run
actually checked, use `test plan guide --analysis-out DIR`.
Run on a trusted fixed-plan report with initial checking enabled. Use a separate
call for selecting probes. No driver runs during analysis or reading.

```sh
(
set -e
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment/plan.json
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --plan "$p" \
  --cmd "python3 -B examples/conformance/payment/payment.py" --check-properties --json > "$w/run.json"
"$x" test plan guide --domain workflow --max-steps 12 --report "$w/run.json" \
  --analysis-out "$w/analysis" "$p" "$s" "$o"
"$x" test source --read-review "$w/analysis"
"$x" test source --read-review "$w/analysis" --focus gaps
"$x" test source --read-review "$w/analysis" --focus gap/G1
)
```

All five calls exit 0. Expect CONFORMS, guide review, 5/23 states, 4/43 applied
transitions and 3/108 consecutive action orders. G1 gives a model path for
pass_fraud_check. Check inputs and replay before claiming implementation reachability.
Guide can still return 3 on a budget hold. Input errors, failed or stale reports
and existing output directories exit 2. Replay generated PBT plans as fixed plans first.

- Keep the fresh directory private. It contains the supplied run including observations,
  a short review and analysis.json (xiryu-adequacy/v1). Check scope, settings and
  input hashes. The report cannot establish executable identity or prior detections.
- Count only complete singleton states. Each order uses the starting state and two
  adjacent applied actions. Reset, rejection or ambiguity breaks adjacency.
  Rejections are recorded separately. At most 16 gap examples per graph metric
  are shown, plus missing input actions. No example does not imply completeness.
- The full denominator requires an exhaustive graph for up to 1,024 state assignments
  and 16 input actions. Environment actions, budget exhaustion, no initial state or
  larger models give unknown denominators. A missing or zero denominator gives a
  null rate. The analysis neither proves the model nor evaluates mutation detection.

### Budgeted test guidance

Use `test plan guide` to tell the user's AI which DSFL inputs need attention. The AI
chooses API bindings, arguments, prerequisites and candidate sequences. The CLI never
calls a model or runs a driver. Start with a fixed plan and a total step limit.
Supply a trusted successful conformance report for the exact plan to distinguish
inputs never attempted from inputs only rejected. Without a report, `targets`
only lists input names absent from the plan. Non-input actions are separate.

```sh
(
set -e
x=xiryu-forge-rs/target/release/xiryu
base=examples/conformance/payment/plan.json
spec=examples/api/payment_v2_design.dsl
obs=examples/api/payment_diff_obs.toml
w=$(mktemp -d)
"$x" test plan guide --domain workflow --max-steps 12 "$base" "$spec" "$obs"
cat > "$w/probes.json" <<'JSON'
{"schema":"xiryu-test-plan/v1","domain":"workflow","cases":[
  {"id":"risk","purpose":"strict_probe","steps":[{"action":"submit_payment"},{"action":"dispatch_async_checks"},{"action":"pass_fraud_check"}]},
  {"id":"webhook","purpose":"strict_probe","steps":[{"action":"submit_payment"},{"action":"dispatch_async_checks"},{"action":"receive_auth_webhook"}]}
]}
JSON
rc=0
"$x" test plan guide --domain workflow --max-steps 12 "$base" "$spec" "$obs" \
  --probes "$w/probes.json" --out "$w/next.json" || rc=$?
test "$rc" = 3
"$x" conformance --domain workflow "$spec" "$obs" --plan "$w/next.json" \
  --cmd "python3 -B examples/conformance/payment/payment.py" --check-properties --json > "$w/run.json"
"$x" test plan guide --domain workflow --max-steps 15 "$w/next.json" "$spec" "$obs" --report "$w/run.json"
)
```

Expect five targets and three steps free (0), then `hold` with `written: true`
and only risk selected (3). Replay conforms (0). The final call (0) shows four
unattempted inputs and no inputs only rejected. The increased limit illustrates
a separate planning round. Use the approved budget in practice.

- Supply a separate pool of nonempty strict probes with fresh IDs, no requirement
  labels or requirement digest. Keep the original cases in order. The CLI appends
  whole probes by most additional target names per step, breaking ties by more
  names then file order. It preserves property checks from the original plan,
  supplied execution settings and pool. This greedy choice may be suboptimal.
- The budget counts planned steps, excluding resets, setup, time and other runs.
  A negative remaining count reports an over-budget original. Exit 3 holds when
  the original exceeds the limit or targets remain with no capacity or no fitting
  proposal. A partial output may exist. Read `written` before replaying a fresh
  path. Exit 0 permits review, including when requesting suggestions. Exit 2
  indicates bad input or write failure.
- `untargeted` lists names still missing from the selection. A selected name
  can still be rejected. Check the new report, driver inputs, prior mutation
  detections and independent regressions before adopting anything. This does
  not check unmodeled APIs or establish state or argument coverage.

### Retain test cases

Before replacing a plan for the same model and observation, compare its cases.
Run from a checkout. The example deliberately removes a payment case.

```sh
(
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment/plan.json
w=$(mktemp -d)
python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); p["cases"].pop(); print(json.dumps(p))' "$p" > "$w/revised.json"
rc=0
"$x" test plan compare --domain workflow "$p" "$w/revised.json" \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml --retain "$w/merged.json" || rc=$?
test "$rc" = 3 || exit 1

"$x" conformance --domain workflow examples/api/payment_v2_design.dsl \
  examples/api/payment_diff_obs.toml --plan "$w/merged.json" \
  --cmd "python3 -B examples/conformance/payment/payment.py" --check-properties
)
```

Expect `hold` (exit 3), lost `reject_third_retry`, then CONFORMS (0, two episodes).
The comparison is static. It counts exact cases including purpose, required state,
requirement and ordered steps, ignoring IDs and order between reset episodes.
A missing case or disabled plan property checks triggers hold. Extra cases do not
cancel losses. Exit 0 means review only. Exit 2 indicates invalid inputs or write
failure. Input digests are checked when supplied. Use the same driver and environment.
Optional `--retain FILE` requires matching requirement digests and a fresh path.
It appends lost cases to the proposal, prefixes conflicting IDs with `retained/`,
and retains property checks. The original verdict still applies to the proposal.
Review the increased execution budget and replay against the implementation.

### Review history

Run the proposal feedback example first. With the same shell variables, repeat the
candidate as a control, then read selected evidence without executing the driver.

```sh
"$x" test source --structure --domain protocol --source "$p/app/buffer.py" \
  --driver "$p/app/buffer.py" --probe-python python3 --watch-sequence data \
  --req "$p/required.txt" --project "$p/app" --function put \
  --candidate "$p/count" --previous "$w/report" --propose "$w/next" "$p/model.dsl" "$p/obs.toml"
"$x" test source --read-review "$w/next" --focus history --chars 600
"$x" test source --read-review "$w/next" --focus mutation/m1 --chars 400
```

Use `"$x" test source --read-review "$w/next" --focus retention` (exit 0).
A hold keeps the reference across retries for unconfirmed proposals, missing fixed
cases, removed requirement lines or lost or no longer comparable prior detections.
Round 0 denotes the original. Older histories start from the last candidate if
reviewable, otherwise the original. Only the last plan is recoverable from old output.
Check structure separately. A review status permits human review only.

Expect exit 3, round 2, unchanged detections, preserved protocol checks and strict
structure FAIL. Reads exit 0 or 2 on error. Default focus is summary, default budget
1200 Unicode characters. Resume at the printed `--offset` or select `alternative`,
`drafts`, `operation/SYMBOL`, `candidate/candidate-1` or `trace/0`. Excerpts may split JSON.

1. Start with summary and request only relevant evidence. Identify a contract assumption,
   its source and a distinguishing trace. Separate implementation bugs from missing
   observations or missing obligations. Ask for business intent if evidence is ambiguous.
2. Keep original inputs fixed. Write the next candidate separately, retaining intended
   prior additions. Supply the preceding review directory and a fresh output path.
   The history checks hashes of the original model, observations, requirements, source,
   driver and combined plan, plus interpreter argument, watch and function. Keep dependencies
   and actual runtime fixed yourself. Start a new history after a baseline change.
3. Inspect `alternative.preservation` and `history`. Changed or unchecked original contracts
   get no candidate score. Compare lost and added kills on shared valid edits only.
   Review exclusions, rewritten requirements and structure independently. Stop and correct
   regressions before tuning for survivors. Stop when the same evidence repeats, the budget
   is exhausted or the next change requires a product decision.
4. Freeze the choice before exposing holdouts. Use new independent data for subsequent
   proposals. Compare unit, initial, mechanical, semantic and unit plus semantic arms.
   See the [SortedList evaluation](../../../research/review-loop/README.md).

Preservation checks compare literal invariant/never statements, old map entries and
reachable public state values and enabledness under original actions. They require
deterministic input protocols with one start, up to 1024 assignments per model and
1024 reachable pairs. A switch from induction to BMC or a shorter BMC bound leaves the alternative unconfirmed even if both checks print VERIFIED. This conservative screen may flag equivalent rewrites. It does
not certify the intended effects of new actions, real-world intent, or every earlier proposal.

### Driver review

When an API or a boundary is missing, the user's agent designs the test. First inspect
`operation/SYMBOL` and `trace/INDEX`. Check `observed_via` for indirect calls even
when the named action is missing. Check `input_gaps` for sampled pre-states that lack
an empty input or reversed slice. Read the contract before choosing a relevant
precondition, argument combination, expected result and observable side effects.
Record deliberate exclusions. An implementation or a survivor can suggest a hypothesis.
Neither authorizes silently redefining the requirement.

Keep the baseline unchanged. Write a separate driver and proposal. Review both before
running trusted code in a disposable project. With a built checkout run the following.

```sh
w=$(mktemp -d)
x=xiryu-forge-rs/target/release/xiryu
p=research/driver-review
"$x" test source --domain protocol --structure --probe-python python3 \
  --source "$p/app/service.py" --driver "$p/app/base.py" --watch-sequence items \
  --req "$p/required.txt" --candidate "$p/proposal" --candidate-driver "$p/app/expanded.py" \
  --project "$p/app" --function extend --unit unit.py --propose "$w/review" \
  "$p/model.dsl" "$p/obs.toml"
"$x" test source --read-review "$w/review" --focus driver_check
"$x" test source --read-review "$w/review" --focus sources
"$x" test source --read-review "$w/review" --focus unit
```

Expect exit 3, 13 shared cases matched, CONFORMS and strict structure FAIL. Reads exit 0.
The example detects m1 in addition to the unit test's m2. These are two teaching edits.
See the [separate OSS evaluation](../../../research/review-loop/add/README.md).

- For every new action bind its API in [sources.toml](../../../research/driver-review/proposal/sources.toml).
  Exercise it in fixed cases. Optional `[inputs.ACTION]` maps parameter names to
  classes such as `empty`, `length=2`, `negative` or `start > stop`. All listed classes must
  match one call at that step. `[requirements.NAME]` records kind and reference.
  Kinds are user, spec, test, implementation, mutation or hypothesis (default).
  All except hypothesis need a reference. All references remain unverified.
- Compare the original plan, probes and PBT on both drivers. Review order and inputs
  of calls in the named Python file, action outcomes, old snapshot fields and the
  watched sequence. After new actions the model checker for preservation compares
  old operations from the projected state. Changed or unchecked evidence blocks
  a candidate score. This does not prove the driver honest. Unsupported values,
  other threads, unobserved effects and untested paths can hide changes.
- Use the optional project-relative `--unit` Python reporter from the mutation workflow.
  Check additional, shared, unit_only, missed and excluded edits. An empty denominator
  means no score. Keep the original driver and unit reporter fixed across `--previous`
  runs. Recheck any changes in the candidate driver and source declarations.
  Freeze proposals before a new evaluation. Never use a held-out failure as tuning data
  and then count the same failure as independent evidence.

### Surviving edits

Use this when a trusted Python project has surviving implementation edits.
Check `xiryu test source --help` for `--explain-survivors`. If missing, use the
native binary in the checkout with this guide. Compare an installed skill via
`diff -qr skills/xiryu ~/.agents/skills/xiryu`. Run from the checkout root.
The option runs additional copies of the drivers and unit reporter **after scoring**.
It saves source and condition excerpts. Use disposable inputs, inspect local
evidence for sensitive content before sharing and do not send the whole report by default.

```sh
w=$(mktemp -d)
x=xiryu-forge-rs/target/release/xiryu
p=research/driver-review
"$x" test source --domain protocol --structure --probe-python python3 \
  --source "$p/app/service.py" --driver "$p/app/base.py" --watch-sequence items \
  --req "$p/required.txt" \
  --project "$p/app" --function extend --unit unit.py --explain-survivors --propose "$w/review" \
  "$p/model.dsl" "$p/obs.toml"
"$x" test source --read-review "$w/review" --focus priorities
"$x" test source --read-review "$w/review" --focus survivor/m1
"$x" test source --read-review "$w/review" --focus conditions/m1
```

Expect exit 3, m1 surviving both suites and m2 detected by both. Reads exit 0,
or 2 for missing evidence. Use `--chars` and `--offset` to page through longer
results. Do not count any diagnostic observation as a kill.

1. Start with `priorities`. It lists comparable survivors in the alternative
   (baseline when unavailable), shared misses first. Inspect `mutation/ID`
   for scores and exclusions. Use `history` for recurring IDs and reasons.
2. Read `survivor/ID` and `code/ID`. An unobserved expression suggests checking
   the caller and precondition. An unchanged comparison suggests varying the boundary.
   A changed comparison with no visible difference suggests masking or a missing
   continuation. Check whether the first change is in the driver or its snapshot.
   If output differs, check the projection, expected outcome and assertions.
3. Follow `links/ID`, `api/SYMBOL`, `action/NAME` and `requirement/NAME`.
   Distinguish an observed step from a failure path. A path can contain actions
   that did not evaluate the expression. Use `operation/SYMBOL` for static
   findings, `conditions/ID` for executed reporter or test condition lines and
   `evidence/ID` for the full explanation. An executed if or assert line
   does not establish that the test checks this mutation.
4. Only Boolean or integer comparison results or edited literal operands
   are compared. Infection here is an expression difference, not proof of
   a persistent state change. Propagation compares raw snapshot fields, outcomes
   and the optional sequence. Unit propagation and child interpreter hits are
   unknown. Replays can fail or be unstable. Never treat unknown as success.
   See the [SortedList range experiment](../../../research/review-loop/index/README.md).

## Reviewing adequacy

Use a built checkout and disposable, trusted targets. Commands execute local code and drivers. A copied directory does not isolate external effects. Start with one baseline and keep the candidate separate.

```sh
x=xiryu-forge-rs/target/release/xiryu
f=research/driver-review
a=$f/app
w=$(mktemp -d)
"$x" test source --structure --domain protocol --probe-python python3 \
  --source "$a/service.py" --driver "$a/base.py" --watch-sequence items \
  --req "$f/required.txt" --candidate "$f/proposal" --candidate-driver "$a/expanded.py" \
  --project "$a" --function extend --unit unit.py --verify-target --explain-survivors \
  --max-rounds 2 --propose "$w/review" "$f/model.dsl" "$f/obs.toml"
"$x" test source --read-review "$w/review" --focus decision
"$x" test source --read-review "$w/review" --focus gaps
```

Expect 3 for source review and 0 for each lookup. The structural audit fails while the candidate conforms on the sample. The candidate detects both edits, one more than the unit reporter. Adoption remains on hold. Check the implementation-derived requirement with the user. Inspect `--focus gap/ID` for hypotheses and separate experiments, then follow its `focus` reference. Static comparison sites report below/equal/above at function entry for integer or built-in length arguments. Branch execution remains unchecked. A snapshot-only expression hit does not show driver reach. Read `survivor/ID` for expression changes and observed propagation. Neither establishes a persistent state change.

Use the same arguments and `--previous "$w/review"` with a fresh output directory to compare. Set the same positive round limit throughout a budgeted series. Check `decision` separately from mechanical `retention`. A budgeted hold keeps the prior protected reference. A repeated unchanged observation or the last round requests a stop. Further rounds beyond the limit fail with exit 2. Missing gap IDs can reflect changed instrumentation. Confirm changed models, properties and sources manually. Begin a new baseline only for an approved contract. No automatic acceptance occurs.

For `test mutate --verify-target` use the existing payment commands. Python records execution of the isolated module and checks the file digest each scored replay. Child-only imports are unconfirmed. Rust records the directly launched Cargo binary hash and checks the source and binary around replay. A separate Rust unit command cannot use this option. Target identity does not demonstrate that an expression ran. Fresh original copies run before and after. Failed controls invalidate comparison.

For serial Plan analysis, optionally add `--bindings FILE` to `guide --report FILE --analysis-out DIR`. In a trusted Python adapter instantiate `scripts.plan_bindings.Bindings(plan_sha256)`, call `reset(case_id)` for every case, `create(1, "A", issued_id)` after creation and `use(2, "A", supplied_id)` on use. Write its `document` as JSON separately. Use the Plan digest from the matching run and one-based action positions. Only declared uses are checked. Keep concrete IDs local, supply simple aliases and clear all live resources on reset. Missing observations cannot establish identity. Unbound or mismatched references hold the analysis. The sidecar is driver testimony. No SDK handshake changes.

Given a successful serial report and an independent pool of fresh strict probes, add `--strategy adequacy` to the budgeted guide invocation. Use repeated `--require-case ID` for mandatory probes. Marginal gains per step are ranked by required cases, separately reproduced detections, disabled inputs, ordered pairs, transitions and actions. Shorter cases then file order break ties. The default stops once every input is planned. `adequacy` spends the remaining steps on unseen pairs and transitions. In a [replay of two known SortedSet fixes](../../../research/plan-retention/README.md) both detected about the same at equal step counts, so choose it to use a larger budget, not for better picks. Uncertain paths stop prediction. Inspect `reasons`, `cost` and `written`. Check proposed arguments separately. Model predictions require replay. To measure detections supply `--cmd ORIGINAL --variant NAME COMMAND` with one or more trusted, already prepared variants. Use identical builds and independent resets. These external commands do not establish build provenance.

To try removing a case use `test plan reduce --domain DOMAIN --exploratory ID --cmd ORIGINAL --variant NAME COMMAND --out NEW PLAN SPEC OBS`. Repeat `--exploratory` as needed. Only unlabeled strict probes qualify. The trial budget counts case deletions. Replays check properties and repeat the original and variants twice, comparing the first failure per variant including case and step. Exit 0 writes a review proposal, 3 keeps the original, 2 indicates invalid inputs or failed controls. Recheck with `compare`, which continues to hold deletions. Additional failures after the first, new defects and other schedules remain unchecked.

Run `python3 -B research/execution-conditions/run.py` for controlled time, restart, delivery and concurrent counter examples. Exit 0 means the experiment ran. Read individual outcomes including deliberate violations. Run `python3 -B research/independent/summary.py` to check saved historical comparisons. These opened examples are for regression only.

### Unit call gaps

Use a disposable Python project when you need to identify inputs that the unit reporter did not exercise in a sample. Only run trusted code. Copying files does not isolate external effects. Start with the original and ask the user's AI to justify a candidate from the public contract. Add the candidate options below only when it is ready.

```sh
x=xiryu-forge-rs/target/release/xiryu
f=research/unit-gaps
a=$f/app
w=$(mktemp -d)
"$x" test source --structure --domain protocol --probe-python python3 \
  --source "$a/service.py" --driver "$a/base.py" --req "$f/required.txt" \
  --project "$a" --unit unit.py --unit-gaps --propose "$w/review" \
  --candidate "$f/proposal" --candidate-driver "$a/expanded.py" "$f/model.dsl" "$f/obs.toml"
"$x" test source --read-review "$w/review" --focus unit-gaps --chars 4000
"$x" test source --read-review "$w/review" --focus driver_check
"$x" test source --read-review "$w/review" --focus decision
```

Expect exit 3 for the review and 0 for each lookup. The reporter exercises positive limits. The candidate exercises negative and zero limits and conforms on this sample. Its strict structure check reports FAIL because the operations overwrite the last outcome and do not commute. The decision holds for human confirmation. Without `--function` no mutation scores are produced. With it, sampling runs separately from scoring. Use the same sampling options across rounds.

- The reporter must print `{"status":"pass"}` and exit 0 on the original. Two plain and two profiled runs use fresh copies. The profiled calls must agree. Missing in-process calls or an unsuccessful sample yield `unknown`. Inspect the reason before continuing.
- `unit-gaps` shows sampled argument classes, threshold positions, and adjacent calls. The reporter counts pairs from the same caller frame. Plans count pairs within a case, excluding reset and snapshot. Examples identify the first observed case and step per arm. Empty examples are hypotheses. Check reachability, legality and existing assertions separately. Child processes, other threads, generators, aliases, hidden state and unmeasured types can distort or escape sampling.
- For newly bound actions, optional `[observations.ACTION]` in [sources.toml](../../../research/unit-gaps/proposal/sources.toml) associates return, rejection, consumption, mutation of arguments and state with distinct top-level snapshot keys mapped directly in obs.toml. Use one bound API call at that step. Check `driver_check.observations` for changes relative to the previous snapshot. The adapter supplies the meaning of each field. A constant or incorrectly measured field can conceal a defect.
- An optional `exception` names the expected exception by class name. The trace must see it propagate from the bound API into step, and the mapped rejection flag must be true. Catch only the expected class for that action. Represent this modeled operation as applied, with rejection in the state. Leave unexpected exceptions as execution failures. Keep incidental error wording and internal implementation details out of the contract. Review new observations and single-field warnings even if replay succeeds.

### Triage independent PBT runs

Use this native command when a single early failure may hide other violations.
Run trusted drivers in a disposable environment. Each seed starts a new process.
External state still needs explicit cleanup by the driver.

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
d="python3 -B examples/conformance/payment/payment.py"
w=$(mktemp -d)
"$x" test triage --domain workflow "$s" "$o" --cmd "$d 1" --out "$w/triage" --runs 4 --seed 7 --episodes 12 --depth 12
# Expect exit 1. Replay the first reduced Plan on the repaired implementation.
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --plan "$w/triage/seed-7/regression.json"
```

Expect four runs and three reproduced signatures for this one retry limit change,
then CONFORMS (0). Read `findings.json` in the new output directory. Each run links
its ordinary PBT report. Each finding links the shortest retained Plan among runs
with the same failure key (reason, action, observation, sampled prior belief and,
when applicable, forbidden conditions and state). The reducer checks the retained
sequence twice. This establishes a repeatable discrepancy under those observations.
Review the model, projection and driver before attributing an implementation defect.

Seeds start at 0 by default. Each uses coverage guidance, one episode, depth 8
and a separate 30-replay shrink budget by default. Use `--pbt-strategy random`
for ordinary sampling. Each run still stops on its first violation. A common
prefix may hide later defects across all seeds. Shrinking can stop before a
minimal sequence is found. A disabled budget (0), failed confirmation or
IMPLEMENTATION_ERROR produces no confirmed finding and still retains the verdict.

Exit 0 means all samples conform, 1 includes any violation and 3 means incomplete
without violations. Invalid traces stop the campaign with 5. Execution errors
stop with 2 and may leave partial per-seed files without a final index.
Use the original suite for adoption and coverage decisions. Keep discoveries
on the current target separate from detection of later regressions.

### Guide PBT from unit gaps

Run the [unit call gaps example](#unit-call-gaps) first. In the same shell,
use its alternative model, projection and driver. The review can remain on hold.

```sh
r=$w/review/alternative
d="python3 -B scripts/source_review/witness.py $r/rule.json $a/expanded.py"
"$x" test triage --domain protocol "$r/model.dsl" "$r/obs.toml" --cmd "$d" \
  --out "$w/guided" --runs 2 --depth 4 --unit-review "$w/review" --arm alternative
"$x" test triage --domain protocol "$r/model.dsl" "$r/obs.toml" --cmd "$d" \
  --out "$w/control" --runs 2 --depth 4
```

Expect exit 0 for both. The guided run requests the successor twice across the
two seeds. The flags select the sampled review arm (default `baseline`). Regenerate
older reviews if they lack guidance. Unknown samples, missing links, mismatched
model inputs and `--pbt-strategy random` with unit guidance give exit 2.
Check the driver and source revision yourself. A model input match does not
identify the implementation. The command always runs the supplied `--cmd`.

- In `--focus unit-gaps`, a function or method with an API gap and no examples
  was absent from both samples. It may be private or unreachable. Ask the user's
  AI to justify the public API, arguments and observables. Only sampled links
  enter guidance. Adjacent source calls within one step can suggest that action.
  Only consecutive steps in the same case can suggest an action pair.
- At a single known model state, a seeded coin flip reserves half the probability
  for ordinary coverage. Otherwise prefer an enabled successor after its applied
  predecessor, then untried linked actions and pair starts. Ordinary coverage
  resumes after these priorities. Ambiguous states keep the belief-aware sampler.
  A short budget can miss other paths and rejection checks. Compare with the
  control using identical seeds, depth, episodes and replay limits.
- Read `findings.json` and each seed's `report.json` under `coverage.guidance.unit`.
  Request counts measure selection, not observed source calls. `untried_state_actions`
  counts enabled direct hints left unrequested at visited singleton decision
  states, excluding pair-only hints. Up to three state examples help plan another
  probe. These counts do not measure all reachable states or assertion coverage.

### Read findings with a review

After [guided and control runs](#guide-pbt-from-unit-gaps), inspect the saved
evidence without executing either driver or updating the review.

```sh
"$x" test source --read-review "$w/review" --triage "$w/guided" --focus findings
"$x" test source --read-review "$w/review" --triage "$w/control" --focus findings
```

Both lookups exit 0. Expect `decision=hold`, `exit_code=0` for each campaign and
`reproduced=0`. These fields refer to different checks. A clean sample leaves
the proposal on hold. Check completed versus requested runs, unresolved results
and the linked report for untried state examples. Mutation counts, if present,
belong to the saved review arm.

For a listed ID use the same command with `--focus finding/F1`. Read the reduced
Plan relative to the triage directory. Compare its observations with the contract
and replay on both implementations. Follow a related ID via
`test source --read-review DIR --focus gap/ID` without `--triage`. Shared actions
suggest related questions. They do not establish the cause of a discrepancy.
Use `--chars` and `--offset` for longer responses.

Guided lookups match the saved arm, guidance and combined Plan inputs. Other runs
require a unique input match. Missing evidence, ambiguous matches and unavailable
IDs exit 2. Matching inputs cannot authenticate artifacts or establish that the
driver or implementation revision is unchanged. Keep the original reports.
