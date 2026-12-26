# Explicit info-flow label safe example (security_protocol template, Issue #400)
# Public egress checks req_label[cur] == public before emitting, preventing secret leakage
# even if an attacker swaps the active session index `cur`.
mode induction
steps 1

enum cur = s1 | s2
map req_label : s1 | s2 -> enum(public, secret)
init req_label[s1] == public and req_label[s2] == secret
var egress_leaked

init not egress_leaked

action attacker_swap_session: cur == s1 => next.cur == s2
action emit_public: req_label[cur] == public => not next.egress_leaked

forbid_secret_leak egress_leaked
