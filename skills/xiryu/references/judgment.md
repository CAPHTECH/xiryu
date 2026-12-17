# Saving and re-checking explicit human judgments (`judgment`)

Use `xiryu judgment` to present concrete execution examples discovered by `diff` (#159) or `ambiguity` (#162) to business stakeholders, record their explicit decisions as version-controlled `xiryu-judgments/v1` artifacts in the repository, and re-check those saved decisions against future specification changes — including simultaneous judgment tampering detection via `--baseline`.

> **Core safety rules (never violate):**
> 1. **`undecided` is NEVER treated as approved.** Checking a spec against a store with `undecided` entries exits `3` (`UNDECIDED`). Never convert AI guesses into confirmed requirements; only explicit human confirmation via `--decide` (or human-reviewed edits to the store) changes `undecided` to `confirmed`.
> 2. **No silent generalization.** Confirming a single concrete execution example defaults to `generalization: "exact"`. Generalizing to all reachable states (`generalization: "all_states_matching"`) is ONLY allowed when a human explicitly specifies `--generalize all_states` with an explicit `--when <expr>` (or `--expr` / `--must-enable`).
> 3. **Never silently pass on drift.** Renamed/deleted actions, missing observation fields, missing `annotation_id` targets (`STALE_REFERENCE`, exit 1), or unreachable preconditions (`UNREACHABLE`, exit 3) always fail/flag explicitly.

## 1. Stakeholder presentation, save & re-check workflow

### A. Duplicate payment-webhook example (`ambiguity` -> stakeholder questions -> save -> re-check)

From a built checkout with CaDiCaL available:

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
spec=examples/api/payment_webhook_ambiguity.dsl
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# 1. Discover an observational ambiguity (exit 1 = DIVERGENT).
"$x" ambiguity --domain workflow \
  --input-actions recv_payment_ok --internal-actions ship_order,dedup_ignore \
  --observe shipments --json "$spec" > "$tmp/amb.json" || test "$?" = 1

# 2. Import as an UNDECIDED entry and print stakeholder questions (common precondition,
#    external input sequence, Choice A vs Choice B, provenance).
"$x" judgment --from-ambiguity "$tmp/amb.json" --spec "$spec" --domain workflow \
  --store "$tmp/webhook.judgments.json"

# Re-checking while undecided exits 3 (never treated as approved).
"$x" judgment --domain workflow --store "$tmp/webhook.judgments.json" "$spec" || test "$?" = 3

# 3. Record explicit human decisions:
#    - Choice B (shipments=2) is forbidden
#    - Choice A (shipments=1) is permitted (imported as J2)
"$x" judgment --decide J1 --outcome forbidden --choice B \
  --decided-by "product-owner" \
  --rationale "Re-receiving payment-success webhook for the same order must not increase shipment count" \
  --store "$tmp/webhook.judgments.json"
"$x" judgment --from-ambiguity "$tmp/amb.json" --spec "$spec" --domain workflow \
  --store "$tmp/webhook.judgments.json" > /dev/null
"$x" judgment --decide J2 --outcome permitted --choice A \
  --decided-by "product-owner" \
  --rationale "First webhook ships once and duplicate webhook is deduplicated" \
  --store "$tmp/webhook.judgments.json"

# 4. Against the unfixed spec, J1 collides with a reproducible witness (exit 1).
"$x" judgment --domain workflow --store "$tmp/webhook.judgments.json" "$spec" || test "$?" = 1

# 5. Against the fixed spec (guarding ship_order + forbid shipments > 1), both pass (exit 0).
sed 's/when shipments < 2 inc shipments/when not already_shipped and shipments < 2 inc shipments/' \
  "$spec" > "$tmp/fixed.dsl"
printf '\n#: id: no_double_shipment\nforbid shipments > 1\n' >> "$tmp/fixed.dsl"
"$x" judgment --domain workflow --store "$tmp/webhook.judgments.json" "$tmp/fixed.dsl"
```

### Example stakeholder presentation output

`xiryu judgment --from-ambiguity ...` (and `--present`) formats each pending entry clearly for non-author review:

- **Decision status**: `UNDECIDED (awaiting explicit human decision; never treated as approved)`
- **Provenance**: `tool=ambiguity, spec=..., domain=workflow, comparison_point=internal_quiescence`
- **Observed fields**: `shipments`
- **Precondition**: `initial_state={"state":"ready","already_shipped":false,"payments_received":0,"shipments":0}`
- **External inputs**: `[{"kind":"input","action":"recv_payment_ok"},{"kind":"input","action":"recv_payment_ok"}]`
- **Observation choices**:
  - `Choice A`: `Outcome A ({"shipments":1})` | actions: `recv_payment_ok -> ship_order -> recv_payment_ok -> dedup_ignore`
  - `Choice B`: `Outcome B ({"shipments":2})` | actions: `recv_payment_ok -> ship_order -> recv_payment_ok -> ship_order`
- **Stakeholder question**: *"Should this scenario (or one of the choices above) be permitted, forbidden, or maintained as a capability/must_enable?"*

### B. Simultaneous retry-count change & baseline tampering detection

When a PR shrinks both a guard and its `forbid` upper bound (`auth_retries < 2 -> < 1` and `auth_retries > 2 -> > 1` in `examples/api/payment_v2_design.dsl`) **and simultaneously deletes or relaxes entries in the judgment store**, passing `--baseline <FILE_OR_GIT_REF>` keeps baseline evaluation separate from changes to the judgment store itself:

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Committed baseline passes (exit 0).
"$x" judgment --domain workflow --store examples/api/payment_v2.judgments.json \
  --json examples/api/payment_v2_design.dsl

# Simulate simultaneous spec shrink + judgment deletion in one PR.
sed -e 's/auth_retries < 2/auth_retries < 1/' -e 's/auth_retries > 2/auth_retries > 1/' \
  examples/api/payment_v2_design.dsl > "$tmp/shrunk.dsl"
python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
d["entries"] = [e for e in d["entries"] if e["id"] != "J1"]
json.dump(d, open(sys.argv[2], "w"), indent=2)' \
  examples/api/payment_v2.judgments.json "$tmp/tampered.judgments.json"

# --baseline catches BOTH the deleted judgment (TAMPERED) AND the baseline collision with witness (exit 1).
"$x" judgment --domain workflow --store "$tmp/tampered.judgments.json" \
  --baseline examples/api/payment_v2.judgments.json \
  --spec-baseline examples/api/payment_v2_design.dsl \
  --json "$tmp/shrunk.dsl" || test "$?" = 1
```

- Without `--allow-judgment-change`, deleting, reverting to `undecided`, changing `kind`/`annotation_id`, or relaxing a confirmed baseline entry returns **`TAMPERED` (exit 1)** even if the weakened store passes on the new spec.
- When a human legitimately intends to revise a judgment, pass `--allow-judgment-change`: `judgment_changes` and `baseline_checks` are still reported transparently in the output, and the verdict evaluates the explicitly updated store.
- When `--baseline` is a Git ref (e.g. `--baseline HEAD` or `--baseline main`), `xiryu judgment` resolves both the baseline judgment store and (if present at that ref) the baseline spec via `git show` and reports `spec_changes` and `#: id:` `annotation_changes`.

## 2. Decision kinds and prioritization

1. **`capability`** (`#160`): sequence reachability (`a1 -> a2 -> ...`). Checked with SAT/DRAT + Path A/B replay + DRAT-certified binary-search step localization.
2. **`must_enable`** (`#160`): universal conditional enabledness (`action when expr`). Requires explicit `when` generalization scope; checked via explicit BFS closure + Path A/B cross-check + DRAT-certified no-successor ground (`UNREACHABLE` exit 3 if 0 matching states).
3. **`forbidden`**:
   - Prioritizes existing spec expressions (`--expr "..." --expr-kind forbid|invariant`), verified across reachable states via `xiryu-kernel` (`verify_spec`), AND/OR
   - Checks a concrete forbidden execution (`initial_state` + `action_sequence` + `observation`) is blocked by the model's transitions (DRAT-certified `UNSAT`).
4. **`permitted`**:
   - By default (`generalization: "exact"`): verifies that from `precondition.initial_state`, `action_sequence` can legally execute while satisfying every spec `forbid`/`invariant` and reaching `observation`, replayed on Path A and Path B.
   - Only when `--generalize all_states --when <expr>` is explicitly given: verifies across every reachable state matching `when`.

## 3. Verdicts, exit codes, and unchecked scope

| Exit | Status | Meaning |
| :---: | :--- | :--- |
| `0` | `SATISFIED` / `RECORDED` / `PRESENTED` | All entries confirmed, zero contradictions, zero stale references, zero collisions, and (with `--baseline`) no unapproved baseline tampering/regression. (`RECORDED`/`PRESENTED` for `--from-*`, `--decide`, `--present`.) |
| `1` | `COLLISION` / `CONTRADICTORY` / `TAMPERED` | Confirmed judgment failed against spec (with witness/ground), action/field/annotation missing (`STALE_REFERENCE`), store contains contradictory decisions, or baseline confirmed judgment was deleted/relaxed without `--allow-judgment-change`. |
| `2` | `SPEC ERROR` / `ERROR` / `DOMAIN MISMATCH` | Invalid CLI args, malformed store JSON, `--generalize all_states` without explicit scope, missing `--baseline` ref/file, Python DSFL, 1-step TV failure, or solver/kernel error. Empty stdout. |
| `3` | `UNDECIDED` / `UNREACHABLE` / `INCOMPLETE` | Store has `undecided` entries (never approved), a precondition became unreachable, or bounded search hit `--depth`/`--max-states`. |
| `4` | `REJECTED` | `xiryu-kernel` rejected a DRAT proof; negative claims are not trusted. |

### What remains unchecked (guarantee scope)

- Checks hold **at the model level** under the spec's declared `init`, `assume`/`rule`, and transition definitions (declarative DSFLs run 1-step DRAT TV including transitions).
- Concrete `exact` judgments check only the recorded precondition, action sequence, and observation — they do **not** generalize to arbitrary states unless explicitly generalized by a human.
- Deployed code outside the model is unchecked unless paired with `trace refine` / `trace attest` / `conformance`.
