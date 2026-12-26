# Scenario 2 (Safe): Callback verifies `callback_iss == expected_idp` bound to
# the OAuth `state` parameter before issuing a session.
mode bmc
steps 5

enum expected_idp = none | good_idp | evil_idp
enum callback_iss = none | good_idp | evil_idp
var session_issued
var mixup_occurred

init expected_idp == none and callback_iss == none and not session_issued and not mixup_occurred

action start_login_good: expected_idp == none => next.expected_idp == good_idp
action attacker_redirect_evil: expected_idp == good_idp => next.callback_iss == evil_idp
action complete_callback: expected_idp != none and callback_iss == expected_idp => next.session_issued

forbid_boundary_bypass session_issued and callback_iss != expected_idp
