# Recover a model from an existing implementation

Use this when no trusted requirement exists, or an implementation and a contract disagree.
Example request: “Recover the current order flow from code, check references with AST and available LSP tools, replay it, and report differences without changing the product or requirements.”

## Keep the first draft

1. Pin the revision, language and build configuration. List public operations, reset, state, persistent effects, external calls and what the driver can observe. Work only with trusted disposable targets.
2. Read code before looking at the expected answer. Preserve the current behavior including errors. Write a model, observation map, driver and fixed Plan. Record field projections, omitted histories, argument bounds and rejected operations. Use the syntax in [implementation.dsl](../../../research/recovery/extract/implementation.dsl) with [reviewed.toml](../../../research/observation/outbox/reviewed.toml). Pass the domain on the CLI. Compile first and record syntax corrections separately.
3. Run [source review](test-plans.md#source-review) per file after drafting SPEC and OBS. Use `--operation Class.method=action` and `--driver FILE` where needed. Check missing and model-only operations, undeclared writes, result values and unmapped effects. Follow delegation and aliases. If a language server is available record its version, index, definitions, implementation, types, references and call hierarchy where supported. Separate reads from writes, and candidates from actual execution. Record unavailable, unsupported, ambiguous or failed lookups. Fall back to syntax and manual review on incomplete indexes.
4. For each operation, condition and effect, record file, line, symbol, model, observation, static evidence and replay case. Mark mapped, deliberately abstracted, missing or unknown. Ask the user's AI for legal arguments, prefixes and observers. Never treat absence of references as negative evidence.
5. Check the model and audit structure. Replay from fresh resets, log order, outcome, state, writes and the first counterexample. Repeat the same fixed Plan and seeded PBT after corrections. Classify mismatches as model, observation, driver, implementation or unresolved. Do not weaken expected behavior to make tests pass.

From a built checkout with CaDiCaL and Python, run the following. The last command additionally uses Node 26 for real TypeScript execution.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/observation/outbox
python3 -B scripts/dsfl_source.py --domain protocol --source "$p/service.py" "$p/initial.dsl" "$p/initial.toml"
"$x" structure --domain protocol --strict "$p/initial.dsl"
python3 -B research/recovery/extract/replay.py
```

Expect source review 3 (review queued and receipt), structure FAIL (1) and the replay script 0. The script compares hidden and observed effects. A rejected duplicate can clear the queue without changing the saved flag. Expect REJECTED_STATE_CHANGED (1) with full observation. [Evidence, LSP and replay limits](../../../research/recovery/extract/README.md). Source exit 0 means no hints, 2 means an error.

## Challenge the draft

Keep implementation observations, inferred intent, independent contract and developer decisions separate. Preserve the original when sources disagree. Record the exact assertion, who accepted or rejected the alternative and why. For an unresolved question give a separating input and ask what should happen. Exclude held proposals from regression oracles.

- Compare compatible projections with diff, distinguish and capability. For [composition](composition.md) compare a protected version against a candidate. Check a normal completion as well as rejection. Keep witnesses and normal paths in a Plan after approval.
- Retain distinct prefixes reaching the same apparent state. Fix inputs, time, seed and responses, append the same suffix, reverse order and repeat. Minimize while preserving the difference. Try version or generation on other histories. Equal outcomes may both violate an independent obligation.
- Test the assumption that synchronized operations are atomic. Replay the generated probes against the real adapter and supplement alternate histories, response order and external writes. SAFE does not imply progress.

```sh
python3 -B research/recovery/editor/replay.py
python3 -B research/recovery/editor/experiment.py
python3 -B research/recovery/blind/score.py
```

Run without Python optimization so assertions are active. Each exits 0 on successful reproduction, including expected failures. The editor driver checks display presence and text separately. An unexpected string on rejection yields IMPLEMENTATION_ERROR (1). The editor comparison gives CHANGED (1), first divergence at step 3. The corrected fixture conforms on 24 cases. The guard deletion yields GUARD_FALSE (1). See [decision record](../../../research/recovery/README.md).

## Review a passing plan and its model together

From the built checkout run `python3 -B research/recovery/editor/followup.py` (exit 0).
Use `test source --structure` to locate effects to observe. Feed a fixed replay report to
[plan adequacy](test-plans.md#serial-plan-adequacy) and inspect missing paths. Run
`meta --strict --verify-mutants-tv --obs` on the declarative model to find weakenings
that its properties miss. Check each distinguishing input on the actual implementation.
Keep the previous cases, compare the revised model with diff, and preserve normal paths with capability.

The sample identifies missing cancellations and a second dictionary update. The extra invariant
raises caught model weakenings from 3 to 6 of 8. One survives and one remains inconclusive
(strict exit 1). Both models detect the implementation's repeated update defect only when
that input is tried. Six cases cover all five applied transitions but just three rejected pairs,
compared with 19 in the generated suite. Keep the full suite. Count these
[follow-up probes](../../../research/recovery/editor/experiment.md) separately from held-out results.

## Evaluate before recommending adoption

Freeze inputs, observations and requirements independently. Compare unit-only, initial model, revised model and both unions on the same valid faults. Count both gains and losses. Keep misses, alarms on allowed implementations, costs and unavailable outcomes. Count neither compilation errors nor unstable observations as detections. An empty denominator has no score.

For a blind comparison, freeze selection and exclusions first. Give each fresh reviewer one pre-fix snapshot, its existing tests and only the allowed contemporary documentation. Keep later tests and history sealed. Commit predictions, replay inputs and parent results before inspecting fixes. Repeat both revisions in fresh environments. Require the same cause and passing fixed case. [Recorded OSS study](../../../research/recovery/blind/README.md) found one additional cause among two and many alarms. Its score command recomputes verdicts offline. Read detected per eligible cause and alarms per value returned by the fixed version. These alarms include unconfirmed expectations. Rerunning open cases is replication, not a new blind trial. No global sufficiency or automatic approval follows.
