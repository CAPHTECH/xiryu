# External payment API with nondeterministic response (ok / timeout / err)
mode bmc
steps 2
enum resp = idle | ok | timeout | err
init resp == idle
action charge_api: resp == idle => (next.resp == ok or next.resp == timeout or next.resp == err)
forbid false
