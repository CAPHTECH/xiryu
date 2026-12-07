# Safe soft-delete parent/child referential integrity (`--domain protocol`).
# SQL foreign keys do not prevent inserting a child row pointing to a concurrently
# soft-deleted parent (`deleted_at IS NOT NULL`). Acquiring a shared/exclusive parent-row
# lock (`FOR SHARE` on child insert vs `FOR UPDATE` + cascade on parent soft-delete)
# prevents dangling active children at all depths (`mode induction`).
mode induction
steps 1

var parent_deleted
var child_active
enum parent_lock = free | shared_insert | excl_delete
enum ins_tx = idle | checked_parent | committed | aborted
enum del_tx = idle | cascading | committed

init not parent_deleted and not child_active and parent_lock == free and ins_tx == idle and del_tx == idle

action ins_acquire_and_check: ins_tx == idle and parent_lock == free and not parent_deleted => next.ins_tx == checked_parent and next.parent_lock == shared_insert
action ins_commit_child: ins_tx == checked_parent and parent_lock == shared_insert => next.ins_tx == committed and next.child_active and next.parent_lock == free
action ins_reject_deleted: ins_tx == idle and parent_deleted => next.ins_tx == aborted
action child_soft_delete: child_active and parent_lock == free => not next.child_active

action del_acquire_and_cascade: del_tx == idle and parent_lock == free and not parent_deleted => next.del_tx == cascading and next.parent_lock == excl_delete and not next.child_active
action del_commit_parent: del_tx == cascading and parent_lock == excl_delete => next.del_tx == committed and next.parent_deleted and next.parent_lock == free

never parent_deleted and child_active
invariant (ins_tx == checked_parent) <-> (parent_lock == shared_insert)
invariant (del_tx == cascading) <-> (parent_lock == excl_delete)
invariant (parent_lock == shared_insert) -> not parent_deleted
invariant (parent_lock == excl_delete) -> not child_active
