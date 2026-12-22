# Review tests and requirements together

Use this for a software review, a passing suite with suspected gaps, or a request to
improve detection. Apply it to the affected behavior in the user's project or in
[xiryu self-tests](test-plans.md#self-tests-and-mutation-checks). For review only,
return evidence and proposed changes. For authorized fixes, iterate in separate
working files. Run trusted drivers on disposable targets with external effects isolated.

## Establish the baseline

1. Name the changed behavior, the independent source of its contract and a normal
   path that must still work. Include rejection, return values, state, writes and
   ordering where relevant. Mark unsupported expectations as hypotheses.
2. Locate the relevant DSFL, observations, driver, tests and Plan. Without a model,
   start with direct tests and [draft a model](recovery.md) if in scope. Without
   a driver, report model results separately and leave implementation replay open.
3. Run the affected unit tests and model check. Replay the original [Plan](test-plans.md#generate-replay-and-reduce)
   with conformance and save its report. Record revisions, reset conditions and
   bounds. Reproduce any failure before using this baseline for comparisons.

## Find the missing evidence

Map changed public operations to DSFL actions and driver bindings with
[test source --structure](test-plans.md#structural-review) where supported.
Check unmatched operations against the contract. A missing action, an absent
driver binding and an untried input require different fixes. Static matches
do not prove execution. Start with the cheapest relevant row. Gaps can coexist.

| Signal | Next check | What to propose |
|---|---|---|
| **Test gap**. A reachable action, order or rejection was never tried. | Use [test plan guide](test-plans.md#serial-plan-adequacy) with `--report FILE --analysis-out DIR`. Inspect path hints, rejected pairs and retries even if all applied transitions ran. | Keep existing cases. Supply legal arguments and bindings, then replay the missing sequence as a strict probe. |
| **Observation gap**. Different histories look identical despite a relevant effect. | Use [test source --structure](test-plans.md#structural-review) and [distinguish](distinguish.md). Check driver reach, responses, object identity and ordered side effects. | Capture the missing effect and rerun both histories. An unobserved write is unknown. |
| **Requirement gap**. A model change permits independently forbidden behavior. | Check structure and run declarative `meta --domain DOMAIN --strict --verify-mutants-tv --obs OBS --json-out REPORT SPEC`. Inspect survivors and their distinguishing inputs. Check redundancy, assumptions and search limits first. | Propose an independently justified property or abstraction. Replay the witness. A surviving weakening alone cannot establish a missing requirement. |
| **Implementation defect**. An observed result contradicts a confirmed contract. | Replay the smallest failing sequence from reset. Check the build, binding, adapter and expected effects at the first divergence. | Preserve the failing case, correct the implementation when authorized and check the normal path again. |

For longer sequences use [stateful PBT](test-plans.md#stateful-property-testing)
with recorded seeds and replay reduced failures. When measuring detection, use
[implementation mutations](test-plans.md#implementation-mutations) and
[test diagnose](test-plans.md#replay-and-diagnosis) where supported. Check that
the changed code ran. Keep implementation edits separate from model weakenings.
Reserve independent cases before tuning. Never count build errors, timeouts or
inconclusive results as detections.

## When requirements overlap

Record each rule's source, trigger, lifetime, owner (step, case or run), release
condition and visible consequences. Keep implementation choices separate. If
two rules can apply together, try this before adding a priority constraint.

1. Represent pending obligations explicitly. Check reachability with
   [compose](composition.md). Preserve histories that reach the same state.
   Minimize a witness only while both conditions still apply. Reverse their
   order, stop early and discharge an obligation in another case. Report cutoffs
   and unsupported translations separately from unreachable conditions.
2. Inspect conflicts and stops with structure and guard sensitivity with meta.
   Use [ambiguity](ambiguity.md) on a model leaving the contested result open.
   Compare the same input with global and case observations separately. Check
   two deterministic readings individually and use [distinguish](distinguish.md).
   A deterministic copy of existing code can hide a missing decision.
3. Replay the generated inputs on trusted disposable targets. Check return codes,
   per-case reasons, later calls and external writes. An observed violation of
   a confirmed rule is different from an unresolved choice. If both outputs
   are explicitly allowed, preserve both. If a side effect is missing from
   the projection, collect it before attributing a defect.
4. Give the reviewer the source, shortest path, first differing output, both
   interpretations and a question about priority. After approval, check the new
   rule, required capabilities, diff and protected replays. Keep existing cases
   when adding overlap probes. A higher pair count can lose detections.

From a built Linux checkout with CaDiCaL, run
`python3 -B research/interactions/replay.py` and
`python3 -B research/interactions/delivery.py`. See the
[experiment and historical replay](../../../research/interactions/README.md).
The first exits 0 after checking a four-action witness, a DIVERGENT report
decision (inner exit 1), and eight current replays. The second exits 0 on
completed measurements. Inspect detected and review separately. Three
delivery probes reach overlapping conditions but miss the duplicate fault.
The manually supplied triggers and finite fixtures cannot establish general
completeness or decide a user's policy.

## Compare reach and detection

Before a trial, check that the selected API, argument modes and oracle can
exercise the sampled fault family without showing fixes to searchers.
Keep the initial budget and oracle identical. Count reached conditions
separately from reproducible mismatches that disappear in the fixed revision.
Investigate persistent differences independently.

Run `python3 -B tests/run_tests.py -p test_reach_blind.py` in a checkout
(exit 0, three tests). This checks scoring and recorded data offline. See the
[NetworkX pilot](../../../research/reach-blind/README.md) for live replay.
Both arms reached all targets. The sequential pilot cannot establish the
incremental benefit of feedback or generalize to unseen faults.

## Check a proposed execution condition

Choose a boundary, invalid argument or ordered combination from the requirement.
Fix the expected response and side effects first. Record actual calls and
state independently, starting from a fresh fixture. In a checkout try

```sh
d=$(mktemp -d)
python3 -B research/reach/deliver.py 9 > "$d/events.json"
python3 -B research/reach/feedback.py research/reach/expiry.json "$d/events.json"
```

Expect exit 0 and DIVERGED at before.now. Retry at 10 for MATCH or 10 --late
for MISMATCH. Exit 0 means the comparison completed. Follow the
[status guide](../../../research/reach/README.md) to repair missing observations
or adjust the first divergent step. Keep expectations fixed during retries.
A prefix match establishes only the recorded API conditions. Internal paths
and discovery on unseen faults remain unverified.

## Infer relations from logs

In a built checkout run `python3 -B selftest/relations/check.py` to exercise
the diagnostic on xiryu itself. Expect exit 0, a controlled conflict in
`old_report` and a model witness with agreeing logs in `current_report`.
For a saved Plan or PBT report run
`python3 -B research/auto-relations/prototype.py test relations plan.json --model research/interactions/alternatives.dsl`
with the matching model, or omit the model. Exit 0 means analysis completed.
Read actual conflicts first, then model witnesses, then missing measurements.
Use `--json` for all candidates and evidence. Check the operation prefix,
order, scope and values with the user before proposing a requirement.
Passing samples cannot establish necessity. No candidates can mean missing
observations. The [tree evaluation and input formats](../../../research/auto-relations/README.md)
explain why this remains a research script.

## Review relation candidates

Use this checkout experiment when the same entity can be read in several
ways. From the repository root with both release builds and CaDiCaL run

```sh
python3 -B research/relations/review.py research/relations/example.json --inventory
python3 -B research/relations/review.py research/relations/example.json
```

Both exit 0 for a completed review. See the [input and seven relations](../../../research/relations/README.md).
The inventory lists protocol flags, Python dictionary fields and log names.
Map roles in bindings only after confirming identity, timing and meaning.
Use rows with path and observations. Add --json to the second command for
complete evidence. Source lines are hints and do not show execution.

In this example member and original disagree after rollback. A candidate
invariant gets VIOLATION even though the original model passed. Its witness
and the observed CONFLICT are separate evidence. The readable field has
no model flag (UNMODELED). Only three boolean relations support protocol
induction. A missing field, inactive condition or partial log gives no
assurance for the omitted observations. Check a minimal example and both
sides of a boundary, then ask the user which relation must hold. Do not
apply a proposal automatically. In the NetworkX trial one of three fixes
was detected beyond the limited baseline. This is not a general detection rate.

## Compare observations of the same state

1. Follow public reads and writes to their backing stores. Record the source,
   branch predicate and units. Try just below, at and above a threshold. Pair
   success with an interruption after a real write. Preserve a marker, the old
   value and the order of cleanup and commit or rollback. Reopen before reading.
2. Keep the old oracle. Compare membership with readable content and exact
   identity with the expected value. Distinguish absence from a valid null.
   For multiple views, compare key/value pairs position by position *within*
   a state when the contract requires correspondence. Independent set equality
   can miss a permutation. Do not assume a stable order across mutations.
3. Give the user's AI the source lines, inputs, observed effects, first mismatch
   and a question about the desired relation. Check ambiguous outcomes on the
   same inputs. Test both normal and exceptional paths for reachability after
   proposing a rule. Keep unresolved policies for review.

From a built checkout with CaDiCaL run
`python3 -B research/observation-relations/check.py`. Exit 0 confirms the
[recorded example](../../../research/observation-relations/README.md) reproduced
the expected verdicts. The weak model has NO_DIVERGENCE on membership and
DIVERGENT on original content (depth 3). The restoration candidate reports
VIOLATION on the two recorded file-backed aborts. This check reads six saved
observations. It neither runs upstream code nor proves the user's requirement.
Keep relations proposed after opening a patch out of blind detection counts.

Run `python3 -B research/observation-relations/review.py parent` and repeat
with `fix`. Both exit 0. On the saved bidict logs the positional question
identifies six conflicting histories before the change and zero afterwards.
The relation was added after unblinding. The frozen inverse and set checks
detected none of the three historical faults.

## Measure incremental detection

For an interaction hypothesis, freeze the input vocabulary, observation rules
and budgets before seeing patches. Keep the original tests. Compare an equal
number of extra single-condition cases with overlap cases. In a built checkout
with CaDiCaL, run these offline examples from the repository root.

```sh
python3 -B research/blind-interactions/plan.py cache
python3 -B research/blind-interactions/plan.py retry
python3 -B research/blind-interactions/compare.py research/blind-interactions/results.json
```

The first two exit 0 with base, extra and pairs (four histories each) after
checking complete product exploration. They select inputs only. The last exits
0 when it summarizes the [recorded runs](../../../research/blind-interactions/README.md).
It does not run external code. Check U (parent tests) separately from R
(upstream regression). Review each cleared index for causal agreement. A null
comparison is unavailable. The fixture has four comparable fixes, no cleared
indices and one unavailable fix. DiskCache reports the same four pairs on
both sides. A repeated alarm on both sides needs a separate
investigation. Check persisted state after reopening even when the marker
rolled back. Report API gaps, unsupported versions and inconclusive timeouts.
These samples cannot establish a general gain or determine policy automatically.

## Recheck and decide

- Change one factor at a time. If both tests and DSFL change, run old and new
  Plans against each model on the same original and faulty builds, with the same
  observations where compatible. Recheck the restored original. If observations
  also change, isolate that comparison or report that attribution remains open.
- Run check, meta, diff and capability as applicable. Compare intended behavior
  changes, retained positive paths and rejected effects. A matching transition
  graph does not establish equivalent properties.
- For authorized improvements, repeat on the next reproducible gap within the
  agreed budget. Follow [candidate evaluation](test-plans.md#reviewing-adequacy).
  Stop on hold, lost detections, a failed control, unclear obligations, exhausted
  budget or no new evidence. Keep the prior baseline. Never adopt a requirement
  solely because it matches current code.
- Report each finding with its contract source, shortest reproduced input, expected
  and observed effects, verdict and exit, and proposed action. List gains and losses
  by case, remaining survivors, unobserved effects and limits. For mutation scores,
  compare unit, DSFL and union on the same eligible edits. Keep follow-up findings
  separate from held-out results. Passing checks cannot establish completeness.

## Reproduce the distinction

From a built xiryu checkout with CaDiCaL available, run
`python3 -B research/recovery/editor/followup.py`. Exit 0 checks the
[editor comparison](recovery.md#review-a-passing-plan-and-its-model-together),
including expected failures. The old two cases miss the repeated update under
both models. Six cases detect it at step 3 under both (GUARD_FALSE, exit 1).
Restoring the implementation yields CONFORMS (0). The extra invariant separately
raises caught model weakenings from 3/8 to 6/8. Strict meta still exits 1.
This example validates the procedure. Run the actual project's checks for its verdict.
