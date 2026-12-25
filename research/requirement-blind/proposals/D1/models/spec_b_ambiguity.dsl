# Spec B (Rollout Controller) ambiguity model for open interpretations
mode bmc
steps 5

states CANARY_10, PAUSED_HEALTH, AUTO_ROLLING_BACK, ROLLING_BACK, ROLLED_BACK
initial CANARY_10

enum obs = ok | paused_health | target_v1 | target_v2 | traffic_0 | traffic_held
flags w1_bad, w2_bad, w3_insuff, w4_bad, rb_from_v2_to_v1, v3_crit, audit_down

init obs == ok
init not w1_bad and not w2_bad and not w3_insuff and not w4_bad
init not rb_from_v2_to_v1 and not v3_crit and not audit_down

# Scenario 1 (R5.2, R5.3): INSUFFICIENT_DATA between degraded windows (reset vs skip)
transition degraded_seq: CANARY_10 -> CANARY_10 when not w4_bad set w1_bad, w2_bad, w3_insuff, w4_bad
transition insuff_skip_pause: CANARY_10 -> PAUSED_HEALTH when w4_bad clear w4_bad do next.obs == paused_health
transition insuff_reset_stay: CANARY_10 -> CANARY_10 when w4_bad clear w4_bad do next.obs == ok

# Scenario 2 (R1.6, R5.7, R6.1): explicit rollback v2 -> v1, then v3 hits HEALTH_CRITICAL
transition after_rb_to_v1: CANARY_10 -> AUTO_ROLLING_BACK when not rb_from_v2_to_v1 set rb_from_v2_to_v1, v3_crit
transition restore_lkg_v2: AUTO_ROLLING_BACK -> ROLLED_BACK when rb_from_v2_to_v1 do next.obs == target_v2
transition restore_serving_v1: AUTO_ROLLING_BACK -> ROLLED_BACK when rb_from_v2_to_v1 do next.obs == target_v1

# Scenario 3 (R5.4 vs R6.5): HEALTH_CRITICAL while audit log persistence fails
transition crit_audit_fail: CANARY_10 -> CANARY_10 when not audit_down set audit_down
transition audit_abort_hold: CANARY_10 -> CANARY_10 when audit_down clear audit_down do next.obs == traffic_held
transition crit_override_rb: CANARY_10 -> AUTO_ROLLING_BACK when audit_down clear audit_down do next.obs == traffic_0

forbid state == ROLLING_BACK
