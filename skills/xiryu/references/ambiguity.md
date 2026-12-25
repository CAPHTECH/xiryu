# Surface requirement ambiguity via observationally diverging execution pairs

Use `xiryu ambiguity [--domain D] [--input-actions A,...] [--env-actions E,...] [--internal-actions I,...] --observe V,... [--compare-when EXPR] [--inputs A,... | --depth N] [--max-internal-steps N] [--max-states N] [--json] SPEC`
to search a **single** finite-state safety model (`mode bmc` or `mode induction`) for two requirement-satisfying executions that start from the **same initial state** and receive the **same external input/environment sequence**, yet reach **different observable outcomes** at aligned comparison points.

- Use `check` to verify that a model satisfies its stated `forbid` / `invariant` safety requirements.
- Use `meta` to audit whether constraints/guards are exercised by safety properties. **Never treat `meta` mutation survival (even 100% caught) as proof of observational uniqueness**: a spec can be `VERIFIED` and catch every weakening mutant while still allowing multiple observable outcomes on the same inputs.
- Use `structure --checks determinism` to audit 1-step state-level determinism / pairwise action conflict across all variables (including unobservable ones).
- Use `diff` to compare two versions of a deterministic declarative model.
- Use `ambiguity` to surface **requirement ambiguity** (multiple requirement-satisfying observable outcomes on the same external inputs) as **decision material for humans**.

## Duplicate payment-webhook example

From a built checkout with CaDiCaL available, run in Bash:

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
spec=examples/api/payment_webhook_ambiguity.dsl

# 1. Current safety requirements pass k-induction (`VERIFIED`, exit 0).
"$x" check --domain workflow "$spec"

# 2. Ambiguity search finds a shortest common input sequence with diverging observations (exit 1).
"$x" ambiguity --domain workflow \
  --input-actions recv_payment_ok \
  --internal-actions ship_order,dedup_ignore \
  --observe shipments \
  --json "$spec" > /tmp/webhook_amb.json || test "$?" = 1

python3 -c 'import json,sys
d = json.load(sys.stdin)
assert d["status"] == "DIVERGENT"
assert [e["action"] for e in d["common_inputs"]] == ["recv_payment_ok", "recv_payment_ok"]
assert {d["observation_a"]["shipments"], d["observation_b"]["shipments"]} == {1, 2}
' < /tmp/webhook_amb.json

# 3. After a human decides duplicate webhooks must not ship twice, tightening the requirement
#    yields `NO_DIVERGENCE` within the horizon (exit 0).
tmp=$(mktemp)
trap 'rm -f "$tmp" /tmp/webhook_amb.json' EXIT
cat "$spec" > "$tmp"
printf '\nforbid shipments > 1\n' >> "$tmp"
"$x" ambiguity --domain workflow \
  --input-actions recv_payment_ok \
  --internal-actions ship_order,dedup_ignore \
  --observe shipments \
  "$tmp"

