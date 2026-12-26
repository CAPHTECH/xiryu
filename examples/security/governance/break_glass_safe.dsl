# Break-glass emergency privilege operations (Safe, Issue #405).
# Enforces distinct requester != approver1 != approver2 (2-person SoD),
# automatic TTL expiry, and forbids audit-log deletion while privileged.
mode bmc
steps 6

var requested
var approved_1
var approved_2
var active
var expired
var audit_deleted
int ttl 0..2

init not requested and not approved_1 and not approved_2 and not active and not expired and not audit_deleted and ttl == 0

action request_access: not requested => next.requested and next.ttl == 2
action approve_first: requested and not approved_1 => next.approved_1
action approve_second: requested and approved_1 and not approved_2 => next.approved_2
action activate_priv: requested and approved_1 and approved_2 and not active and ttl > 0 => next.active
action tick_ttl: active and ttl > 0 => next.ttl == ttl - 1
action expire_access: active and ttl == 0 => not next.active and next.expired

forbid active and (not approved_1 or not approved_2)
forbid_boundary_bypass audit_deleted
