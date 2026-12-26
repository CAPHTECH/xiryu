# Explicit info-flow label unsafe example (security_protocol template, Issue #400)
# Cross-session parameter swap routes a `secret`-labeled entry to public egress.
# NOTE: this captures explicit label flow (1-trace safety), NOT implicit timing/oracle flows.
mode bmc
steps 2

enum cur = s1 | s2
map req_label : s1 | s2 -> enum(public, secret)
init cur == s1 and req_label[s1] == public and req_label[s2] == secret
var egress_leaked

init not egress_leaked

action attacker_swap_session: cur == s1 => next.cur == s2
action emit_unchecked: req_label[cur] == secret and not egress_leaked => next.egress_leaked

forbid_secret_leak egress_leaked
