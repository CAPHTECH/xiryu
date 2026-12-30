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

## Compare with an existing implementation

Use this when something else already answers the same question: a standard
library parser, a mature second library, the reference server or the previous
release. It supplies expected results without restating them per test.
Skip it when no such source exists. A model written from the same document as
the tests [showed no established gain over ordinary tests](../../../research/model-oracle/README.md).

1. Name the reference and version. Check that it shares no code with the target.
   A shared parser, fixture or misreading hides the common defect. For an old
   release use a separate process or environment.
2. Decide what must match before running: values, errors, side effects or the
   output as read by the other tool. Normalize only differences the contract
   allows, such as unordered keys. Record each one. For an old release list the
   intended changes first.
3. Write one driver that sends the same call to both and reports a flag per kind
   of difference. A DSFL with no transition that sets a flag turns the first
   disagreement into EFFECT_MISMATCH. Compare after every call, not only at the end.
4. Run a fixed Plan, then `--pbt` to generate and reduce sequences. Use a
   separate Plan per suspected cause. The run stops at the first disagreement
   and reports later cases as NOT_RUN.
5. Decide which side is wrong from the contract, not by majority. Replay the
   reduced Plan after the fix. Keep unresolved differences out of defect counts.

In a checkout with Python 3.11 or later, compare a hand-written TOML writer with tomllib:

```sh
p=examples/conformance/differential
x=xiryu-forge-rs/target/release/xiryu
set -- --domain workflow "$p/agree.dsl" "$p/agree.toml"
"$x" conformance "$@" --cmd "python3 -B $p/driver.py" --plan "$p/plan.json"
w=$(mktemp -d)
"$x" conformance "$@" --cmd "python3 -B $p/driver.py" --pbt "$w/pbt" --episodes 5 --depth 8 --seed 7
"$x" conformance "$@" --cmd "python3 -B $p/driver.py --fixed" --plan "$w/pbt/regression.json"
```

Expect exits 1, 1 and 0. The unescaped backslash is silent in memory and only
appears when tomllib reads the text. PBT reduces it to the single call put_path.
[TOML Kit](../../../research/condition-detection/README.md) shows the same method
on a real library, where every proposed case exposed a disagreement. That study
had no arm without the reference, so its added detection is unmeasured.
Agreement covers only the driven calls and compared outputs.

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

A later comparison on TOML Kit gave six separate proposers the same budget.
No increase from condition lists with reach feedback was established: 19, 22 and 24
later-fixed defects without a list, 7, 21 and 22 with one. Source reading
filled every slot with a disagreement, so spare budget was probably the limit. Use the
list to track untested conditions. Do not promise more detected defects.
Put one suspected cause in each Plan. A second probe behind the first hides
its repair, and cases after a violation are NOT_RUN. Replay `python3 -B tests/run_tests.py -p test_condition_detection.py`
(exit 0, five tests) for the [stored records](../../../research/condition-detection/README.md).
The records cover one project and one model with three proposers per arm.

Writing an independent model and comparing after every step showed no
established gain over ordinary tests on pydash either: 11, 8 and 11 later-fixed
defects with pytest, 6, 9 and 10 with a model, 58% more output for the model.
False alarms did not separate the arms. Up to one per pytest proposer and two
per model proposer depend on how unclear documentation is read.
Both drew expectations from the same documentation. For mostly pure functions,
derive boundary cases from the documented contract and assert them directly.
An existing second implementation, such as a standard parser, may be a stronger
oracle than a model written from the same text. This was not measured. Stateful targets were not
compared. Replay `python3 -B tests/run_tests.py -p test_model_oracle.py`
(exit 0, four tests). See the [records](../../../research/model-oracle/README.md).

## Audit project adapter evidence

Use the [checkout scripts](../../../docs/api-audit.ja.md) when
a project can supply an API inventory and per-step observations. Start with
the fixed Plan. Use an unused run directory for each trusted driver execution.

```sh
p=research/project-adapter
d=$(mktemp -d)
run="$d/$(basename "$d")-payment"
python3 -B scripts/dsfl_record.py --domain workflow "$p/payment.json" \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml \
  --plan examples/conformance/payment/plan.json --run "$run" \
  --cmd "python3 -B $p/payment_demo.py --driver"
python3 -B scripts/dsfl_audit.py --domain workflow "$p/payment.json" \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml \
  --plan examples/conformance/payment/plan.json --run "$run" --json
```

Expect record exit 1 for this intentionally failing test and audit exit 0.
Keep the original exit code for CI. Only record runs the explicitly supplied
driver. For a new project write the run ID from XIRYU_AUDIT_RUN_ID to
XIRYU_AUDIT_EVENTS as a JSONL header, then one reset or step record per
request. Include a calls array on every step, even when empty. On mismatched
events record exits 2. INVALID_TRACE exits 5 without call attribution.
Use [the example writer](../../../research/project-adapter/events.py) or emit
the same records from the project's language. Serial fixed Plans only.
One of three reviewed conditions is reached at the rejected fourth step.
Fact names ending in _form accept only supplied or omitted, and names ending
in _effective only null or value. Name other classifications differently.
Read hold before trusting attribution. Inspect missing fields and unlisted
APIs. Without calls.json, a passing Plan cannot establish API reach. Omit
--run for static review. Use --null-default API PARAM only for a confirmed
null default. Model replay checks decision sequences given the classifications.
Driver honesty, internal branches and omitted requirements remain unchecked.

