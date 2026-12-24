# RelayQ unspecified-outcome ambiguity probe (R2.2, R2.4, R3.5, R3.6, R4.1-R4.5)
mode bmc
steps 4

states READY, DECIDED
initial READY

enum req_kind = none | fail_in_creq | cancel_in_dl | caller_force | dup_complete_diff_digest | retry_diff_meta | fifo_tie
enum outcome = pending | err_invalid_state | err_conflict | err_forbidden | err_bad_arg | ok_noop | ok_apply_cancel | ok_retry_or_dl | ok_overwrite | pick_old_created | pick_old_available

init req_kind == none and outcome == pending

# External inputs
transition in_fail_in_creq: READY -> READY when req_kind == none do next.req_kind == fail_in_creq
transition in_cancel_in_dl: READY -> READY when req_kind == none do next.req_kind == cancel_in_dl
transition in_caller_force: READY -> READY when req_kind == none do next.req_kind == caller_force
transition in_dup_digest: READY -> READY when req_kind == none do next.req_kind == dup_complete_diff_digest
transition in_retry_meta: READY -> READY when req_kind == none do next.req_kind == retry_diff_meta
transition in_fifo_tie: READY -> READY when req_kind == none do next.req_kind == fifo_tie

# Internal outcomes not forbidden by SPEC A
transition r_fail_creq_reject: READY -> DECIDED when req_kind == fail_in_creq do next.outcome == err_invalid_state
transition r_fail_creq_apply: READY -> DECIDED when req_kind == fail_in_creq do next.outcome == ok_retry_or_dl
transition r_fail_creq_cancel: READY -> DECIDED when req_kind == fail_in_creq do next.outcome == ok_apply_cancel

transition r_cancel_dl_reject: READY -> DECIDED when req_kind == cancel_in_dl do next.outcome == err_invalid_state
transition r_cancel_dl_cancel: READY -> DECIDED when req_kind == cancel_in_dl do next.outcome == ok_apply_cancel

transition r_cforce_forbid: READY -> DECIDED when req_kind == caller_force do next.outcome == err_forbidden
transition r_cforce_badarg: READY -> DECIDED when req_kind == caller_force do next.outcome == err_bad_arg
transition r_cforce_soft: READY -> DECIDED when req_kind == caller_force do next.outcome == ok_apply_cancel

transition r_dup_noop: READY -> DECIDED when req_kind == dup_complete_diff_digest do next.outcome == ok_noop
transition r_dup_conflict: READY -> DECIDED when req_kind == dup_complete_diff_digest do next.outcome == err_conflict
transition r_dup_overwrite: READY -> DECIDED when req_kind == dup_complete_diff_digest do next.outcome == ok_overwrite

transition r_rmeta_noop: READY -> DECIDED when req_kind == retry_diff_meta do next.outcome == ok_noop
transition r_rmeta_conflict: READY -> DECIDED when req_kind == retry_diff_meta do next.outcome == err_conflict

transition r_fifo_created: READY -> DECIDED when req_kind == fifo_tie do next.outcome == pick_old_created
transition r_fifo_avail: READY -> DECIDED when req_kind == fifo_tie do next.outcome == pick_old_available

forbid outcome == err_bad_arg and req_kind == none
