# Test xiryu with its own DSFL

Start at the repository root with Python 3.11+, Rust and CaDiCaL on PATH.
Use a checkout with its own binaries. The test drivers operate on disposable fixtures.

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
python3 -B tests/test_selftest.py
python3 -B tests/run_tests.py -p 'test_selftest*.py' -v
```

The first Python command runs the PR smoke case. The second includes the remaining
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
- **Evidence.** For [one bounded check](pipeline/ok.xry), wrappers forward solver and
  kernel calls, log protocol negotiation and pair each proof check with its completion.
  The two acceptances may arrive in either order. Parsing and final status are inferred
  from the CLI and evidence. The test checks both acceptances before recognizing success.
  It also exercises a SAT witness, malformed input, a stale kernel protocol and an empty
  certificate passed to the real kernel. A solver may already have started other work
  when a certificate fails. The failure must prevent VERIFIED.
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
The SDK workflow additionally checks normal, one_retry, coverage, malformed and absent.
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
