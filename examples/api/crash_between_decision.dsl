# Crash-between boundary (external side effect vs local persistence) using grouped actions
# and a prioritized `action first_match` decision table (Issue #367).
mode induction
steps 2

enum phase = idle | sending | reconciled | failed
var ext_sent
var db_recorded
var needs_retry
var fatal_err

init phase == idle and not ext_sent and not db_recorded and not needs_retry and not fatal_err

action start_send: phase == idle => next.phase == sending and next.ext_sent
action crash_before_commit: phase == sending and ext_sent and not db_recorded => next.phase == reconciled and next.needs_retry

# Grouped actions sharing one guard and effect (avoids copy-pasting identical actions).
action mark_ok, ack_replay: phase == sending and ext_sent => next.phase == reconciled and next.db_recorded and not next.needs_retry

# Prioritized decision table: each branch automatically negates all earlier branch guards.
action first_match phase == reconciled {
  handle_fatal: fatal_err => next.phase == failed
  handle_retry: needs_retry and not db_recorded => next.phase == sending and next.ext_sent and not next.needs_retry
  handle_done: db_recorded => next.phase == reconciled
}

forbid phase == failed and db_recorded and not fatal_err
forbid phase == idle and ext_sent