# 4. The original transitions still permit two shipments. Expect VIOLATION (1).
rc=0
"$x" check --domain workflow "$tmp" || rc=$?
test "$rc" = 1
```

Step 3 excludes the offending run from the comparison. Step 4 still reaches
it. Before accepting a repair, update the transition guard if justified and
recheck both safety and [independent positive capabilities](capability.md).
Blocking all repeat notifications would also prevent the second shipment.
Verify that a duplicate can still be received and ignored if the contract
requires that behavior.

Under `examples/api/payment_webhook_ambiguity.dsl`, `check` reports `VERIFIED` (`INFINITE-STEP VERIFIED (k-Induction)`), because shipping never exceeds payments received. Yet on two `recv_payment_ok` webhooks, both `dedup_ignore` (`shipments=1`) and `ship_order` (`shipments=2`) satisfy every stated safety requirement and reach the quiescent comparison point `state == ready`.

## Decision-material framing (do not silently constrain intentional nondeterminism)

**Observational divergence (`DIVERGENT`, exit 1) is decision material, NOT automatically a defect.**
Some nondeterminism is intentional (for example, load balancing, tie-breaking, caching policies, or deliberate implementation freedom). When `xiryu ambiguity` reports `DIVERGENT`:

1. Present the common initial state, common external input sequence, both diverging observations, and both execution paths to the human stakeholder.
2. Ask whether both outcomes are intended flexibility or whether the specification is missing a requirement.
3. Only tighten the spec (`forbid`, `invariant`, or transition guards) after human confirmation. Do not silently suppress intentional nondeterminism just to reach exit 0.

## Comparison contract

1. **Scope (v1)**: finite-length safety models (`mode bmc` or `mode induction`). Models using `mode ltl`, `mode ltl_complete`, liveness goals, or fairness exit `2`. Declarative `.toml` DSFLs (`--domain`) run 1-step DRAT translation validation (including transitions even at `steps 0`) before searching; Python DSFLs exit `2` (emit `.xry` via `check --domain NAME --emit-xry` first).
2. **Action partitioning (`input` / `env` / `internal`)**: every declared named action must be explicitly assigned to exactly one of `--input-actions`, `--env-actions`, or `--internal-actions` (unclassified or overlapping actions exit `2`).
   - `input` and `env` actions are **external** actions: both executions in a pair must execute the exact same sequence of `input` and `env` actions (tagged with `"input"` / `"env"`). Two executions that differ in whether an `env` event occurred are never paired.
   - `internal` actions are **system-internal choices** that may vary freely between and after external actions (including taking different numbers of internal steps or different internal orderings).
   - Intra-action nondeterminism (e.g., `havoc(...)` or disjunctive post-state effects) is supported on both external and internal actions.
3. **Fixed identical initial state**: every initial state satisfying `init ∧ assume ∧ ¬bad` is explored independently. Executions starting from different initial states are never paired.
4. **Explicit observations (`--observe`)**: required; lists the observed state variables compared at comparison points. Differences restricted to unobserved internal variables or internal action ordering do not count as divergence.
5. **Aligned comparison points**:
   - **Default (internal quiescence)**: a state is a comparison point iff no `internal` action has a legal, assumption-satisfying successor from it (always-enabled `input` or `env` actions do not block quiescence). This prevents falsely comparing an in-progress internal state against a completed state.
   - **Explicit (`--compare-when EXPR`, repeatable, OR-ed)**: a state is a comparison point iff it satisfies the disjunction of `--compare-when` predicates.
   - Branches that never reach a comparison point (e.g., deadlocking outside `--compare-when`, looping internally forever, or violating a safety requirement) do not produce a comparison observation.
6. **Independent replay verification**: before printing `DIVERGENT`, both candidate executions are independently replayed against Path A (`Spec`) to confirm identical initial states, identical external sequences, legal transitions, assumptions, **every safety requirement (`forbid`) false at every step**, valid comparison points at both ends, and strictly different observations.

## Verdicts, exit codes, and limits

| Exit | Status | Meaning |
| :---: | :--- | :--- |
| `0` | `NO_DIVERGENCE` | Complete search within the requested external horizon (or fixed `--inputs`) found at least one safe comparison-reaching execution and zero observational divergences. |
| `1` | `DIVERGENT` | Found two independently replayed, safety-satisfying executions with the same initial state and external inputs that diverge on `--observe` at a comparison point. Decision material for human review — not automatically a defect. |
| `2` | Error on stderr | Invalid flags, unclassified/unknown actions or variables, unsupported mode/Python DSFL, ambiguous replay aliases, 1-step TV mismatch (`DOMAIN MISMATCH`), or solver/kernel error. No verdict. |
| `3` | `UNEXECUTABLE` | Complete search within checked bounds found no safety-satisfying execution that can execute the common inputs and reach a comparison point (e.g., vacuous/unsafe `init`, disabled `--inputs`, or unreachable `--compare-when`). |
| `3` | `INCOMPLETE` | Search hit `--max-states` or `--max-internal-steps` before completing the horizon (no divergence found before cutoff). No uniqueness or unexecutability claim. |

### JSON output (`xiryu-ambiguity/v1`)

`--json` prints one compact JSON object with keys:
`schema`, `status`, `detail`, `advisory`, `scope`, `evidence`, `action_partition`, `observed`, `comparison_point`, `horizon`, `initial_state`, `common_inputs`, `observation_a`, `observation_b`, `trace_a`, `trace_b`.

When `status` is not `DIVERGENT`, `advisory`, `initial_state`, `common_inputs`, `observation_a`, `observation_b`, `trace_a`, and `trace_b` are `null`.

### What `NO_DIVERGENCE` does NOT prove

- `NO_DIVERGENCE` covers only the finite external horizon (`--depth`, defaulting to the spec's `steps`/`horizon`) or the single fixed `--inputs` sequence in the model you wrote. Check `horizon.beyond_horizon_unchecked` and the `Detail:` line to see whether longer external sequences exist.
- The search carries no UNSAT uniqueness certificate (for declarative specs, 1-step DRAT TV certifies the lowering only).
- `ambiguity` only compares **safety-satisfying** executions; run `xiryu check` separately to confirm the model cannot violate safety requirements.
- Never claim uniqueness over implementations outside the model.

### Check what the observations distinguish

Ask for two examples that look identical at the chosen input boundary but require
different outcomes. If both labels are trusted, the current information cannot
determine a single answer. Ask which additional identifier matters. An order ID
can distinguish two orders yet still conflate separate delivery lines.

In a built research checkout, compare repeated notifications for a single key.

```bash
x=xiryu-forge-rs/target/release/xiryu
p=research/requirement-sufficiency/identity
for model in aggregate orders; do
  rc=0
  "$x" ambiguity --domain workflow --input-actions notify_a,notify_b,close,stay \
    --inputs notify_a,notify_a --observe total "$p/$model.dsl" || rc=$?
  echo "$model exit $rc"
