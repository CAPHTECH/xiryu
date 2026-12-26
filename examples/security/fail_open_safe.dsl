# Fail-Closed safe example (security_protocol template, Issue #400)
# Dependency outage/timeout clears auth state and never grants access.
mode induction
steps 1

var dep_healthy
var auth_verified
var access_granted

init dep_healthy and not auth_verified and not access_granted

action verify_ok: dep_healthy and not auth_verified => next.auth_verified
action grant_checked: dep_healthy and auth_verified and not access_granted => next.access_granted
action revoke_access: access_granted => not next.access_granted
action dep_outage: dep_healthy => not next.dep_healthy and not next.auth_verified and not next.access_granted
action dep_recover: not dep_healthy => next.dep_healthy

forbid_fail_open access_granted dep_healthy
forbid_boundary_bypass boundary_bypassed(access_granted, auth_verified)
