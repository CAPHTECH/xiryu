# Spec A (RelayQ) ambiguity model for unspecified boundaries and outcomes
mode bmc
steps 4

states LEASED, CANCEL_REQUESTED, SUCCEEDED, CANCELLED, DEAD_LETTER, PENDING
initial LEASED

enum outcome = pending | accepted | expired | forbidden | soft_cancelled | hard_cancelled | reset_hb | kept_hb
enum digest = d1 | d2
flags at_deadline, retry_done, caller_actor

init outcome == pending and digest == d1 and not at_deadline and not retry_done and not caller_actor

# Input: clock reaches exact deadline now == lease_expires_at (R3.2, R3.4, R3.5)
transition hit_deadline: LEASED -> LEASED when not at_deadline set at_deadline
# Internal choices left open at now == lease_expires_at (neither < nor >)
transition complete_at_dl_accept: LEASED -> SUCCEEDED when at_deadline clear at_deadline do next.outcome == accepted
transition complete_at_dl_expire: LEASED -> LEASED when at_deadline clear at_deadline do next.outcome == expired

# Input: caller requests force=true cancel on LEASED (R4.2 vs R4.3)
transition caller_force_req: LEASED -> LEASED when not caller_actor set caller_actor
transition cf_forbid: LEASED -> LEASED when caller_actor clear caller_actor do next.outcome == forbidden
transition cf_soft: LEASED -> CANCEL_REQUESTED when caller_actor clear caller_actor do next.outcome == soft_cancelled
transition cf_hard: LEASED -> CANCELLED when caller_actor clear caller_actor do next.outcome == hard_cancelled

# Input: retry occurs after heartbeats (R3.2 heartbeat_count reset unspecified)
transition fail_retry: LEASED -> PENDING when not retry_done set retry_done
transition hb_reset_choice: PENDING -> LEASED when retry_done clear retry_done do next.outcome == reset_hb
transition hb_keep_choice: PENDING -> LEASED when retry_done clear retry_done do next.outcome == kept_hb

forbid state == DEAD_LETTER
