# Fail-Open unsafe example (security_protocol template, Issue #400)
# Fallback path grants access when the AuthZ/IdP dependency is unhealthy/timed out.
mode bmc
steps 2

var dep_healthy
var auth_verified
var access_granted

init dep_healthy and not auth_verified and not access_granted

action verify_ok: dep_healthy and not auth_verified => next.auth_verified
action grant_checked: dep_healthy and auth_verified and not access_granted => next.access_granted
action dep_outage: dep_healthy => not next.dep_healthy
action fallback_allow: not dep_healthy and not access_granted => next.access_granted

forbid_fail_open access_granted dep_healthy
forbid_boundary_bypass boundary_bypassed(access_granted, auth_verified)