done
```

Expect DIVERGENT (1) for the aggregate model and NO_DIVERGENCE (0) for the
per-order model on this sequence. Separately observe per-order effects in
`conformance`. An implementation may dispatch to the wrong order while keeping
the correct total. The checkout experiment
`python3 -B research/requirement-sufficiency/identity_study.py --verify`
exits 0 when the recorded controls, including intentional violations, match.
These fixtures use two keys and synthetic policies. Confirm the actual contract
before restricting the model or changing production observations.

### When a new allowed sequence makes a warning disappear

Keep the external source of the expected outcome alongside the inputs.
A capability witness establishes feasibility. The observed effect in that
witness cannot independently justify its own correctness. Check for alternative
outcomes and missing observations, including callback order, cancellation
effects and every recipient of a broadcast. When a condition is unclear, mark
it unchecked and ask which effects are required.

In a built research checkout, run
`python3 -B research/requirement-sufficiency/external_study.py`.
Exit 0 means the experiment ran. In the accounting fixture the B then A
sequence is `path_only` without an expected total and `conflict` with the
external total of two. The aggregate model returns `alternative`.
These are experiment labels for final projections on small finite graphs.
They do not change CLI verdicts or establish implementation conformance.

### Review missing scenarios

Use this review when all current plans pass but a public contract describes
more inputs or effects. For each scenario, record the source, exact sequence
and independently expected outcome. Check whether the DSFL declares each
action and represents that outcome. Check the observation mapping and the
actual run log separately. For example, a count of two deliveries leaves
the returned receiver identities unchecked.

In a built research checkout run
`python3 -B research/requirement-sufficiency/perspectives/check.py -v`,
then `python3 -B research/requirement-sufficiency/perspectives/audit.py`.
Exit 0 checks the saved Blinker experiment, including known mismatches.
Of 16 supplied cases, nine lack modeled actions and eight require unmapped
observations. These categories overlap. The experiment uses manual bindings
and direct snapshot fields. It neither infers missing business concepts
automatically nor establishes that AI ranking improves fault detection.

### Check untested combinations

When lifecycle and exception paths have been tested separately, ask which
exits were actually exercised in each scope. In a built research checkout:

```sh
p=research/requirement-sufficiency/pairs
python3 -B "$p/check.py" -v
python3 -B "$p/gaps.py" blinker "$p/tested.json"
```

Expect exit 0 and a proposal for `temporary` with `abort`, with
`seen_separately` true. The example uses a fixed campaign, declared factors,
and supplied test history. Check the expected effect independently, such as
whether notification stops after a temporary subscription is interrupted.
A missing pair is a review question. A null proposal means only that all
feasible pairs in the saved model were covered. For example, an operation
during dispatch can escape every test if timing was never represented.

### Compare insertion timing

For synchronous event delivery, try the same operation before dispatch,
inside a callback and after dispatch. Observe entry and exit order, remaining
registrations and the next delivery. A correct call count can hide an occupied
registration slot. Ask whether interrupted invocations consume their allowance.

In a built research checkout, run:

```sh
p=research/requirement-sufficiency/insertion
python3 -B "$p/check.py" -v
python3 -B "$p/questions.py"
```

Exit 0 checks the recorded experiment, including expected violations.
The example proposes depth 2 after a registration survived the depth 1
probe. With pymitter v1.1.3, `reproduce.py 2 2` records three calls.
The count-only conformance check passes at depth 1 and reports
CONFORMANCE_VIOLATED at depth 2. This follow-up rule is specific to the
fixture. Synchronous re-entry does not cover concurrent or async scheduling.

### Follow up on residual counts

If two histories reach the same modeled state with the same visible result
but leave different counts, try the same subsequent operation on both.
Replay each history from a fresh instance. Measure counts separately if
reading them may change the state.

In a built research checkout run:

```sh
p=research/requirement-sufficiency/adaptive
python3 -B "$p/check.py" -v
python3 -B "$p/advise.py" listener
python3 -B "$p/advise.py" cache --seed 7
```

Exit 0 indicates successful inspection of saved experiments. The listener
example shows an effect_difference after subscribe and notify. The cache
example reports no_difference_on_extension for the chosen writes. Its
posthoc_differences came from additional read methods selected after
opening the history. They are not blind detections. Counts can reflect
lazy cleanup, and the supplied effects and operation vocabulary limit the
conclusions. Confirm expected semantics before tightening a contract.

### Compare equivalent API paths

When an API documents a bulk operation as equivalent to repeated calls,
record the source and preconditions. Use capability witnesses as base
histories. Replay each path on a fresh instance and compare the documented
effects, including ordering, duplicates and lookup results where relevant.
Distinguish missing values from null. Keep exceptions separate.

From a source checkout with the release binary built, run the research example.

```sh
p=research/requirement-sufficiency/relations
python3 -B "$p/check.py" -v
python3 -B "$p/findings.py"
```

Exit 0 checks the regenerated plan and saved evidence, then prints two
directions of one historical multidict fix. The shortest examples use
one key with a null value. The scripts do not rerun upstream tests.
Ask whether the destination's lookup rules should apply after conversion.
The direct check caught the same cases once given the conversion path.
The relations are manually supplied. Agreement cannot rule out shared
bugs or establish that the requirements are sufficient.

## Batch discovery into `judgment` (`--max-findings N`)

Pass `--max-findings N` (`1..=64`, default `1`) to collect multiple distinct divergences in one run
(deduplicated by initial state, common external input sequence, and unordered observation pair).
Without `--max-findings`, `xiryu-ambiguity/v1` keeps its exact single-witness schema. With
`--max-findings N` (`N > 1`), the JSON appends `finding_count`, `findings_capped`, and `findings`
(each carrying `index`, `initial_state`, `common_inputs`, `observation_a`, `observation_b`,
`trace_a`, `trace_b`, and a `question` string).

Pass the saved JSON straight to `judgment --from-ambiguity` to record one `undecided` decision card
per finding, then review them with `--present`:

```sh
xiryu ambiguity --domain protocol --input-actions ask --internal-actions c1,c2,c3 --observe out --max-findings 5 --json SPEC.dsl > amb.json
xiryu judgment --domain protocol --store judgments.json --from-ambiguity amb.json --spec SPEC.dsl
xiryu judgment --domain protocol --store judgments.json --present
```

`DIVERGENT` stays human decision material (never automatically a defect), and results remain bounded
to the checked external horizon and `--max-findings` cap.
