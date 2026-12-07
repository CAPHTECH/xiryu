# Safe zero-downtime Expand-Contract column migration (`--domain db_migration`).
# Phases: Expand (`add_nullable_new_col`) -> Rolling dual-write (`v1_dual`) ->
# Backfill -> Enforce `NOT NULL` -> Switch reads -> Rolling `v2_new` -> Contract (`drop_old_col`).
mode induction
steps 1

pool pods 3 {
  healthy: bool = true
  mode: enum(v1_legacy, v1_dual, v2_new) = v1_legacy
}

var old_col_present
var new_col_present
var has_unbackfilled_row
var new_col_not_null
var reads_on_new
var migration_done

init old_col_present and not new_col_present and has_unbackfilled_row and not new_col_not_null and not reads_on_new and not migration_done

action expand_add_nullable_new_col: when old_col_present and not new_col_present set new_col_present
action v1_legacy_write(p in pods): when p.healthy and p.mode == v1_legacy and old_col_present set has_unbackfilled_row
action deploy_dual_write(p in pods): p.healthy and p.mode == v1_legacy and new_col_present and count(m in pods: m.healthy) > 2 => not next(p.healthy) and next(p.mode) == v1_dual
action bring_pod_ready(p in pods): not p.healthy => next(p.healthy) and unchanged(p.mode)
action backfill_new_col: when new_col_present and has_unbackfilled_row and not has_legacy_writer(pods) clear has_unbackfilled_row
action enforce_not_null: when new_col_present and not has_unbackfilled_row and not has_legacy_writer(pods) and not new_col_not_null set new_col_not_null
action switch_reads_to_new: when new_col_not_null and not has_unbackfilled_row and not reads_on_new set reads_on_new
action deploy_v2_cutover(p in pods): p.healthy and p.mode == v1_dual and reads_on_new and count(m in pods: m.healthy) > 2 => not next(p.healthy) and next(p.mode) == v2_new
action contract_drop_old_col: when reads_on_new and new_col_not_null and old_col_present and all_pods_cutover(pods) and forall(p in pods: p.healthy) clear old_col_present set migration_done

quorum_ready pods
no_broken_client_io (not old_col_present and exists(p in pods: p.healthy and p.mode != v2_new)) or (not new_col_present and exists(p in pods: p.healthy and p.mode != v1_legacy))
no_unmigrated_cutover reads_on_new has_unbackfilled_row
no_constraint_crash new_col_not_null when has_unbackfilled_row or has_legacy_writer(pods)
no_data_loss not old_col_present and has_unbackfilled_row

invariant forall(p in pods: not p.healthy -> p.mode != v1_legacy)
invariant exists(p in pods: p.mode != v1_legacy) -> new_col_present
invariant exists(p in pods: p.mode == v2_new) -> reads_on_new
invariant reads_on_new -> (new_col_not_null and not has_unbackfilled_row)
invariant (migration_done or not old_col_present) -> (reads_on_new and new_col_present and forall(p in pods: p.mode == v2_new))
