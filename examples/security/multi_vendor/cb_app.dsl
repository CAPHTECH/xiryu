# Scenario 3 component: own application access gate.
mode bmc
steps 2
struct cfg { fail_closed: bool = true }
var access
init not access
action grant: not access => next.access
action deny: true => not next.access
forbid access and not cfg.fail_closed
