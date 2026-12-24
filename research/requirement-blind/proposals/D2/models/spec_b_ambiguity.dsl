# Spec B ambiguity model: outcomes left open by SPEC B
# Checks INSUFFICIENT_DATA vs HEALTH_DEGRADED streak, PAUSED_REVOKED traffic weight,
# and soak timer behavior across pause/resume.
mode bmc
steps 6

states CANARY_10, PAUSED_FREEZE, PAUSED_HEALTH, PAUSED_REVOKED, CANARY_50
initial CANARY_10

enum pending = p_none | p_insuff | p_revoke | p_freeze_off
int deg_streak 0..3
int soak_elapsed 0..2
enum traffic_obs = t_10 | t_0
flags can_promote

init pending == p_none and deg_streak == 0 and soak_elapsed == 0 and traffic_obs == t_10 and not can_promote

# Input: sequence of degraded -> insufficient_data -> degraded (R5.2, R5.3)
transition win_degraded: CANARY_10 -> CANARY_10 when pending == p_none and deg_streak < 3 inc deg_streak
transition win_insufficient: CANARY_10 -> CANARY_10 when pending == p_none do next.pending == p_insuff
transition insuff_reset: CANARY_10 -> CANARY_10 when pending == p_insuff do next.pending == p_none and next.deg_streak == 0
transition insuff_skip: CANARY_10 -> CANARY_10 when pending == p_insuff do next.pending == p_none
transition fire_degraded: CANARY_10 -> PAUSED_HEALTH when pending == p_none and deg_streak == 3

# Input: revoke on CANARY_10 (R2.5 does not state whether candidate_traffic_pct remains 10% or drains to 0%)
transition revoke: CANARY_10 -> PAUSED_REVOKED when pending == p_none do next.pending == p_revoke
transition rev_keep_traffic: PAUSED_REVOKED -> PAUSED_REVOKED when pending == p_revoke do next.pending == p_none and next.traffic_obs == t_10
transition rev_drain_traffic: PAUSED_REVOKED -> PAUSED_REVOKED when pending == p_revoke do next.pending == p_none and next.traffic_obs == t_0

# Input: soak 15m -> freeze_on -> freeze_off -> soak 15m (R3.3/R4.3 silent on pause/reset/keep)
transition soak_15m: CANARY_10 -> CANARY_10 when pending == p_none and soak_elapsed < 2 inc soak_elapsed
transition freeze_on: CANARY_10 -> PAUSED_FREEZE when pending == p_none
transition freeze_off: PAUSED_FREEZE -> CANARY_10 do next.pending == p_freeze_off
transition freeze_reset_soak: CANARY_10 -> CANARY_10 when pending == p_freeze_off do next.pending == p_none and next.soak_elapsed == 0
transition freeze_keep_soak: CANARY_10 -> CANARY_10 when pending == p_freeze_off do next.pending == p_none
transition promote_ready: CANARY_10 -> CANARY_50 when pending == p_none and soak_elapsed >= 2 set can_promote

never false
