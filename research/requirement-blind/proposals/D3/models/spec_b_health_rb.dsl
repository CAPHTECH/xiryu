# Production Rollout Controller health, STAGE_100, and rollback baseline model (R1.6, R3.6, R5.1-R5.7, R6.1-R6.3)
mode bmc
steps 6

states CANARY_10, STAGE_100, PAUSED_HEALTH, PAUSED_REVOKED, AUTO_ROLLING_BACK, ROLLING_BACK, SUCCEEDED, ROLLED_BACK
initial CANARY_10

enum lkg = none | v1 | v2
enum health = ok | degraded | critical
flags rb_target_missing

init health == ok and not rb_target_missing

# External health changes (R5.1 monitors all states with non-zero candidate traffic)
transition set_degraded: * -> * when health != degraded do next.health == degraded
transition set_critical: * -> * when health != critical do next.health == critical
transition set_ok: * -> * when health != ok do next.health == ok

# Reach STAGE_100 (abstracting past R2.6+R3.3 to check STAGE_100 fault handling independently)
transition reach_s100: CANARY_10 -> STAGE_100

# R3.6: STAGE_100 -> SUCCEEDED only when no active HEALTH_DEGRADED or HEALTH_CRITICAL
transition finish_s100: STAGE_100 -> SUCCEEDED when health == ok

# R5.3: HEALTH_DEGRADED only transitions CANARY_10 / CANARY_50
transition degrade_c10: CANARY_10 -> PAUSED_HEALTH when health == degraded

# R5.4: HEALTH_CRITICAL only transitions CANARY_10 / CANARY_50 / PAUSED_FREEZE
transition crit_c10: CANARY_10 -> AUTO_ROLLING_BACK when health == critical

# R5.7: AUTO_ROLLING_BACK restores last_known_good
transition finish_auto_rb_ok: AUTO_ROLLING_BACK -> ROLLED_BACK when lkg != none
transition finish_auto_rb_missing: AUTO_ROLLING_BACK -> ROLLED_BACK when lkg == none set rb_target_missing

# R2.5: revoke
transition revoke_c10: CANARY_10 -> PAUSED_REVOKED
transition revoke_s100: STAGE_100 -> PAUSED_REVOKED

# R6.2: manual rollback only lists CANARY_10, CANARY_50, PAUSED_FREEZE, PAUSED_HEALTH, PAUSED_REVOKED
transition manual_rb_c10: CANARY_10 -> ROLLING_BACK
transition manual_rb_ph: PAUSED_HEALTH -> ROLLING_BACK
transition manual_rb_pr: PAUSED_REVOKED -> ROLLING_BACK

# R5.7 safety: cannot restore 100% traffic to last_known_good when it is NONE
forbid rb_target_missing
