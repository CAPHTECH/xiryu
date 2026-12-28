# Test runner SDKs

Run the same [payment plan](../examples/conformance/payment/plan.json) from six
languages. The runner discovers two cases. The first selected test starts a single
`xiryu conformance` process for the plan. The CLI resets the service before each
case, drives the operations and checks the observed state. SDKs only connect the
application and report the result.

For an optional [source review](../skills/xiryu/references/test-plans.md#source-review)
in any of the six languages, use the checkout script before running the driver.
Its parser dependencies are separate from each SDK.

## Quick start

Use a built checkout with Python 3.11+, Rust and CaDiCaL on PATH. Start in the
repository root. Install only the runner you want. The examples use POSIX shells.

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
python3 -m venv sdk/python/.venv
sdk/python/.venv/bin/python -m pip install 'pytest>=8'
(cd sdk/python && .venv/bin/python -m pytest -v)
```

Expect two passes and exit 0. Try the same service with just one retry allowed.

```sh
(cd sdk/python && PAYMENT_LIMIT=1 .venv/bin/python -m pytest -v -rs)
```

Expect exit 1. The CLI reports a rejection on step 4 and stops before the next case.

```text
second_retry CONFORMANCE_VIOLATED ENABLED_REJECTED step=4 retry_gateway_timeout auth_retries=1
reject_third_retry NOT_RUN
```

## Replay a generated property test

After the [stateful payment example](../skills/xiryu/references/test-plans.md#stateful-property-testing),
run the four-step case with either retry limit from the repository root.

```sh
(cd sdk/python && XIRYU_SUITE="$w/bad/regression-suite.json" .venv/bin/python -m pytest -q)
(cd sdk/python && XIRYU_SUITE="$w/bad/regression-suite.json" PAYMENT_LIMIT=1 .venv/bin/python -m pytest -q)
```

Expect exit 0 then exit 1 with ENABLED_REJECTED at step 4. The same suite works
with other runners whose drivers implement these actions. Use `suite.json` for
the full sampled plan only if the driver supports all sampled actions.

## Packages

The SDK sources, test registration and executable targets live in this checkout.
There is no registry installation or publication step. These packages are outside
the two Rust workspaces. Run the following commands from the repository root.

| Runner | Setup and run | Connect your service |
|---|---|---|
| pytest | See quick start. A local dependency on `sdk/python` also provides `xiryu_testing`. | [Register a plan](python/test_payment.py) and [serve three callbacks](python/payment_driver.py). Use `-n0` with xdist. |
| Vitest and Jest | `(cd sdk/typescript && npm ci && npm test)` | [Async driver](typescript/driver.mjs), [suite](typescript/payment.cjs), [Vitest](typescript/payment.vitest.test.mjs), [Jest](typescript/payment.jest.test.cjs). Run `npm run build` before using the suite separately. Keep each suite in one file. |
| cargo test | `(cd sdk/rust && cargo test --locked)` | [Library](rust/xiryu-testing/src/lib.rs), [binary](rust/src/bin/payment.rs) and [integration test](rust/tests/payment.rs). The example's [build script](rust/build.rs) generates one native test per ID at compile time. The index prevents collisions after escaping. Keep the suite in one test binary. |
| Swift Testing | `(cd sdk/swift && swift build --product PaymentDriver && swift test)` | [Library](swift/Sources/XiryuTesting/Xiryu.swift), [actor and driver](swift/Sources/PaymentDriver/Payment.swift), [parameterized test](swift/Tests/PaymentTests/PaymentTests.swift), and [conformance/cancellation tests](swift/Tests/XiryuTestingTests/XiryuConformanceTests.swift). Build `PaymentDriver` before `swift test`; set `XIRYU_DRIVER` to override its path for Xcode or custom build directories. Run `swift test -v --filter XiryuTestingTests` to execute the isolated conformance and cancellation suite. Use a local Swift package dependency on a macOS/Linux host with `Foundation.Process`. |
| Kotlin / JUnit 5 | `(cd sdk/kotlin && gradle test)` | [JVM driver](kotlin/src/test/kotlin/PaymentDriver.kt) and [dynamic tests](kotlin/src/test/kotlin/PaymentTest.kt). Run with JDK 21 and Gradle 8.14.3. The Gradle test task supplies the classpath and always reruns because the CLI and plan live outside the build. |
| Go | `(cd sdk/go && go test -count=1 -v ./...)` | [Service](go/cmd/payment/main.go) and [subtests](go/payment_test.go). Keep one parent test. Disable Go's test result cache for external test inputs. |

The example drivers cover the named payment cases. Implement all operations in your
own plan. At reset return the initial state. On a step, finish the operation before
sampling its state. Return a business refusal only for a real rejection. Unexpected
errors must fail execution. Reserve stdout for the protocol, and write logs to stderr.
The example adapters drive input actions only. See the [protocol guide](../docs/conformance-driver.en.md)
for controlled environment actions or parallel drivers.

## Execution contract

- Use an isolated test service. A runner filter selects **reported tests**. As soon
  as a case runs, **the whole plan can perform writes**, including filtered-out
  cases. Set `whole_plan: true` explicitly to accept this. Run without filters to
  obtain the full suite verdict. For a different execution scope, supply a separate
  plan. Splitting a plan can change NEVER_APPLIED and coverage.
- [payment.json](contracts/payment.json) points to the spec, observation map and plan.
  Paths are relative to the configuration file. Set `XIRYU_SUITE` to an absolute
  path for another suite. Configure the driver as an argv list in the test, separate
  from plan data. Use absolute paths outside the sample layout.
- [bridge.py](bridge.py) requires only Python's standard library. `list` reads the
  configuration and IDs without starting the target. `run` invokes the checkout's
  release CLI. Set `XIRYU_BIN` to override the executable and `XIRYU_PYTHON` to
  select the interpreter for non-Python runners. The optional integer `timeout`
  bounds the entire CLI run in seconds (default 30). Set runner timeouts higher.
- The bridge maps `xiryu-conformance/v1` to case results by ID. It validates report
  version, order, case count and CLI exit. It displays only explicitly selected
  observed fields in `display`. Choose non-sensitive fields. To reproduce a
  failure use the [CLI replay instructions](../skills/xiryu/references/test-plans.md#generate-replay-and-reduce)
  with the same driver, setup and inputs.
- `check_properties` enables checks at reset and after steps. Setting
  `require_action_coverage` adds a separate `xiryu:action-coverage` assertion so
  missing coverage does not change passing business cases into failures.
  CLI exits 1, 2, 3 and 5 all prevent a successful unfiltered run. A runner's
  numeric failure code may differ. The CLI's report is authoritative for counts.
- NOT_RUN means no observation. pytest, Go and JUnit mark it skipped. The examples
  for other runners raise a diagnostic containing NOT_RUN so it cannot count as a
  pass. Do not count those diagnostics as additional implementation violations.
  A suite-level infrastructure error may appear in multiple runner results.
- A fresh test process starts a fresh run. Keep the same plan in one process.
  Cross-process sharding, automatic retries, in-device execution, concurrent
  conformance and standalone binary-only installations are outside this contract.

## Case identification, host boundary, and filtering

- **Reporting filters across all six languages:** `selftest/sdk/matrix.py`
  verifies individual case-ID filtering for pytest (`-k`), Vitest (`-t`),
  Jest (`-t`), cargo test, and Go (`-run`) while checking that the entire plan
  still executes once a case starts. Swift Testing and JUnit 5 are tested with
  the whole parameterized suite; individual case-ID filtering remains unverified
  on those two runners (see
  [`selftest/README.md`](../selftest/README.md#real-sdk-runners)). For `sdk/swift`,
  `swift test --filter PaymentTests` separates the payment suite from
  `XiryuTestingTests`.
- **Swift console vs. Xcode:** In SwiftPM console runs, `swift test -v` prints
  each parameterized `id` argument alongside its outcome. In Xcode, the Test
  Navigator and Test Report display the parameterized `id` arguments; build
  `PaymentDriver` on the host first and pass its executable path via `XIRYU_DRIVER`
  (or directly to `Plan`) when using Xcode or a custom build directory.
- **Host macOS vs. iOS / simulator / device boundary:** `Foundation.Process` is
  available on macOS (and Linux) hosts only. In-app execution on iOS simulators
  or physical devices is outside this SDK contract.
- **Swift runner lifecycle:** `ProcessBridgeRunner` uses `NSLock` (compatible
  with `.macOS(.v13)`), escalates cancellation from `SIGTERM` to `SIGKILL` after
  a 4-second grace period, and supports cooperative waiter cancellation.

## Check compatibility

The normal repository suite includes [stdlib contract checks](../tests/test_sdk_contract.py).
For the language matrix, install the selected toolchain and build the SDK as above.
Run the verifier with one name at a time. Use the Python environment containing pytest for pytest.

```sh
sdk/python/.venv/bin/python sdk/verify.py pytest
python3 sdk/verify.py vitest
python3 sdk/verify.py jest
python3 sdk/verify.py rust
python3 sdk/verify.py swift
python3 sdk/verify.py kotlin
python3 sdk/verify.py go
```

The [nine scenarios](contracts/scenarios.json) compare real CLI reports and runner
results for normal operation, a rejected retry, incomplete action coverage, missing
environment control and projection failure. A temporary executable simulates malformed
JSON, a mismatched version and timeout. Another test removes the executable.
The verifier checks invocation counts and returns 0 only for the expected results.
Pass scenario names after the runner name to select a subset.

Linux validation used Python 3.12/3.13, pytest 9, Node 26, Vitest 4, Jest 30, Rust 1.99,
Go 1.27, Swift 6.2.1, JDK 21, Gradle 8.14.3, Kotlin 2.2.21 and JUnit 5.13.4.

Observed macOS arm64 validation for the Swift Testing SDK ran via
[`.github/workflows/sdk-swift-macos.yml`](../.github/workflows/sdk-swift-macos.yml)
at commit `e30e288` (run `52390767618`, all 17 steps green):

- **Environment:** `macOS 26.7.3 (25G342)` (`arm64`),
  `Apple Swift version 6.3.3 (swiftlang-6.3.3.1.3 clang-2100.1.1.101)`,
  `Xcode 26.6 (Build version 17F113)`, `Testing Library Version: 1902`,
  `CaDiCaL 2.1.3`, `xiryu 0.14.1`.
- **Strict builds (zero errors):**
  `swift build --product PaymentDriver -Xswiftc -warnings-as-errors` (10.35s) and
  `swift build --build-tests -Xswiftc -warnings-as-errors` (11.12s).
- **`swift test -v --filter XiryuTestingTests`:** 10/10 passed in 0.441s
  (including actor isolation, async refusal vs. thrown error, waiter
  cancellation, inherited-stdout post-exit cancel in 0.083s, `SIGKILL`
  escalation in 0.290s, and real bridge cancellation in 0.441s).
- **`swift test -v --filter PaymentTests` (normal, limit 2):** `second_retry`
  and `reject_third_retry` passed (`2 test cases passed after 0.402 seconds`).
- **`PAYMENT_LIMIT=1 swift test -v --filter PaymentTests`:** failed non-zero with
  `Caught error: second_retry CONFORMANCE_VIOLATED ENABLED_REJECTED step=4 retry_gateway_timeout auth_retries=1`
  and `Caught error: reject_third_retry NOT_RUN`.
- **`XIRYU_DRIVER` wrapper override:** passed (marker verified,
  `2 test cases passed after 0.411 seconds`).
- **`python3 sdk/verify.py swift`:** 9/9 scenarios passed (`normal`,
  `one_retry`, `coverage`, `env`, `projection`, `malformed`, `version`,
  `absent`, `timeout`; 0 CLI launches for `absent`, 1 for the other 8).
- **`python3 -B selftest/sdk/matrix.py swift`:** 9/9 scenarios passed (replayed
  against `selftest/sdk/requirements.dsl`).

The final R4 head commit re-runs `.github/workflows/sdk-swift-macos.yml` in PR
CI. This matrix does not establish compatibility with other versions, Xcode IDE
GUI runs, iOS / simulator / real-device execution, Windows Swift, Android,
external registry publishing, or individual case-ID filtering for Swift Testing
and JUnit 5.
