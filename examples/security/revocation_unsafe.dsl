# Post-compromise revocation unsafe example (security_protocol template, Issue #400)
# Revocation marks revoked[alice], but nothing forces session invalidation -> fair lasso violation.
mode ltl_complete
steps 3

enum u = alice | bob
map revoked : alice | bob -> bool = false
map active_sess : alice | bob -> bool = true

action compromise_revoke: when not revoked[alice] set revoked[alice]
action idle_step: true => true

revocation_converges revoked[alice] -> not active_sess[alice]
