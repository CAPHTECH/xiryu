# Spec A ambiguity model: outcomes left open by SPEC A
# Checks duplicate CompleteJob digest mismatch, SubmitJob retry metadata mismatch,
# FailJob during CANCEL_REQUESTED, and caller force-cancel.
mode bmc
steps 6

states PENDING, LEASED, CANCEL_REQUESTED, DEAD_LETTER, SUCCEEDED, CANCELLED
initial PENDING

enum pending = p_none | p_dup_complete | p_fail_cr | p_caller_fc | p_retry_diff
enum result_obs = r_none | digest_a | digest_b | r_err_409
enum fail_obs = f_none | f_dead_letter | f_409_state
enum cancel_obs = c_none | c_202_requested | c_403_forbidden
enum retry_obs = rt_none | rt_200_existing | rt_409_conflict

init pending == p_none and result_obs == r_none and fail_obs == f_none and cancel_obs == c_none and retry_obs == rt_none

# External inputs
transition acquire: PENDING -> LEASED when pending == p_none
transition complete_a: LEASED -> SUCCEEDED when pending == p_none do next.result_obs == digest_a
transition cancel_req: LEASED -> CANCEL_REQUESTED when pending == p_none do next.cancel_obs == c_202_requested

# Input: duplicate CompleteJob with differing result_digest (R3.6)
transition dup_complete_diff_digest: SUCCEEDED -> SUCCEEDED when pending == p_none and result_obs == digest_a do next.pending == p_dup_complete
transition dup_keep: SUCCEEDED -> SUCCEEDED when pending == p_dup_complete do next.pending == p_none and next.result_obs == digest_a
transition dup_overwrite: SUCCEEDED -> SUCCEEDED when pending == p_dup_complete do next.pending == p_none and next.result_obs == digest_b
transition dup_conflict: SUCCEEDED -> SUCCEEDED when pending == p_dup_complete do next.pending == p_none and next.result_obs == r_err_409

# Input: FailJob during CANCEL_REQUESTED (R3.5)
transition fail_in_cancel_req: CANCEL_REQUESTED -> CANCEL_REQUESTED when pending == p_none and fail_obs == f_none do next.pending == p_fail_cr
transition fail_cr_reject: CANCEL_REQUESTED -> CANCEL_REQUESTED when pending == p_fail_cr do next.pending == p_none and next.fail_obs == f_409_state
transition fail_cr_dl: CANCEL_REQUESTED -> DEAD_LETTER when pending == p_fail_cr do next.pending == p_none and next.fail_obs == f_dead_letter

# Input: caller CancelJob(force=true) on LEASED (R4.2/R4.3)
transition caller_force_cancel: LEASED -> LEASED when pending == p_none and cancel_obs == c_none do next.pending == p_caller_fc
transition cfc_forbid: LEASED -> LEASED when pending == p_caller_fc do next.pending == p_none and next.cancel_obs == c_403_forbidden
transition cfc_downgrade: LEASED -> CANCEL_REQUESTED when pending == p_caller_fc do next.pending == p_none and next.cancel_obs == c_202_requested

# Input: SubmitJob retry with same idempotency_key + payload_hash but different priority (R2.2)
transition retry_diff_priority: PENDING -> PENDING when pending == p_none and retry_obs == rt_none do next.pending == p_retry_diff
transition rdp_ok: PENDING -> PENDING when pending == p_retry_diff do next.pending == p_none and next.retry_obs == rt_200_existing
transition rdp_conflict: PENDING -> PENDING when pending == p_retry_diff do next.pending == p_none and next.retry_obs == rt_409_conflict

never false
