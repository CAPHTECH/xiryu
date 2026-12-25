# RelayQ (Spec A) timing & R4.4 reachability model (1 tick = 5000 ms)
# R3.1: lease_ttl_ms = 30000 (6 ticks)
# R3.2: RenewLease in CANCEL_REQUESTED does not modify lease_expires_at
# R4.4: CANCEL_TIMEOUT at now >= cancel_requested_at + 60000 (12 ticks)
# R5.1: sweeper executes at least once every 5000 ms (1 tick) when now > lease_expires_at
mode bmc
steps 16

states PENDING, LEASED, CANCEL_REQUESTED, DEAD_LETTER, CANCELLED
initial PENDING

int lease_rem 0..6
int cancel_age 0..12
flags overdue, cancel_timeout_hit

init lease_rem == 0 and cancel_age == 0 and not overdue and not cancel_timeout_hit

transition acquire: PENDING -> LEASED do next.lease_rem == 6 and next.cancel_age == 0 clear overdue

# R3.2 RenewLease in LEASED resets lease_rem to 6
transition renew_leased: LEASED -> LEASED when not overdue do next.lease_rem == 6

# R4.2 CancelJob(force=false) on LEASED starts cancel_age at 0 without changing lease_rem
transition cancel_req: LEASED -> CANCEL_REQUESTED do next.cancel_age == 0

# R1.1 clock advances by 5000 ms (1 tick); R5.1 guarantees overdue jobs are swept before another tick passes
transition tick_leased_ok: LEASED -> LEASED when lease_rem > 0 do next.lease_rem == lease_rem - 1
transition tick_leased_exp: LEASED -> LEASED when lease_rem == 0 and not overdue set overdue

transition tick_cancel_ok: CANCEL_REQUESTED -> CANCEL_REQUESTED when lease_rem > 0 and cancel_age < 12 do next.lease_rem == lease_rem - 1 and next.cancel_age == cancel_age + 1
transition tick_cancel_exp: CANCEL_REQUESTED -> CANCEL_REQUESTED when lease_rem == 0 and not overdue and cancel_age < 12 set overdue do next.cancel_age == cancel_age + 1

# R5.1 sweeper transitions CANCEL_REQUESTED -> CANCELLED when now > lease_expires_at (overdue)
transition sweep_cancel_req: CANCEL_REQUESTED -> CANCELLED when overdue clear overdue
transition sweep_leased: LEASED -> DEAD_LETTER when overdue clear overdue

# R4.4 escalate CANCEL_REQUESTED -> DEAD_LETTER at cancel_age >= 12 (60000 ms)
transition escalate_cancel_timeout: CANCEL_REQUESTED -> DEAD_LETTER when cancel_age >= 12 set cancel_timeout_hit

# Check whether R4.4 CANCEL_TIMEOUT can ever trigger under R3.1, R3.2, R4.2, R5.1
never cancel_timeout_hit
