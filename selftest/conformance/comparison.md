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

Development edits in xiryu-forge/conformance.py:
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
