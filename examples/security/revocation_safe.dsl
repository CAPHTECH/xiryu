# Post-compromise revocation safe example (security_protocol template, Issue #400)
# Uses symbolic writes (#399): revocation always propagates to clear active_sess[u]
# and re-issuance is blocked while revoked[u] is true.
mode ltl_complete
steps 4

enum u = alice | bob
map revoked : alice | bob -> bool = false
map active_sess : alice | bob -> bool = true

action compromise_revoke: set revoked[u]
action propagate_revoke: when revoked[u] and active_sess[u] clear active_sess[u]
action issue_session: when not revoked[u] and not active_sess[u] set active_sess[u]
action idle_step: true => true

weak_fair propagate_revoke

revocation_converges revoked[alice] -> not active_sess[alice]
