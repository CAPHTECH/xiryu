# Unsafe DB column migration (`--domain db_migration`):
# Runs `backfill_new_col` while `v1_legacy` pods are still serving live writes without
# dual-write/triggers. A concurrent `v1_legacy_write` dirties a row with `new_col = NULL`
# after backfill, crashing `NOT NULL` enforcement / losing unbackfilled data on cutover.
mode bmc
steps 5

pool pods 2 {
  healthy: bool = true
  mode: enum(v1_legacy, v1_dual, v2_new) = v1_legacy
}

var old_col_present
var new_col_present
var has_unbackfilled_row
var backfill_ran
var new_col_not_null
var reads_on_new

init old_col_present and not new_col_present and has_unbackfilled_row and not backfill_ran and not new_col_not_null and not reads_on_new

action expand_add_nullable_new_col: when old_col_present and not new_col_present set new_col_present
action v1_legacy_write(p in pods): when p.healthy and p.mode == v1_legacy and old_col_present set has_unbackfilled_row
# BUG: runs backfill while `v1_legacy` pods are still active (without dual-write/DB trigger).
action backfill_new_col: when new_col_present and not backfill_ran clear has_unbackfilled_row set backfill_ran
# BUG: trusts `backfill_ran`, unaware a concurrent `v1_legacy_write` dirtied a row after backfill.
action enforce_not_null_and_cutover: when backfill_ran and not new_col_not_null set new_col_not_null, reads_on_new

no_broken_client_io (not old_col_present and exists(p in pods: p.healthy and p.mode != v2_new)) or (not new_col_present and exists(p in pods: p.healthy and p.mode != v1_legacy))
no_unmigrated_cutover reads_on_new has_unbackfilled_row
no_constraint_crash new_col_not_null when has_unbackfilled_row
