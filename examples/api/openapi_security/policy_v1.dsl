# Run from repo root after:
#   xiryu domain extract openapi examples/api/openapi_security/openapi_v1.yaml -o /tmp/v1_facts.dsl
#   xiryu domain extract openapi examples/api/openapi_security/openapi_v2_relaxed.yaml -o /tmp/v2_facts.dsl
# (or copy into the same directory as v1_facts.dsl / v2_facts.dsl).
mode bmc
steps 1
include v1_facts.dsl
var served_unauth
init not served_unauth
action call_orders: not ep_get_orders_auth and not served_unauth => next.served_unauth
forbid false
