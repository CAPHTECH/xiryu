mode bmc
steps 6
states fresh, op_done, deciding_replay, err_state
initial fresh

enum first_op = none | create | fund | submit
enum retry_kind = none | same | diff_args | diff_op | diff_actor
enum result = none | replayed_ok | conflict_err
flags has_key

init first_op == none and retry_kind == none and result == none

transition do_fund: fresh -> op_done set has_key do next.first_op == fund
transition retry_same: op_done -> deciding_replay when has_key do next.retry_kind == same and next.result == none
transition retry_diff_args: op_done -> deciding_replay when has_key do next.retry_kind == diff_args and next.result == none
transition retry_diff_op: op_done -> deciding_replay when has_key do next.retry_kind == diff_op and next.result == none
transition retry_diff_actor: op_done -> deciding_replay when has_key do next.retry_kind == diff_actor and next.result == none

# Q8: canonical fingerprint (operation, actor, args) => exact replay or ConflictError
transition r_replay_exact: deciding_replay -> op_done when retry_kind == same do next.result == replayed_ok
transition r_conflict_args: deciding_replay -> err_state when retry_kind == diff_args do next.result == conflict_err
transition r_conflict_op: deciding_replay -> err_state when retry_kind == diff_op do next.result == conflict_err
transition r_conflict_actor: deciding_replay -> err_state when retry_kind == diff_actor do next.result == conflict_err

invariant (result != conflict_err) or (retry_kind != same)
invariant (result != replayed_ok) or (retry_kind == same)
