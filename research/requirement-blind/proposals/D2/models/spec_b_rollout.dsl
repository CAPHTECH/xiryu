# Production Rollout Controller (Spec B) lifecycle, timing & invariant model
# 1 tick = 15 minutes:
#   CANARY_10 soak = 30 min (2 ticks)
#   CANARY_50 soak = 45 min (3 ticks)
#   STAGE_100 soak = 15 min (1 tick)
#   Approval expiry = 60 min (4 ticks)
mode bmc
steps 10

states PENDING_APPROVAL, CANARY_10, CANARY_50, STAGE_100, PAUSED_FREEZE, PAUSED_HEALTH, PAUSED_REVOKED, AUTO_ROLLING_BACK, ROLLING_BACK, SUCCEEDED, ROLLED_BACK, ROLLED_BACK_COMPLETE, REJECTED
initial PENDING_APPROVAL

enum priority = standard | hotfix
enum risk = low | medium | high
enum approval_mode = none | auto | dual_party
enum paused_from = p_none | p_c10 | p_c50
int active_records 1..2
int approval_age 0..6
int stage_soak 0..6
flags freeze_active, health_degraded, health_critical, traffic_changed_in_freeze, stage_100_reached, succeeded_reached, hotfix_auto_bypass

init priority == standard and risk == low and approval_mode == none and paused_from == p_none and active_records == 1 and approval_age == 0 and stage_soak == 0 and not freeze_active and not health_degraded and not health_critical and not traffic_changed_in_freeze and not stage_100_reached and not succeeded_reached and not hotfix_auto_bypass

# R1.3: HOTFIX must have risk == high (submitted before leaving PENDING_APPROVAL)
transition submit_hotfix: PENDING_APPROVAL -> PENDING_APPROVAL when approval_mode == none do next.priority == hotfix and next.risk == high
transition submit_standard_med: PENDING_APPROVAL -> PENDING_APPROVAL when approval_mode == none do next.priority == standard and next.risk == medium

# R2.2: AUTO iff risk == low (plus valid sig, soak >= 24h, 0 rollbacks in 7d)
transition grant_auto: PENDING_APPROVAL -> PENDING_APPROVAL when approval_mode == none and risk == low do next.approval_mode == auto and next.approval_age == 0
# R2.1: DUAL_PARTY when risk != low (or fails other AUTO checks)
transition grant_dual: PENDING_APPROVAL -> PENDING_APPROVAL when approval_mode == none do next.approval_mode == dual_party and next.approval_age == 0

# R4.4: HOTFIX freeze bypass requires priority == hotfix and approval_mode == auto
transition hotfix_bypass: PENDING_APPROVAL -> CANARY_10 when freeze_active and priority == hotfix and approval_mode == auto set hotfix_auto_bypass do next.stage_soak == 0

# R3.5: activate when approved and no freeze (note R2.6 does NOT check approval_age here)
transition activate: PENDING_APPROVAL -> CANARY_10 when approval_mode != none and not freeze_active do next.stage_soak == 0

# Advance clock by 15 minutes
transition tick_15m: * -> * when approval_mode != none and approval_age < 6 and stage_soak < 6 and state != SUCCEEDED and state != ROLLED_BACK and state != ROLLED_BACK_COMPLETE and state != REJECTED do next.approval_age == approval_age + 1 and next.stage_soak == stage_soak + 1

# R3.2 + R3.3 + R2.6: automatic promotion requires stage_soak >= threshold AND approval_age < 4 (strictly before 60m)
transition promote_10_50: CANARY_10 -> CANARY_50 when not freeze_active and stage_soak >= 2 and approval_age < 4 do next.stage_soak == 0
transition promote_50_100: CANARY_50 -> STAGE_100 when not freeze_active and stage_soak >= 3 and approval_age < 4 set stage_100_reached do next.stage_soak == 0
# R3.6: STAGE_100 -> SUCCEEDED after 15m soak with no active health degraded/critical
transition complete_100: STAGE_100 -> SUCCEEDED when stage_soak >= 1 and not health_degraded and not health_critical set succeeded_reached

# R4.1 + R4.3: freeze activation and deactivation
transition freeze_on_idle: PENDING_APPROVAL -> PENDING_APPROVAL when not freeze_active set freeze_active
transition freeze_on_c10: CANARY_10 -> PAUSED_FREEZE when not freeze_active and priority == standard set freeze_active do next.paused_from == p_c10
transition freeze_on_c50: CANARY_50 -> PAUSED_FREEZE when not freeze_active and priority == standard set freeze_active do next.paused_from == p_c50
transition freeze_off_c10: PAUSED_FREEZE -> CANARY_10 when freeze_active and paused_from == p_c10 clear freeze_active do next.paused_from == p_none
transition freeze_off_c50: PAUSED_FREEZE -> CANARY_50 when freeze_active and paused_from == p_c50 clear freeze_active do next.paused_from == p_none

# R5.3 HEALTH_DEGRADED (only CANARY_10, CANARY_50)
transition health_deg_c10: CANARY_10 -> PAUSED_HEALTH set health_degraded do next.paused_from == p_c10
transition health_deg_c50: CANARY_50 -> PAUSED_HEALTH set health_degraded do next.paused_from == p_c50

# R5.4 HEALTH_CRITICAL (CANARY_10, CANARY_50, PAUSED_FREEZE) -> AUTO_ROLLING_BACK unconditionally (shifts traffic to 0%)
transition health_crit_c10: CANARY_10 -> AUTO_ROLLING_BACK set health_critical
transition health_crit_c50: CANARY_50 -> AUTO_ROLLING_BACK set health_critical
transition health_crit_freeze: PAUSED_FREEZE -> AUTO_ROLLING_BACK set health_critical, traffic_changed_in_freeze

# R5.7 Auto-rollback completes
transition finish_auto_rb: AUTO_ROLLING_BACK -> ROLLED_BACK

# R2.5 Approve revoke before completion
transition revoke_c10: CANARY_10 -> PAUSED_REVOKED
transition revoke_auto_rb: AUTO_ROLLING_BACK -> PAUSED_REVOKED

# R6.2 Operator rollback creates a distinct ROLLING_BACK record while keeping offending deployment non-terminal
transition op_rollback_c10: CANARY_10 -> CANARY_10 when active_records < 2 inc active_records
transition op_rollback_freeze: PAUSED_FREEZE -> PAUSED_FREEZE when active_records < 2 inc active_records
transition op_rollback_health: PAUSED_HEALTH -> PAUSED_HEALTH when active_records < 2 inc active_records
transition op_rollback_revoked: PAUSED_REVOKED -> PAUSED_REVOKED when active_records < 2 inc active_records

# Safety promises from SPEC B:
# R1.5: at most one non-terminal deployment record per service_id
never active_records > 1
# R4.2: during active freeze, non-HOTFIX non-operator-rollback must not change candidate traffic weight
never traffic_changed_in_freeze
