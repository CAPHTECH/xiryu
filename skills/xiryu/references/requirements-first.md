# Settle requirements before implementing

Use this before writing code when a change involves state, operation order, permissions, retries or interruption.
A small DSFL model shows which outcomes the documented promises leave open, so that the user can decide them first.

Skip the model for a plain calculation or conversion, for stateless processing, and where an existing
implementation can serve as the oracle. Test the documented boundaries directly instead.

## Steps

1. **List the cases first.** No check finds what the model leaves out. Compare the list with `--help` and the source:
   - operations and commands, including those that do nothing
   - for each operation, what it reads, what it writes, and when it saves. Separate the cases where both are the same place
   - how a run can end: normally, interrupted, killed
2. **Model only what is promised.** Keep every outcome that no document forbids. Do not copy the choice of the
   current code, because that hides the open question. Aim for about 20 lines per model.
3. **Check promises and open outcomes together (one-shot audit).** Start with `xiryu check --audit`: it parses, lowers, and validates the spec once (1-step DRAT TV applies to declarative, Tier 2, and plugin models, not core `.xry`) and reuses that model across `check`, [`capability`](capability.md) (`--audit-req FILE`), [`ambiguity`](ambiguity.md) (`--audit-observe VAR,...` + required `--audit-input-actions A,...`; unspecified actions are inferred as `internal` by action index and disclosed), and `structure` (`--audit-structure`). Optional `--audit-meta` re-parses mutated clones of the in-memory primary source and may still resolve includes/schemas from disk. Emit `xiryu-audit/v1` JSON with `--json` / `--json-out` (both may be used together); unrequested stages are disclosed explicitly as `NOT_REQUESTED`, stages after a failing `check` as `SKIPPED`, `NO_DIVERGENCE` is bounded to the search horizon, and `next_action` distinguishes `ask_human` (only `ambiguity` `DIVERGENT`) from `fix_model` and `none`.
4. **Measure open outcomes.** For any `DIVERGENT` witness, run the reported input against the current implementation on disposable data. An open outcome can be intended freedom.
5. **Ask the user.** Ask only what neither the documents nor the measurements settle, in three or four questions with
   options and a recommendation. Put the decisions into the transitions of the model, not only into `forbid`, then
   repeat steps 3 and 4. [`judgment`](judgment.md) can store decisions.
6. **Implement and test.** Reuse the decided model with [test plans](test-plans.md) or
   [`trace check --domain`](trace-check.md) — or bundle `meta`, `conformance` (opt-in `--allow-exec`),
   `extracted_source`, and `trace_check` into [`xiryu contract check`](contract-gate.md) so the
   `grounding` status stays visible in CI. Cover calculations and input boundaries with unit tests. Undo each fix
   once in a disposable copy and confirm that a test fails. The unmodified copy must pass.
7. **Get an independent review.** Give another reviewer the decisions and the diff. Ask for situations outside the
   model, and reproduce each finding before acting on it.
8. **Feed gaps back.** For behavior that the model lacks, decide whether it is a requirement and return to step 1.
   Never relax a requirement to match the implementation.

## Handoff

Carry forward the source of each confirmed decision, its example, and any explicit
revision. Run preserved examples on both revisions from the same initial state.
Record pre-existing failures separately from new regressions. Use the new expectation
only for an approved change. Keep unmatched observations and skipped checks visible.

From a built checkout, try the first step of a handoff on the API audit model:

```sh
xiryu-forge-rs/target/release/xiryu check --domain workflow scripts/api_audit/evidence.dsl
```

Expect VERIFIED (exit 0). This checks the modeled classification rules. It leaves the
Python implementation and the cost of handing decisions to another agent unchecked.
For a controlled comparison, freeze tasks, independent expectations and budgets before
collecting results. The [study protocol](../../../research/continuous-verification/protocol.md)
has no adoption result yet.

## Example

A payment webhook arrives twice. The documented rules allow one shipment or two. The decided model allows one.

```bash
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
x="$XIRYU/xiryu-forge-rs/target/release/xiryu"
old="$XIRYU/examples/api/payment_webhook_ambiguity.dsl"
new=$(mktemp)
trap 'rm -f "$new"' EXIT
ask() { "$x" ambiguity --domain workflow --input-actions recv_payment_ok --internal-actions ship_order,dedup_ignore --observe shipments "$1"; }
"$x" check --domain workflow "$old"    # VERIFIED, exit 0: the promises do not conflict
ask "$old"                             # DIVERGENT, exit 1: one shipment or two
sed 's/when shipments < 2/when not already_shipped/' "$old" > "$new"
echo 'forbid shipments > 1' >> "$new"
"$x" check --domain workflow "$new"    # VERIFIED, exit 0
ask "$new"                             # NO_DIVERGENCE, exit 0
"$x" capability --domain workflow --capability "recv_payment_ok -> ship_order -> recv_payment_ok -> dedup_ignore" "$new"  # SATISFIED, exit 0
```

## Choosing the right tool

xiryu is meant to complement other verification approaches rather than replace them (canonical record: [adoption guidance](https://github.com/CAPHTECH/xiryu/blob/main/docs/dsfl-adoption.ja.md)):

- **Language-integrated verification (e.g., Blood, Rattle, Verus):** leave memory safety, bounds checks, ownership, and single-function pure logic to the language and unit tests. Use xiryu outside the language (infra, DB, ops) and at multi-runtime contract boundaries (V8 / Swift / JVM / Python / Go).
- **Independent spec / policy languages (e.g., Quint, FizzBee, P 3.0, Cedar):** prefer dedicated tools for rich protocol-simulation ecosystems or runtime authorization evaluation. xiryu focuses on zero-dependency minimal proof kernels (`xiryu-kernel` DRAT / `xiryu-tt`), two-path 1-step translation validation, mandatory `Scope` / `unmodeled` disclosure, the spec-health and change-audit suite (`ambiguity`, `capability`, `judgment`, `diff`, `structure`, `meta`), and an optional loose `codegraphen` bridge ([diff.md](diff.md)).
- **Existing linters / scanners (e.g., Checkov, Trivy, OPA, Squawk):** keep them for single-resource IaC lint rule counts, CVE scans, and single-statement SQL syntax checks. Use `xiryu guard` for multi-resource composition (e.g., split security group CIDR unions) and concurrent rollout interactions (e.g., zero-downtime SQL migrations).

## What this does not establish

- `NO_DIVERGENCE` covers the modeled inputs within the search depth. It says nothing about a case that is not in the list.
- A verified model says nothing about the implementation until step 6 has run.
- In [five real changes](https://github.com/CAPHTECH/xiryu/blob/main/docs/dsfl-adoption.ja.md) this process found
  open requirements before the implementation, and the later review still found defects. Two blind controlled
  comparisons against careful plain-text checklists reached the ceiling with no established difference:
  [`requirement-blind`](https://github.com/CAPHTECH/xiryu/blob/main/research/requirement-blind/README.md)
  (`25/25/23` vs `23/24/24` on 28 planted defects) and
  [`requirement-impl`](https://github.com/CAPHTECH/xiryu/blob/main/research/requirement-impl/README.md)
  (`47/47/47` vs `47/47/47` on 48 acceptance tests across v1 + v2, with the sole failing test caused by a
  `reference_v2.py:574` contradiction). Do not claim a defect-count uplift over plain-text questioning on a single
  prose spec; use the model when mechanical re-checking (`check` / `ambiguity` / `capability`), cross-version
  contract checks (`diff` / `judgment`), or log replay (`trace check --domain`) is worth the modeling effort.
