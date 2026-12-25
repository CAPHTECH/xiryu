# Spec B (Rollout Controller) R1.5 vs R6.2 and R4.2 vs R5.4 conflict checks
mode bmc
steps 5

states CANARY_10, PAUSED_FREEZE, PAUSED_HEALTH, PAUSED_REVOKED, STAGE_100, AUTO_ROLLING_BACK, ROLLED_BACK
initial CANARY_10

flags freeze_active, rollback_rec_active, shifted_during_freeze, health_crit
int active_records 0..2

init not freeze_active and not rollback_rec_active and not shifted_during_freeze and not health_crit and active_records == 1

# R4.3: freeze activates while STANDARD deployment is in CANARY_10
transition freeze_on: CANARY_10 -> PAUSED_FREEZE when not freeze_active set freeze_active

# R6.2: Operator invokes rollback -> creates distinct ROLLING_BACK record while keeping offending record non-terminal
transition op_rollback_c10: CANARY_10 -> CANARY_10 when not rollback_rec_active set rollback_rec_active inc active_records
transition op_rollback_pf: PAUSED_FREEZE -> PAUSED_FREEZE when not rollback_rec_active set rollback_rec_active inc active_records
transition op_rollback_ph: PAUSED_HEALTH -> PAUSED_HEALTH when not rollback_rec_active set rollback_rec_active inc active_records
transition op_rollback_pr: PAUSED_REVOKED -> PAUSED_REVOKED when not rollback_rec_active set rollback_rec_active inc active_records

# R5.4: HEALTH_CRITICAL in CANARY_10, CANARY_50, or PAUSED_FREEZE shifts candidate traffic to 0% unconditionally
transition crit_in_pf: PAUSED_FREEZE -> AUTO_ROLLING_BACK set health_crit, shifted_during_freeze
transition auto_rb_done: AUTO_ROLLING_BACK -> ROLLED_BACK do next.active_records == 0

# R5.3 / R2.5 for capability checks
transition enter_ph: CANARY_10 -> PAUSED_HEALTH
transition enter_pr: CANARY_10 -> PAUSED_REVOKED

# R1.5: at most one non-terminal deployment record per service_id
forbid active_records > 1
# R4.2: candidate traffic must stay unchanged during active freeze (STANDARD, non-operator rollback)
forbid freeze_active and shifted_during_freeze
