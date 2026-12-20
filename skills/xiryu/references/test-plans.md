# Serial implementation test plans

Use a fixed plan to reach a specific boundary repeatedly across languages. Use random
`conformance` separately to explore other sequences. Run from a built checkout with
Python 3.11+, CaDiCaL, kernel and Forge. The delegated driver needs this checkout.
Use an isolated disposable target. Each case resets the fixture and can perform writes.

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

## Generate, replay and reduce

Keep the business requirements independent of the design. Use fresh output paths.
Continue with the variables above.

```sh
work=$(mktemp -d)
python3 -B scripts/dsfl_plan.py generate --domain workflow \
  --req examples/api/payment_v2_capabilities.txt --boundaries retry_gateway_timeout \
  "$s" "$o" > "$work/plan.json" || exit $?
"$x" conformance --domain workflow "$s" "$o" --plan "$work/plan.json" \
  --cmd "python3 -B $p/payment.py" --check-properties
"$x" conformance --domain workflow "$s" "$o" --plan "$work/plan.json" \
  --cmd "python3 -B $p/payment.py 1" --check-properties --json-out "$work/failure.json" || test "$?" = 1
python3 -B scripts/dsfl_plan.py extract "$work/failure.json" > "$work/replay.json"
python3 -B scripts/dsfl_plan.py minimize "$work/failure.json" "$s" "$o" \
  --cmd "python3 -B $p/payment.py 1" --budget 30 > "$work/short.json"
"$x" conformance --domain workflow "$s" "$o" --plan "$work/short.json" --cmd "python3 -B $p/payment.py"
```

The generator invokes native `capability --test-paths --json`. A model failure preserves
the native exit and diagnostic on stderr and emits no plan. A successful payment run
covers one witness, eight conditional obligations and 23 boundary cases (175 requests).
Reducing the implementation limit alone fails the obligation at retry count 1.
Reducing both limits in the design and implementation still fails the independent
model requirements. Always inspect that verdict before testing the implementation.

Extract and minimize operate on single-episode violations. They preserve the property
setting and input digests. Minimize verifies the original twice and tries deleting
one prefix action at a time. It accepts only repeated matches of reason, last action,
observed state and sampled pre-state. It can miss shorter cases, especially with
nondeterminism. The original report is retained. Budget counts new executions.
The repaired target above should pass the extracted and reduced plans (exit 0).

## Plan contract

`xiryu-test-plan/v1` contains a domain and an ordered nonempty array of cases with unique
IDs, purpose and nonempty steps. Each step has one public action name. See
[the hand-written plan](../../../examples/conformance/payment/plan.json).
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
| probe | Drive all requests under the ordinary conformance policy. |

Generated plans carry requirement names and a requirements file digest. The runner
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
Run-level NEVER_APPLIED still applies to ordinary probe runs.

| Exit | Interpretation |
|---|---|
| 0 | CONFORMS for driven observations only |
| 1 | CONFORMANCE_VIOLATED, including ENABLED_REJECTED or FORBID_REACHED |
| 2 | Invalid inputs, launch, protocol, timeout or resource error, no verdict |
| 3 | INCOMPLETE for missing environment control, ambiguous property or unreached target, or COVERAGE_INSUFFICIENT |
| 5 | INVALID_TRACE for an invalid projection |

The first violation stops execution. An incomplete case can be followed by another reset.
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

## Self-tests and mutation checks

Use these commands in a checkout after building the release kernels and Forge with
CaDiCaL available. Run from the repository root.

```sh
python3 -B tests/test_selftest.py
python3 -B tests/run_tests.py -p 'test_selftest*.py'
xiryu-forge-rs/target/release/xiryu meta --domain workflow --strict --verify-mutants-tv selftest/compiler/retries.dsl
```

The first two commands exit 0 when the checks pass. The outer payment test requires
both inner CONFORMS/0 and CONFORMANCE_VIOLATED/1 with the expected stopping point.
Inspect the failing test and inner diagnostics before attributing a failure to the model.
The last command checks guard weakening. Expect base VERIFIED and three caught mutants
(exit 0). A surviving mutant can reflect a redundant guard or missing requirements.
An inconclusive mutant gives no detection evidence. The finite table also checks a
stricter retry limit and a lost update, which guard deletion alone cannot cover.

These are selected model and implementation checks. Shared parsing and finite observations
limit independence. For the separate real-runner checks use
`python3 -B selftest/sdk/matrix.py pytest` with pytest installed, or another runner
from the checkout's `selftest/README.md`. An unavailable tool is an error.
