# Public v1 Payment API Contract (`--req-domain state_machine`).
# 3-state abstract specification (`pending -> authorized -> captured`) forbidding
# payment capture without prior authorization.
mode induction
steps 1

states pending, authorized, captured
initial pending
flags auth_cleared

assume state == pending -> not auth_cleared
assume (state == authorized or state == captured) -> auth_cleared

transition authorize: pending -> authorized set auth_cleared
transition capture: authorized -> captured when auth_cleared

never state == captured and not auth_cleared