## Compare failure reasons

In a built checkout run `python3 -B research/project-adapter/selfcheck.py "$(mktemp -d)/study"`.
Expect script exit 0. Compare the third condition in audit.json across baseline,
model and full. An unresolved action becomes absent from the Plan, then reached.
For the same one-retry case the changed service produces identical counts and a
different rejection reason. The old projection passes (exit 0). The new one
returns EFFECT_MISMATCH (exit 1). Both audits flag a different call.
Review the inner JSON to confirm the reason. This isolates an outer DSFL gap.
The Python test already checked the original reason. Reach depends on a
manually reviewed inventory and cannot establish that all reasons are modeled.

## Review same-exit verdicts

As the project AI, start from the public contract. Pick outcomes sharing an
exit code and identify concrete inputs for each. Record input facts and proposed
actions in the [inventory](../../../research/project-adapter/verdict/inventory.json)
before changing the model. Keep expected verdicts out of the reach conditions.
Review unresolved action names for typos and existing equivalent actions before
adding requirements. For absent actions add cases, then inspect the actual verdicts.

Run `python3 -B research/project-adapter/verdict_check.py "$(mktemp -d)/study"`
in a built checkout. Expect script exit 0. The induction case progresses from
unresolved to absent to reached. Both full and collapse reach 2/2. Only collapse
misreads INCONCLUSIVE as VACUOUS and yields EFFECT_MISMATCH (outer exit 1).
The raw checks both exit 3. The control tests the consumer. Other ways of
producing these verdicts and completeness of the proposed conditions remain open.

## Review optional adapter contracts

Run `python3 -B research/project-adapter/review.py` in a built checkout.
Expect exit 0, two VERIFIED models, 26 possible sequences, 17 impossible
sequences and four expected VIOLATION witnesses on weakened copies.
A stricter copy stays VERIFIED but fails the must-enable check for credit.
See the [draft contract](../../../research/project-adapter/contract.md).
Keep call form separate from effective value. Require one matching call
and finish checking run identity before awarding credit. The design check uses classified inputs. Use audit.py for actual files.

## Check a serial adapter session

In a built checkout, run `python3 -B research/project-adapter/check.py`.
The [session experiment](../../../research/project-adapter/README.md)
compares payment exchanges with a shared workflow and a Plan-specific one.
Expect exit 0, two VERIFIED models, four SATISFIED replays, five UNSATISFIED
controls and a VIOLATION after removing the success guard. The inner failure
is expected. Recheck the projection of requests, replies and case completion
for each new driver. These traces cannot certify its internal API calls.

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

## Review ignored values

A value under `ignore`, or any value with `unmapped_fields = "allow"`, is never judged. CONFORMS says nothing about it.

1. List these values. Ask which of them a user would notice when wrong: money, counts of sent messages, stored records.
2. If the model already decides the value, map it. Combine it with the variable that decides it, as below, or give it a
   variable of its own.
3. If it depends on amounts or dates that the model leaves out, check it in a unit test with a written expected value.
   Try the limits of the input there. More steps in the model do not reach them.
4. Leave timestamps and generated IDs ignored, and say so.

In this example a repeated payment notification after two retries is booked twice. It needs a built checkout.

```bash
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
p="$XIRYU/research/ignored-values"
w=$(mktemp -d)
trap 'rm -rf "$w"' EXIT
run() { "$XIRYU/xiryu-forge-rs/target/release/xiryu" conformance --domain workflow "$XIRYU/examples/api/payment_v2_design.dsl" \
          "$p/$1.toml" --cmd "python3 -B $p/ledger.py $2" --pbt "$w/$1$2" --pbt-strategy coverage --episodes 100 --depth 12 --seed 7; }
run ignored            # CONFORMS, exit 0
run ignored double     # CONFORMS, exit 0: the fault is missed
run mapped             # CONFORMS, exit 0
run mapped double      # CONFORMANCE_VIOLATED, exit 1
```

In [an evaluation with two services](../../../research/ignored-values/README.md) the model-based checks missed 34 faults. For
29 of them no recorded value differed at all, because the input or sequence that shows the fault was never tried. So look at the
inputs as well, not only at the observations.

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

## Replay a known miss

When a contract passes despite a suspected missing rejection, hold the implementation
fixed and vary the Plan first. Run this regression from a built checkout:

```sh
python3 -B tests/test_payment_adequacy.py -v
```

Expect unittest OK (exit 0). The duplicate-accepting payment implementation passes
the retry Plan (PASS, exit 0, `runtime_grounding=conformance`). Adding a second
submission exposes GUARD_FALSE (FAIL, exit 1). Permitting that operation in the
model hides the disagreement again. Removing the required retry observation gives
ERROR (exit 2). Check individual stages when grounding is absent. The
[controlled cases](../../../research/payment-adequacy/README.md) cover known changes
and do not estimate detection on unseen defects.
