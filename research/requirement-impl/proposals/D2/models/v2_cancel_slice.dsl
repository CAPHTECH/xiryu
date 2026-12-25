mode induction
steps 4
states active, completed, cancelled
initial active
enum m1 = pending | submitted | released | cancelled
enum m2 = pending | submitted | released | cancelled
enum outcome = ok | err_state
init m1 == pending and m2 == pending and outcome == ok
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted and next.outcome == ok
transition approve_m1: active -> active when m1 == submitted and m2 != released and m2 != cancelled do next.m1 == released and next.outcome == ok
transition approve_m1_done: active -> completed when m1 == submitted and (m2 == released or m2 == cancelled) do next.m1 == released and next.outcome == ok
transition cancel_escrow_ok: active -> cancelled when m1 == pending and m2 == pending do next.m1 == cancelled and next.m2 == cancelled and next.outcome == ok
transition cancel_escrow_err: active -> active when m1 != pending or m2 != pending do next.outcome == err_state
transition cancel_m2: active -> active when m2 == pending and m1 != released do next.m2 == cancelled and next.outcome == ok
forbid state == completed and m1 == pending
