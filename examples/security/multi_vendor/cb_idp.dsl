# Scenario 3 component: external IdP revocation state.
mode bmc
steps 2
type User = alice | bob
map revoked : User -> bool = false
action revoke_alice: not revoked[alice] => next.revoked[alice]
forbid false
