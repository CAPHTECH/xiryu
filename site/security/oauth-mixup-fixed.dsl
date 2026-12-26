# Multi-IdP OAuth 2.0 / OIDC callback verifies `callback_iss == expected_idp`.
mode induction
steps 3

enum expected_idp = none | good_idp | evil_idp
enum callback_iss = none | good_idp | evil_idp
var session_issued

init expected_idp == none and callback_iss == none and not session_issued

action start_login_good: expected_idp == none and not session_issued => next.expected_idp == good_idp
action legitimate_callback_good: expected_idp == good_idp and callback_iss == none and not session_issued => next.callback_iss == good_idp
action attacker_redirect_evil: expected_idp == good_idp and callback_iss == none and not session_issued => next.callback_iss == evil_idp
action complete_callback: expected_idp != none and callback_iss == expected_idp and not session_issued => next.session_issued

# Never issue a session when the callback issuer does not match the expected IdP.
forbid_boundary_bypass session_issued and callback_iss != expected_idp
