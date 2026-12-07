# Public v1 Payment API Contract (`--req-domain state_machine`).
# 3-state abstract specification (`pending -> authorized -> captured`) forbidding
# payment capture without prior authorization.
mode induction
steps 2

states pending, authorized, captured
initial pending
flags auth_cleared

transition verify_auth: pending -> pending set auth_cleared
transition authorize: pending -> authorized when auth_cleared
transition capture: authorized -> captured

invariant (state == authorized or state == captured) -> auth_cleared
never state == captured and not auth_cleared
