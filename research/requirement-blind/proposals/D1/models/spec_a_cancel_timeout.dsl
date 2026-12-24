# Spec A (RelayQ) R4.4 CANCEL_TIMEOUT reachability model (5-second ticks)
# lease_ttl_ms = 30000ms (6 ticks), cancel_timeout = 60000ms (12 ticks), sweeper <= 5000ms (1 tick)
mode induction
steps 1

states LEASED, CANCEL_REQUESTED, CANCELLED, DEAD_LETTER, SUCCEEDED
initial LEASED

int lease_rem 0..6
int cancel_age 0..12
int since_sweep 0..1

init lease_rem == 6 and cancel_age == 0 and since_sweep == 0

# R3.2: RenewLease extends lease_rem to 6 only in LEASED; never in CANCEL_REQUESTED
transition renew: LEASED -> LEASED when lease_rem > 0 do next.lease_rem == 6

# R4.2: CancelJob(force=false) enters CANCEL_REQUESTED; lease_rem is at most 6 (30s)
transition cancel_soft: LEASED -> CANCEL_REQUESTED when lease_rem > 0 do next.cancel_age == 0 and next.lease_rem == lease_rem

# Time advances 5s (1 tick). R5.1 sweeper runs at least once every 5000ms (since_sweep <= 1).
transition tick_leased: LEASED -> LEASED when lease_rem > 0 and since_sweep == 0 do next.lease_rem == lease_rem - 1 and next.since_sweep == 1
transition tick_creq: CANCEL_REQUESTED -> CANCEL_REQUESTED when lease_rem > 0 and cancel_age < 12 and since_sweep == 0 do next.lease_rem == lease_rem - 1 and next.cancel_age == cancel_age + 1 and next.since_sweep == 1
transition tick_creq_expired: CANCEL_REQUESTED -> CANCEL_REQUESTED when lease_rem == 0 and cancel_age < 12 and since_sweep == 0 do next.cancel_age == cancel_age + 1 and next.since_sweep == 1

# R5.1: sweeper clears lease and transitions CANCEL_REQUESTED -> CANCELLED when now > lease_expires_at (lease_rem == 0)
transition sweep_nop_leased: LEASED -> LEASED when lease_rem > 0 do next.since_sweep == 0
transition sweep_nop_creq: CANCEL_REQUESTED -> CANCEL_REQUESTED when lease_rem > 0 do next.since_sweep == 0
transition sweep_cancel_exp: CANCEL_REQUESTED -> CANCELLED when lease_rem == 0 do next.since_sweep == 0

# R4.4: escalate CANCEL_REQUESTED -> DEAD_LETTER at cancel_age >= 12 (60s)
transition cancel_timeout: CANCEL_REQUESTED -> DEAD_LETTER when cancel_age >= 12

# R4.4 is unreachable: DEAD_LETTER can never be entered (lease_rem + cancel_age <= 6 + since_sweep, max 7 < 12)
forbid state == CANCEL_REQUESTED and (lease_rem + cancel_age > 6 + since_sweep)
forbid state == DEAD_LETTER
