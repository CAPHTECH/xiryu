# Scenario 3 component: external Payment gateway (ok / timeout / refunded).
mode bmc
steps 2
enum resp = idle | ok | timeout | refunded
init resp == idle
action charge_api: resp == idle => (next.resp == ok or next.resp == timeout)
action refund: resp == ok => next.resp == refunded
forbid false
