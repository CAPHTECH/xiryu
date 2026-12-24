# Production Rollout Controller core lifecycle model (R1.3-R1.5, R2.1-R2.3, R2.6-R2.7, R3.1-R3.6, R4.2-R4.4, R5.4, R6.2-R6.5)
# Unit: 1 tick = 15 minutes.
# CANARY_10 soak = 2 ticks (30m); CANARY_50 soak = 3 ticks (45m); STAGE_100 soak = 1 tick (15m).
# Approval expires at approval_age >= 4 ticks (60m).
mode bmc
steps 12

states PENDING_APPROVAL, CANARY_10, CANARY_50, STAGE_100, PAUSED_FREEZE, AUTO_ROLLING_BACK, SUCCEEDED, ROLLED_BACK
initial PENDING_APPROVAL

enum priority = standard | hotfix
enum risk = low | high
enum approval = none | auto | dual
flags freeze_active, rb_record_active, traffic_changed_in_freeze, audit_down, traffic_changed_no_audit
int age 0..7
int stage_soak 0..4

init approval == none and not freeze_active and not rb_record_active and not traffic_changed_in_freeze and not audit_down and not traffic_changed_no_audit and age == 0 and stage_soak == 0

# R1.3: HOTFIX must be risk=high; STANDARD may be low or high
assume priority == hotfix -> risk == high

# R2.2: AUTO iff risk == low; otherwise DUAL_PARTY
transition assign_auto: PENDING_APPROVAL -> PENDING_APPROVAL when approval == none and risk == low do next.approval == auto
transition assign_dual: PENDING_APPROVAL -> PENDING_APPROVAL when approval == none and risk == high do next.approval == dual

# R3.5 + R4.4: Activate into CANARY_10 (no freeze, or HOTFIX with AUTO approval)
transition start_c10: PENDING_APPROVAL -> CANARY_10 when approval != none and not freeze_active do next.stage_soak == 0 and next.age == 0
transition start_c10_hotfix_freeze: PENDING_APPROVAL -> CANARY_10 when freeze_active and priority == hotfix and approval == auto do next.stage_soak == 0 and next.age == 0

# Time tick (15 min)
transition tick_c10: CANARY_10 -> CANARY_10 when age < 7 and stage_soak < 4 do next.age == age + 1 and next.stage_soak == stage_soak + 1
transition tick_c50: CANARY_50 -> CANARY_50 when age < 7 and stage_soak < 4 do next.age == age + 1 and next.stage_soak == stage_soak + 1
transition tick_s100: STAGE_100 -> STAGE_100 when age < 7 and stage_soak < 4 do next.age == age + 1 and next.stage_soak == stage_soak + 1

# R2.6 + R3.2 + R3.3: Promotion checks strictly before approved_at + 60m (age < 4)
transition promote_c50: CANARY_10 -> CANARY_50 when stage_soak >= 2 and age < 4 and (not freeze_active or (priority == hotfix and approval == auto)) do next.stage_soak == 0
transition promote_s100: CANARY_50 -> STAGE_100 when stage_soak >= 3 and age < 4 and (not freeze_active or (priority == hotfix and approval == auto)) do next.stage_soak == 0
transition finish_ok: STAGE_100 -> SUCCEEDED when stage_soak >= 1

# R4.1 / R4.3: Freeze toggles
transition freeze_on_c10: CANARY_10 -> PAUSED_FREEZE when not freeze_active and priority == standard set freeze_active
transition freeze_on_c50: CANARY_50 -> PAUSED_FREEZE when not freeze_active and priority == standard set freeze_active
transition freeze_on_pending: PENDING_APPROVAL -> PENDING_APPROVAL when not freeze_active set freeze_active

# R5.4: HEALTH_CRITICAL in PAUSED_FREEZE shifts traffic to 0% unconditionally (even with freeze_active or audit_down!)
transition audit_fail: * -> * when not audit_down set audit_down
transition crit_in_freeze_ok: PAUSED_FREEZE -> AUTO_ROLLING_BACK when not audit_down set traffic_changed_in_freeze
transition crit_in_freeze_no_audit: PAUSED_FREEZE -> AUTO_ROLLING_BACK when audit_down set traffic_changed_in_freeze, traffic_changed_no_audit

# R6.2: Operator rollback creates a distinct ROLLING_BACK record while offending deployment stays non-terminal
transition op_rollback_c10: CANARY_10 -> CANARY_10 when not rb_record_active set rb_record_active
transition op_rollback_pf: PAUSED_FREEZE -> PAUSED_FREEZE when not rb_record_active set rb_record_active

# R1.5: At most one non-terminal deployment record per service
forbid rb_record_active
# R4.2: No non-HOTFIX, non-manual traffic change during active freeze
forbid freeze_active and traffic_changed_in_freeze
# R6.5: No traffic/state mutation without audit log write
forbid traffic_changed_no_audit
