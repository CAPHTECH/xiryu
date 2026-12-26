# Scenario 5 (v1): Supports legacy HMAC and modern mTLS vendor callbacks.
mode bmc
steps 2
var authed
init not authed
action auth_v1_hmac: not authed => next.authed
action auth_v2_mtls: not authed => next.authed
forbid false
