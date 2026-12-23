# Serial verdict attribution experiment

Freeze before changing the tests. Base 4e6dfc4. The known defect is a rejected
enabled probe followed by an undriven input in that same case. Run-level
NEVER_APPLIED must be visible on the contributing case. Preserve incomplete
witnesses and controls where the action succeeds elsewhere.

Compare on the repaired source, one edit at a time in disposable checkouts.
U is the existing test_sdk_contract module plus PlanTest.test_incomplete_witness_does_not_mask_probe_failure
(the relevant direct integration tests, not the entire unit suite).
D0 is SelfConformance.test_payment. D1 keeps D0 and adds a declarative check
for per-case attribution in a mixed plan. Compare U, D0, D1 and both unions.
Do not count newly added direct regression tests in U.

Development edits, made in xiryu-forge/conformance.py at the time:
- D1a omit recording enabled probes
- D1b stop on incomplete
- D1c revert attribution to passing cases only

Reserve the following existing sites for evaluation after freezing the fix and tests:
- H1 drop the zero-applied constraint in the Plan never list
- H2 remove the probe qualification from enabled action recording
- H3 change the reported exit of a plan violation from 1 to 3
- H4 replace the undriven environment reason in _planned_case with PATH_NOT_REACHED

Use the original and restored controls, two repetitions per edit. Count reproducible
assertion failures attributable to a changed verdict or observation. Exclude errors,
timeouts, skips and unstable results, retain unresolved survivors. Report by ID.
These are prospectively separated hand-selected edits, known to the author.
No blind estimate of future defects. Record the pre-existing defect separately.

The driver has since moved to Rust, so compare.py makes the counterparts of these edits in
`xiryu-forge-rs/src/conformance/` and rebuilds the CLI for each. The results below are those of the
Python driver. The Rust counterparts gave the same table when they replaced them.

## Observed results

Protocol bed551a, implementation and tests df7b2a9, Linux x86_64, Python 3.13.5.
From a built checkout run `python3 -B selftest/conformance/compare.py > /tmp/serial.jsonl`.
The script copies the sources and release binaries, uses fresh processes,
and writes the case outcomes and failure text. Exit 0 checks controls and repeat
statuses. Inspect the actual assertions before scoring. H3 includes an SDK
ValueError on both runs. Exclude that edit from the common primary denominator
even though direct assertions also detected it. No skips or unstable outcomes.

| Edit | U | D0 | D1 including D0 | Extra existing test |
|---|---|---|---|---|
| D1a | caught | missed | caught | missed |
| D1b | caught | missed | caught | missed |
| D1c | missed | missed | caught | missed |
| H1 | caught | caught | caught | caught |
| H2 | caught | missed | caught | missed |
| H3 | error and assertion | caught | caught | caught |
| H4 | missed | missed | caught | caught |

- Development U 2/3, D0 0/3, D1 3/3. The union rose from 2/3 to 3/3 (D1c).
- Reserved U 2/3, D0 1/3, D1 3/3. The union rose from 2/3 to 3/3 (H4).
  Neither group lost a detection. Counting the independent assertion on H3
  instead would give 3/4 to 4/4 on reserved edits.
- Sensitivity check after scoring. The existing PlanTest.test_properties_and_undriven
  also catches H4. Including it in U gives 3/3 both before and after on reserved
  edits, **zero incremental detections**. The script includes this extra column
  for reproduction. The registered statuses matched in both runs.
- The new workflow and the new inputs were introduced together. No isolated
  effect of specification text, whole-suite score or unknown-defect rate follows.
  No coverage instrumentation, concurrent schedules or randomized PBT were used.

On the unmodified base, a probe submits payment, dispatches checks, gets an
enabled retry rejected and cannot drive the subsequent fraud check. The CLI
returned NEVER_APPLIED (1) but the row said INCOMPLETE. The SDK raised
`missing case failure`. Replaying the new workflow against that version failed.
On the repair the contributing row reports the violation, the unrelated witness
and environment case retain their own reasons, and the SDK exposes the failing
case. With a successful retry the run remains INCOMPLETE (3). The SDK regression
uses the single probe alone and is outside the measured U. D1c simulates the
known miss and is development evidence only.

## Scope of the self-review

Run `python3 -B tests/run_tests.py -p 'test_selftest*.py'` and the
[SDK matrix](../README.md#real-sdk-runners). For each workflow run
`xiryu structure --strict --domain workflow FILE` and
`xiryu meta --domain workflow --strict --verify-mutants-tv --check-properties FILE`.
Use compiler/retries.dsl and each requirements.dsl under selftest.
The base suite ran 26 tests and the candidate 27. The seven Linux SDK runners
replayed all nine scenarios each after adding environment, projection, version
and timeout to the SDK workflow. Five runners also exercised filters.

| Area | Evidence and remaining boundary |
|---|---|
| Compiler | The finite table checks 48 source/action pairs. All three guard weakenings were caught. No general compiler proof. |
| Conformance | The original payment model checked stopping and resets. The new attribution workflow covers the mixed verdict above. |
| Mutation | Selection, retention and uncertain comparisons are checked on the payment and observation fixtures. |
| Feedback | Reference rechecks, publication, independent ranking and overlap use recorded calls and fixed controls. |
| Refinement | Negative maps and steps are tested directly. The forbidden blocked state is deliberately unreachable. |
| Verdict | Command-specific statuses, exit codes and absent reports are checked on fixed cases. |
| SDK | Scenario-level replay checks results and launch counts. Cache read timing remains unobserved. |
| Pipeline | Proof acceptance and rejection are tested on a bounded fixture. Concurrent schedules remain open. |

All nine models verified. Strict structure returned FAIL (1) on every model.
Finite scenarios end at states with no next action. Alternative inputs also
conflict in all except refinement. No individual action showed nondeterminism.
These are finite test contracts, with no claim of continuous progress. Keep the
diagnostics. With property checks enabled meta returned 0 except on refinement
(unreachable blocked, no checks executed, exit 1). Only the compiler generated
weakening mutants. Without property checks the other models report no mutants
(exit 1). Property strengthening alone cannot demonstrate mutation detection.
