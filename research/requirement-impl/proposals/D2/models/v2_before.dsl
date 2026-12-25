mode induction
steps 6

states created, active, disputed, warranty, completed, cancelled, d_disp_rel, d_canc_last_hb, d_canc_last_nohb, d_canc_esc_after_cm
initial created

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_kind = none_k | milestone_k | holdback_k
enum outcome = ok | err_state
flags hb_on, m1_ret
int released 0..4
int refunded 0..4
int held 0..4
int hb_bal 0..2

init m1 == pending and m2 == pending and disp_kind == none_k and outcome == ok and not hb_on and not m1_ret and released == 0 and refunded == 0 and held == 0 and hb_bal == 0

transition fund_hb: created -> active set hb_on do next.held == 4 and next.outcome == ok
transition fund_nohb: created -> active clear hb_on do next.held == 4 and next.outcome == ok
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted and next.outcome == ok
transition submit_m2: active -> active when m2 == pending do next.m2 == submitted and next.outcome == ok

transition approve_m1_hb: active -> active when hb_on and m1 == submitted and m2 != released and m2 != refunded and m2 != split and m2 != cancelled do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.outcome == ok set m1_ret
transition approve_m1_nohb: active -> active when not hb_on and m1 == submitted and m2 != released and m2 != refunded and m2 != split and m2 != cancelled do next.m1 == released and next.released == released + 2 and next.held == held - 2 and next.outcome == ok
transition approve_m1_after_cm_hb: active -> warranty when hb_on and m1 == submitted and m2 == cancelled do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.outcome == ok set m1_ret
transition approve_m1_after_cm_nohb: active -> completed when not hb_on and m1 == submitted and m2 == cancelled do next.m1 == released and next.released == released + 2 and next.held == held - 2 and next.outcome == ok

transition dispute_m1: active -> disputed when m1 == submitted do next.disp_kind == milestone_k and next.outcome == ok
transition resolve_m1_rel_hb: disputed -> d_disp_rel when disp_kind == milestone_k and hb_on and m2 == pending
transition i_res_retain: d_disp_rel -> active do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.disp_kind == none_k and next.outcome == ok set m1_ret
transition i_res_noretain: d_disp_rel -> active do next.m1 == released and next.released == released + 2 and next.held == held - 2 and next.disp_kind == none_k and next.outcome == ok

transition cancel_m2_open: active -> active when m2 == pending and (m1 == pending or m1 == submitted) do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition cancel_m2_last_hb: active -> d_canc_last_hb when m2 == pending and m1 == released and hb_bal > 0
transition i_clhb_warranty: d_canc_last_hb -> warranty do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition i_clhb_stuck: d_canc_last_hb -> active do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok

transition cancel_m2_last_nohb: active -> d_canc_last_nohb when m2 == pending and m1 == released and hb_bal == 0
transition i_clnohb_completed: d_canc_last_nohb -> completed do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition i_clnohb_cancelled: d_canc_last_nohb -> cancelled do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition i_clnohb_stuck: d_canc_last_nohb -> active do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok

transition cancel_escrow_after_cm: active -> d_canc_esc_after_cm when m1 == pending and m2 == cancelled
transition i_ce_allow: d_canc_esc_after_cm -> cancelled do next.m1 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition i_ce_block: d_canc_esc_after_cm -> active do next.outcome == err_state

transition release_hb: warranty -> completed do next.released == released + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and next.outcome == ok
transition dispute_hb: warranty -> disputed when hb_bal > 0 do next.disp_kind == holdback_k and next.outcome == ok
transition resolve_hb_refund: disputed -> completed when disp_kind == holdback_k do next.refunded == refunded + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and next.disp_kind == none_k and next.outcome == ok

invariant state == created or released + refunded + held == 4
invariant hb_bal <= held
forbid state == completed and (held != 0 or hb_bal != 0)
forbid state == cancelled and (held != 0 or hb_bal != 0)
forbid state == warranty and hb_bal == 0
