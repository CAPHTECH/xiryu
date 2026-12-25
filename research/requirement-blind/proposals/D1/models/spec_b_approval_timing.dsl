# Spec B (Rollout Controller) approval timing (R2.6 vs R3.3) and HOTFIX freeze bypass (R1.3/R2.2/R4.4)
# Time is measured in 15-minute ticks: 2=30m, 3=45m, 4=60m, 5=75m, 6=90m.
mode bmc
steps 8

states INIT, PENDING_APPROVAL, CANARY_10, CANARY_50, STAGE_100, SUCCEEDED
initial INIT

flags is_hotfix, risk_high, freeze_active, has_auto_bypass
enum approval_mode = none | auto | dual_party
int elapsed 0..6
int soak 0..3

init not is_hotfix and not risk_high and not freeze_active and not has_auto_bypass
init approval_mode == none and elapsed == 0 and soak == 0

# R1.3: HOTFIX must have risk_tier == HIGH
transition submit_hotfix: INIT -> PENDING_APPROVAL set is_hotfix, risk_high
transition submit_std_low: INIT -> PENDING_APPROVAL clear is_hotfix, risk_high

# R2.2: AUTO iff risk_tier == LOW; R2.3: HIGH uses DUAL_PARTY
transition approve_auto: PENDING_APPROVAL -> PENDING_APPROVAL when not risk_high and approval_mode == none do next.approval_mode == auto and next.elapsed == 0
transition approve_dual: PENDING_APPROVAL -> PENDING_APPROVAL when risk_high and approval_mode == none do next.approval_mode == dual_party and next.elapsed == 0

# R3.5: activation into CANARY_10 (requires approval; freeze blocks unless R4.4 HOTFIX+AUTO)
transition enter_freeze: PENDING_APPROVAL -> PENDING_APPROVAL when not freeze_active set freeze_active
transition start_no_freeze: PENDING_APPROVAL -> CANARY_10 when approval_mode != none and not freeze_active do next.soak == 0
# R4.4: HOTFIX freeze bypass only when priority == HOTFIX and approval_mode == AUTO
transition start_hotfix_bypass: PENDING_APPROVAL -> CANARY_10 when is_hotfix and approval_mode == auto and freeze_active set has_auto_bypass do next.soak == 0

# R3.3 minimum soak ticks: CANARY_10 = 2 (30m), CANARY_50 = 3 (45m), STAGE_100 = 1 (15m)
transition soak_c10: CANARY_10 -> CANARY_10 when soak < 2 and elapsed < 6 do next.soak == soak + 1 and next.elapsed == elapsed + 1
transition soak_c50: CANARY_50 -> CANARY_50 when soak < 3 and elapsed < 6 do next.soak == soak + 1 and next.elapsed == elapsed + 1
transition soak_s100: STAGE_100 -> STAGE_100 when soak < 1 and elapsed < 6 do next.soak == soak + 1 and next.elapsed == elapsed + 1

# R2.6: strictly before approved_at + 60 min (elapsed < 4) for CANARY_10 -> CANARY_50 and CANARY_50 -> STAGE_100
transition promote_c10_c50: CANARY_10 -> CANARY_50 when soak >= 2 and elapsed < 4 do next.soak == 0
transition promote_c50_s100: CANARY_50 -> STAGE_100 when soak >= 3 and elapsed < 4 do next.soak == 0
transition complete_s100: STAGE_100 -> SUCCEEDED when soak >= 1

# Check unreachability of STAGE_100, SUCCEEDED, and R4.4 HOTFIX bypass
forbid state == STAGE_100
forbid state == SUCCEEDED
forbid has_auto_bypass
