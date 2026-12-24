mode bmc
steps 6
states fresh, op_done, deciding_replay, err_state
initial fresh

enum first_op = none | create | fund | submit
enum retry_kind = none | same | diff_args | diff_op | diff_actor
enum result = none | replayed_ok | conflict_err | auth_err | val_err | state_err
flags has_key, key_valid

init first_op == none and retry_kind == none and result == none

# First successful call recorded under idempotency_key k1
transition do_fund: fresh -> op_done set has_key, key_valid do next.first_op == fund

# External retry inputs reusing k1
transition retry_same: op_done -> deciding_replay when has_key do next.retry_kind == same
transition retry_diff_args: op_done -> deciding_replay when has_key do next.retry_kind == diff_args
transition retry_diff_op: op_done -> deciding_replay when has_key do next.retry_kind == diff_op
transition retry_diff_actor: op_done -> deciding_replay when has_key do next.retry_kind == diff_actor

# Internal outcomes not forbidden by S6 (R1.5, R6.1-R6.3, R6.6-R6.7)
transition r_replay_exact: deciding_replay -> op_done when retry_kind == same do next.result == replayed_ok
transition r_replay_blind_args: deciding_replay -> op_done when retry_kind == diff_args do next.result == replayed_ok
transition r_conflict_args: deciding_replay -> err_state when retry_kind == diff_args do next.result == conflict_err
transition r_replay_blind_op: deciding_replay -> op_done when retry_kind == diff_op do next.result == replayed_ok
transition r_conflict_op: deciding_replay -> err_state when retry_kind == diff_op do next.result == conflict_err
transition r_replay_blind_actor: deciding_replay -> op_done when retry_kind == diff_actor do next.result == replayed_ok
transition r_auth_actor: deciding_replay -> err_state when retry_kind == diff_actor do next.result == auth_err
transition r_conflict_actor: deciding_replay -> err_state when retry_kind == diff_actor do next.result == conflict_err

invariant true
