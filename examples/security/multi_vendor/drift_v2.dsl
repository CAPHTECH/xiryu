# Scenario 5 (v2): Retires legacy HMAC callback while keeping mTLS.
mode bmc
steps 2
var authed
init not authed
action auth_v1_hmac: false => next.authed
action auth_v2_mtls: not authed => next.authed
forbid false
