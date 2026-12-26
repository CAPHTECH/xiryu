# Internal application authorization service (struct config)
mode bmc
steps 2
struct cfg {
    fail_closed: bool = true
}
var access
init not access
action grant: not access => next.access
action deny: access => not next.access
forbid false
