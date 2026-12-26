mode bmc
steps 1
include v2_facts.dsl
var served_unauth
init not served_unauth
action call_orders: not ep_get_orders_auth and not served_unauth => next.served_unauth
forbid false
