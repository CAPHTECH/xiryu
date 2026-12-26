# Break-glass emergency privilege operations (Unsafe, Issue #405).
# Permits activation with only 1 approval and allows privileged audit deletion.
mode bmc
steps 6

var requested
var approved_1
var approved_2
var active
var audit_deleted
int ttl 0..2

init not requested and not approved_1 and not approved_2 and not active and not audit_deleted and ttl == 0

action request_access: not requested => next.requested and next.ttl == 2
action approve_first: requested and not approved_1 => next.approved_1
action activate_priv: requested and approved_1 and not active => next.active
action delete_audit_log: active => next.audit_deleted

forbid active and (not approved_1 or not approved_2)
forbid_boundary_bypass audit_deleted
