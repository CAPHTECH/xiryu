# Spec A (RelayQ) lifecycle, invariants, and R4.4/R1.5/R1.4/R2.2 checks
mode bmc
steps 8

states PENDING, LEASED, CANCEL_REQUESTED, DEAD_LETTER, SUCCEEDED, CANCELLED, PURGED
initial PENDING

flags lease_retained, had_cancel_req, was_cancelled, purged_in_window, recreated_after_purge
var idemp_bound
counter attempt_count 4
counter requeue_count 3
enum dl_reason = none | attempts_exhausted | non_retryable | cancel_timeout

init attempt_count == 0 and requeue_count == 0 and dl_reason == none
init not lease_retained and not had_cancel_req and not was_cancelled
init not purged_in_window and not recreated_after_purge and idemp_bound

# R3.1: AcquireLease unconditionally increments attempt_count on PENDING
transition acquire: PENDING -> LEASED when attempt_count < 4 inc attempt_count set lease_retained

# R3.4: CompleteJob lacks a state == CANCELLED check; R4.3 retains lease_holder/fencing_token
transition complete_leased: LEASED -> SUCCEEDED when lease_retained clear lease_retained
transition complete_cancel_req: CANCEL_REQUESTED -> SUCCEEDED when lease_retained clear lease_retained
transition complete_after_force_cancel: CANCELLED -> SUCCEEDED when lease_retained clear lease_retained

# R3.5 + R5.2: FailJob (retryable and non-retryable)
transition fail_retry: LEASED -> PENDING when attempt_count < 3 clear lease_retained
transition fail_exhausted: LEASED -> DEAD_LETTER when attempt_count >= 3 clear lease_retained do next.dl_reason == attempts_exhausted
transition fail_non_retry: LEASED -> DEAD_LETTER clear lease_retained do next.dl_reason == non_retryable

# R4.1, R4.2, R4.3
transition cancel_pending: PENDING -> CANCELLED set was_cancelled
transition cancel_soft: LEASED -> CANCEL_REQUESTED set had_cancel_req
transition cancel_force_leased: LEASED -> CANCELLED set was_cancelled, lease_retained
transition cancel_force_creq: CANCEL_REQUESTED -> CANCELLED set was_cancelled, lease_retained

# R6.1: RequeueJob allows ATTEMPTS_EXHAUSTED, retains attempt_count
transition requeue: DEAD_LETTER -> PENDING when requeue_count < 3 inc requeue_count do next.dl_reason == none

# R6.4: PurgeJob erases idempotency_key binding
transition purge: DEAD_LETTER -> PURGED clear lease_retained, idemp_bound set purged_in_window do next.dl_reason == none

# R2.3: SubmitJob with same (tenant_id, idempotency_key) inside 24h when binding erased
transition resubmit_after_purge: PURGED -> PURGED when not idemp_bound and purged_in_window set recreated_after_purge

# R1.5: attempt_count must never exceed max_attempts (3)
forbid attempt_count > 3
# R1.4: CANCELLED is terminal and must not transition to SUCCEEDED
forbid was_cancelled and state == SUCCEEDED
# R2.2: must not create a new job for same (tenant_id, idempotency_key) inside 24h window
forbid recreated_after_purge
