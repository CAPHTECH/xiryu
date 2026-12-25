# RelayQ (Spec A) safety & lifecycle model — strictly stated promises only
mode bmc
steps 8

states PENDING, LEASED, CANCEL_REQUESTED, DEAD_LETTER, SUCCEEDED, CANCELLED, PURGED
initial PENDING

int attempt 0..2
int requeue 0..3
int heartbeats 0..10
enum dl_reason = none | attempts_exhausted | non_retryable | cancel_timeout
enum lease_time = lt_exp | eq_exp | gt_exp
flags has_lease_info, idem_erased, payload_erased, has_cancel_meta, duplicate_job_created, completed_from_cancelled

init attempt == 0 and requeue == 0 and heartbeats == 0 and dl_reason == none and lease_time == lt_exp and not has_lease_info and not idem_erased and not payload_erased and not has_cancel_meta and not duplicate_job_created and not completed_from_cancelled

# R3.1 AcquireLease: PENDING -> LEASED, increments attempt_count unconditionally
transition acquire: PENDING -> LEASED when attempt < 2 set has_lease_info inc attempt

# Advance relative lease clock (R1.1)
transition clock_to_eq: * -> * when (state == LEASED or state == CANCEL_REQUESTED) and lease_time == lt_exp do next.lease_time == eq_exp
transition clock_to_gt: * -> * when (state == LEASED or state == CANCEL_REQUESTED) and lease_time == eq_exp do next.lease_time == gt_exp

# R3.2 RenewLease in LEASED while now < lease_expires_at and heartbeat_count < 10
transition renew_leased: LEASED -> LEASED when has_lease_info and lease_time == lt_exp and heartbeats < 10 inc heartbeats

# R3.4 CompleteJob: checks R1.7, R3.3 (has_lease_info), R3.6 (SUCCEEDED), then now < lease_expires_at.
# R3.4 does NOT guard against state == CANCELLED after R4.3 retains lease info.
transition complete_from_leased: LEASED -> SUCCEEDED when has_lease_info and lease_time == lt_exp
transition complete_from_cancel_req: CANCEL_REQUESTED -> SUCCEEDED when has_lease_info and lease_time == lt_exp
transition complete_from_cancelled: CANCELLED -> SUCCEEDED when has_lease_info and lease_time == lt_exp set completed_from_cancelled

# R3.5 FailJob in LEASED while now < lease_expires_at
transition fail_retry_to_pending: LEASED -> PENDING when has_lease_info and lease_time == lt_exp and attempt < 1 clear has_lease_info do next.lease_time == lt_exp
transition fail_retry_exhausted: LEASED -> DEAD_LETTER when has_lease_info and lease_time == lt_exp and attempt >= 1 clear has_lease_info do next.dl_reason == attempts_exhausted
transition fail_non_retryable: LEASED -> DEAD_LETTER when has_lease_info and lease_time == lt_exp clear has_lease_info do next.dl_reason == non_retryable

# R4.1 CancelJob on PENDING
transition cancel_pending: PENDING -> CANCELLED set has_cancel_meta

# R4.2 CancelJob(force=false) on LEASED
transition cancel_req: LEASED -> CANCEL_REQUESTED set has_cancel_meta

# R4.3 Operator CancelJob(force=true) on LEASED or CANCEL_REQUESTED: retains lease_holder, fencing_token, lease_expires_at
transition force_cancel_leased: LEASED -> CANCELLED set has_cancel_meta
transition force_cancel_req: CANCEL_REQUESTED -> CANCELLED set has_cancel_meta

# R5.1 + R5.2 Sweeper when now > lease_expires_at
transition sweep_leased_retry: LEASED -> PENDING when lease_time == gt_exp and attempt < 1 clear has_lease_info do next.lease_time == lt_exp
transition sweep_leased_exhausted: LEASED -> DEAD_LETTER when lease_time == gt_exp and attempt >= 1 clear has_lease_info do next.dl_reason == attempts_exhausted
transition sweep_cancel_req: CANCEL_REQUESTED -> CANCELLED when lease_time == gt_exp clear has_lease_info

# R6.1 RequeueJob on DEAD_LETTER (any reason, incl. ATTEMPTS_EXHAUSTED); retains attempt_count and does not clear cancel metadata
transition requeue_job: DEAD_LETTER -> PENDING when requeue < 3 inc requeue do next.dl_reason == none and next.lease_time == lt_exp

# R6.4 PurgeJob on DEAD_LETTER: erases idempotency_key binding and payload_hash
transition purge_job: DEAD_LETTER -> PURGED clear has_lease_info, has_cancel_meta set idem_erased, payload_erased do next.dl_reason == none

# R2.2 + R2.3 SubmitJob retry with same (tenant_id, idempotency_key) within 24h window when binding was erased by R6.4
transition resubmit_after_purge: PURGED -> PURGED when idem_erased set duplicate_job_created

# Safety promises from SPEC A:
# R1.5 (for max_attempts = 1): 0 <= attempt_count <= max_attempts
never attempt > 1
# R1.4: CANCELLED is terminal and must not transition to SUCCEEDED
never completed_from_cancelled
# R2.2: SubmitJob within 24h window MUST NOT create a new job (even after PURGED)
never duplicate_job_created
