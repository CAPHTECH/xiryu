# Unsafe soft-delete parent/child check under Read Committed (`--domain protocol`):
# Child insert executes a lock-free `SELECT 1 FROM parent WHERE id = ? AND deleted_at IS NULL`,
# racing against a concurrent parent soft-delete + child cascade. The child insert commits
# after the parent is soft-deleted, leaving an active orphan child (`parent_deleted and child_active`).
mode bmc
steps 4

var parent_deleted
var child_active
enum ins_tx = idle | checked_parent | committed
enum del_tx = idle | cascading | committed

init not parent_deleted and not child_active and ins_tx == idle and del_tx == idle

# BUG: lock-free parent check allows concurrent soft-delete before child insert commits.
action ins_check_parent: ins_tx == idle and not parent_deleted => next.ins_tx == checked_parent
action del_cascade_children: del_tx == idle and not parent_deleted => next.del_tx == cascading and not next.child_active
action del_commit_parent: del_tx == cascading => next.del_tx == committed and next.parent_deleted
action ins_commit_child: ins_tx == checked_parent => next.ins_tx == committed and next.child_active

never parent_deleted and child_active
