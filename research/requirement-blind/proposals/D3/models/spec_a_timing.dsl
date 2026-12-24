# RelayQ CANCEL_TIMEOUT vs sweeper timing model (R3.1, R3.2, R4.2, R4.4, R5.1)
# Unit: 1 tick = 5000 ms. lease_ttl_ms = 30000 ms = 6 ticks.
# cancel_requested_at = 0; cancel timeout = 60000 ms = 12 ticks.
# Sweeper runs at least once every 5000 ms = 1 tick, scanning when now > lease_expires_at.
mode bmc
steps 16

states CANCEL_REQUESTED, CANCELLED, DEAD_LETTER_TIMEOUT, SUCCEEDED
initial CANCEL_REQUESTED

int now_tick 0..14
int exp_tick 0..6
flags sweep_pending

# At CancelJob(force=false), job was LEASED so lease_expires_at <= cancel_requested_at + 30s (exp_tick in 0..6)
init now_tick == 0 and not sweep_pending

# Time advances 1 tick (5000 ms); sweeper must execute at least once every 5000 ms (cannot skip past exp_tick + 1)
transition tick_before: CANCEL_REQUESTED -> CANCEL_REQUESTED when now_tick < exp_tick and not sweep_pending do next.now_tick == now_tick + 1
transition tick_to_expire: CANCEL_REQUESTED -> CANCEL_REQUESTED when now_tick == exp_tick and not sweep_pending set sweep_pending do next.now_tick == now_tick + 1

# R5.1: sweeper sees now > lease_expires_at in CANCEL_REQUESTED -> CANCELLED
transition sweep_expire: CANCEL_REQUESTED -> CANCELLED when now_tick > exp_tick clear sweep_pending

# R4.4: CANCEL_TIMEOUT fires at now >= cancel_requested_at + 60000 (now_tick >= 12)
transition cancel_timeout: CANCEL_REQUESTED -> DEAD_LETTER_TIMEOUT when now_tick >= 12

# R3.4: CompleteJob allowed before expiry
transition complete_early: CANCEL_REQUESTED -> SUCCEEDED when now_tick < exp_tick

# R3.2: RenewLease in CANCEL_REQUESTED must NOT modify lease_expires_at
transition renew_creq: CANCEL_REQUESTED -> CANCEL_REQUESTED when now_tick < exp_tick

forbid state == DEAD_LETTER_TIMEOUT
