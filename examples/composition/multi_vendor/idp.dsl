# IdP revocation state (security_protocol with finite map)
mode bmc
steps 2
map revoked : alice | bob -> bool = false
action revoke_alice: not revoked[alice] => next.revoked[alice]
forbid false
