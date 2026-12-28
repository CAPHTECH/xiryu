#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
x=${XIRYU_BIN:-../../xiryu-forge-rs/target/release/xiryu}

# Use the local MCP server over stdio without creating a persistent session.
mcp() {
  local tool=$1 input=$2
  {
    echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"design-debt","version":"1"}}}'
    echo '{"jsonrpc":"2.0","method":"notifications/initialized"}'
    jq -c --arg tool "$tool" '{jsonrpc:"2.0",id:2,method:"tools/call",params:{name:$tool,arguments:{input:.}}}' "$input"
  } | highergraphen mcp | jq -es '
    map(select(.id==2 and .result.isError==false))[0].result.content[0].text | fromjson |
    .result'
}
slice() {
  mcp hg_slicing "$1" | jq -e --argjson expected "$2" 'select(.truncated==false and
    (.slice_cell_ids|sort)==($expected|sort))'
}
slice membership/impact.json '["read_api","retain_a_after_add_b","storage","write"]'
slice api/impact.json '["reply_mapping","lookup","retry_policy","charge_once"]'
slice events/impact.json '["producer","event_payload","reason_report"]'

mcp hg_optimization events/coverage.json | jq -e 'select(.exact and .unhit_count==0 and
  .total_cost==2 and (.selected_ids|sort)==["decode","tag"])'
mcp hg_optimization events/options.json | jq -e 'select(
  (.pareto_frontier|sort)==["capture","defer","full"] and .dominated_candidate_ids==["reader_only"])'

expect() {
  local code=$1 verdict=$2 actual=0 output
  shift 2
  output=$("$x" "$@") || actual=$?
  printf '%s\n%s\n' "$* (exit $actual)" "$output"
  [[ $actual == "$code" && "$output" == "$verdict"* ]]
}
refine() {
  expect "$1" "$2" refine --domain state_machine "membership/$3.dsl" "membership/$4.dsl" membership/map.txt
}
refine 0 REFINES overwrite v1
refine 1 'REFINEMENT VIOLATION: Step(add_b)' overwrite v2
refine 0 REFINES reject v2
refine 0 REFINES rows v2
for design in overwrite reject rows; do
  code=0 verdict=SATISFIED
  if [[ $design == reject ]]; then code=1 verdict=UNSATISFIED; fi
  expect "$code" "[xiryu] Result: $verdict" capability --domain state_machine \
    --req scenarios/membership.req "membership/$design.dsl"
done

check_model() {
  expect "$1" "[xiryu] Result: $2" check --domain "$3" "$4.dsl"
}
check_model 0 VERIFIED workflow api/current
check_model 1 VIOLATION workflow api/blind
check_model 0 VERIFIED workflow api/lookup
expect 0 '[xiryu] Result: SATISFIED' capability --domain workflow \
  --req scenarios/payment.req api/lookup.dsl

check_model 0 VERIFIED state_machine events/current
check_model 1 VIOLATION state_machine events/lossy
check_model 0 VERIFIED state_machine events/reason
expect 0 '[xiryu] Result: SATISFIED' capability --domain state_machine \
  --req scenarios/events.req events/reason.dsl

# Pin the business observations independently of transition labels.
history() {
  local domain=$1 model=$2 actions=$3 states=$4 report
  report=$("$x" capability --json --domain "$domain" --capability "$actions" "$model.dsl") || {
    echo "History unavailable: $model / $actions" >&2
    echo "$report" >&2
    return 1
  }
  jq -e '.status=="SATISFIED" and (.checks[0].witness | type=="array")' <<< "$report" >/dev/null
  if ! jq -e --argjson expected "$states" '
    [.checks[0].witness[1:][].state] == $expected
  ' <<< "$report" >/dev/null; then
    echo "History failed: $model / $actions" >&2
    echo "$report" >&2
    return 1
  fi
  echo "History OK: $model / $actions"
}
for model in overwrite reject rows; do
  history state_machine membership/$model join_a '[{"state":"row_a","joined":true}]'
  history state_machine membership/$model join_b '[{"state":"row_b","joined":true}]'
done
history state_machine membership/rows 'join_a -> add_b'   '[{"state":"row_a","joined":true},{"state":"two_rows","joined":true}]'
for model in current blind lookup; do
  history workflow api/$model accept '[{"state":"done","charges":1}]'
  history workflow api/$model 'reject -> retry'     '[{"state":"rejected","charges":0},{"state":"done","charges":1}]'
done
history workflow api/lookup 'lose_reply -> lookup_paid'   '[{"state":"unknown","charges":1},{"state":"done","charges":1}]'
history workflow api/lookup 'lose_request -> lookup_rejected -> retry'   '[{"state":"unknown","charges":0},{"state":"rejected","charges":0},{"state":"done","charges":1}]'
history state_machine events/reason 'customer_cancel -> stock_cancel'   '[{"state":"first_saved","left_cancelled":true,"right_cancelled":false,"left_stock":false,"right_stock":false},
    {"state":"both_saved","left_cancelled":true,"right_cancelled":true,"left_stock":false,"right_stock":true}]'

# Each run creates a separate evidence directory. Leave the decision pending.
report=${DESIGN_DEBT_REPORT:-$(mktemp -d)/report}
echo "Scenario reports: $report"
python3 -B scenarios/review.py "$report"
mcp hg_sat "$report/conflict.json" | tee "$report/sat.json" | jq -e '
  select(.sat.verdict=="unsat" and (.mus.clause_ids|sort)==["v1","v2"])'
mcp hg_fca "$report/context.json" | tee "$report/fca.json" | jq -e '
  select(.truncated==false and any(.concepts[]; .extent==["scoped"] and (.intent|length)==6))
  | {concepts:(.concepts|length), equivalent_columns:(.attribute_equivalence_groups // [])}'
mcp hg_optimization "$report/distinguish.json" | tee "$report/minimum.json" | jq -e '
  select(.exact and .unhit_count==0 and .total_cost==5 and
    (.selected_ids|sort)==["concurrent","integrity","offboard","promotion","scoped"])'
mcp hg_optimization "$report/rollout.json" | tee "$report/pareto.json" | jq -e '
  select(.status=="optimal" and (.pareto_frontier|sort)==["global","scoped"]
    and .violated_constraint_ids==["integrity"])'

mcp hg_order "$report/order.json" | tee "$report/partial-order.json" | jq -e '
  select(.status=="partial_order") | .least_upper_bound_candidates[]
  | select(([.left_id,.right_id]|sort)==["audit","roles"] and .candidate_ids==["enterprise"])'
mcp hg_voi futures/information.json | tee "$report/information.json" | jq -e '
  .aggregate_action_scores | select(length==3) | map({action_id,net_value})'

# Run the Tier 2 frontend only after the independent controls pass.
python3 -B relational/test_relational.py -v
