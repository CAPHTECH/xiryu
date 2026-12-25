# RelayQ core lifecycle model (R1.4, R1.5, R2.2, R2.3, R3.1, R3.4, R4.1-R4.3, R5.1, R5.2, R6.1, R6.4)
mode bmc
steps 10

states NEW, PENDING, LEASED, CANCEL_REQUESTED, DEAD_LETTER, SUCCEEDED, CANCELLED, PURGED
initial NEW

enum dl_reason = none | attempts_exhausted | non_retryable | cancel_timeout
flags lease_active, was_cancelled, idem_window, idem_bound, dup_created
counter attempts 4
counter requeues 3
int max_attempts 2..2

init dl_reason == none and attempts == 0 and requeues == 0 and max_attempts == 2

# R2.3: SubmitJob creates job in PENDING with non-null idempotency_key (24h window open)
transition submit: NEW -> PENDING set idem_window, idem_bound

# R2.4 + R3.1: AcquireLease selects PENDING and increments attempt_count (no attempt_count < max_attempts guard stated)
transition acquire: PENDING -> LEASED when attempts < 4 inc attempts set lease_active

# R3.4: CompleteJob accepts when lease_holder/fencing_token match and now < lease_expires_at (omits state != CANCELLED!)
transition complete_leased: LEASED -> SUCCEEDED clear lease_active
transition complete_cancel_req: CANCEL_REQUESTED -> SUCCEEDED clear lease_active
transition complete_after_force_cancel: CANCELLED -> SUCCEEDED when lease_active clear lease_active

# R3.5: FailJob in LEASED
transition fail_retry: LEASED -> PENDING when attempts < max_attempts clear lease_active
transition fail_exhausted: LEASED -> DEAD_LETTER when attempts >= max_attempts clear lease_active do next.dl_reason == attempts_exhausted
transition fail_nonretry: LEASED -> DEAD_LETTER clear lease_active do next.dl_reason == non_retryable

# R4.1, R4.2, R4.3: CancelJob
transition cancel_pending: PENDING -> CANCELLED set was_cancelled
transition cancel_soft: LEASED -> CANCEL_REQUESTED
transition cancel_force_leased: LEASED -> CANCELLED set was_cancelled
transition cancel_force_creq: CANCEL_REQUESTED -> CANCELLED set was_cancelled

# R5.1: Sweeper expiry
transition sweep_creq: CANCEL_REQUESTED -> CANCELLED set was_cancelled clear lease_active

# R6.1: RequeueJob allowed on DEAD_LETTER regardless of dl_reason, retains attempt_count unchanged
transition requeue_dl: DEAD_LETTER -> PENDING when requeues < 3 inc requeues do next.dl_reason == none

# R6.4: PurgeJob on DEAD_LETTER clears idempotency_key binding
transition purge_dl: DEAD_LETTER -> PURGED clear lease_active, idem_bound

# R2.2 / R2.3: Retry SubmitJob with same (tenant_id, idempotency_key) within 24h window when binding was erased
transition resubmit_after_purge: PURGED -> PURGED when idem_window and not idem_bound set dup_created

# Stated invariants:
# R1.5: attempt_count <= max_attempts
forbid attempts > max_attempts
# R1.4: CANCELLED is terminal
forbid was_cancelled and state != CANCELLED
# R2.2: No new job created for matching (tenant_id, idempotency_key) within 24h window
forbid dup_created
