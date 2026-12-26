# Scenario 2 (Unsafe): Multi-IdP OAuth 2.0 / OIDC callback fails to bind
# `iss` to the `expected_idp` stored in `state`, allowing IdP Mix-up.
mode bmc
steps 5

enum expected_idp = none | good_idp | evil_idp
enum callback_iss = none | good_idp | evil_idp
var session_issued
var mixup_occurred

init expected_idp == none and callback_iss == none and not session_issued and not mixup_occurred

action start_login_good: expected_idp == none => next.expected_idp == good_idp
action attacker_redirect_evil: expected_idp == good_idp => next.callback_iss == evil_idp
action complete_callback: expected_idp != none and callback_iss != none => next.session_issued

forbid_boundary_bypass session_issued and callback_iss != expected_idp
