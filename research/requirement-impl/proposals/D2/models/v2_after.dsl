mode induction
steps 8

states created, active, disputed, warranty, completed, cancelled
initial created

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_kind = none_k | milestone_k | holdback_k
enum arb = arb1 | arb2
enum prop_by = none_p | buyer | seller
enum outcome = ok | err_state | err_auth
flags hb_on, pending, cool_done, disp_resolved_by_arb2
int released 0..4
int refunded 0..4
int held 0..4
int hb_bal 0..2

init m1 == pending and m2 == pending and disp_kind == none_k and arb == arb1 and prop_by == none_p and outcome == ok and not hb_on and not pending and not cool_done and not disp_resolved_by_arb2 and released == 0 and refunded == 0 and held == 0 and hb_bal == 0

transition fund_hb: created -> active set hb_on do next.held == 4 and next.outcome == ok
transition fund_nohb: created -> active clear hb_on do next.held == 4 and next.outcome == ok
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted and next.outcome == ok
transition submit_m2: active -> active when m2 == pending do next.m2 == submitted and next.outcome == ok

transition approve_m1_hb: active -> active when hb_on and m1 == submitted and (m2 == pending or m2 == submitted) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.outcome == ok
transition approve_m1_nohb: active -> active when not hb_on and m1 == submitted and (m2 == pending or m2 == submitted) do next.m1 == released and next.released == released + 2 and next.held == held - 2 and next.outcome == ok
transition approve_m1_after_cm_hb: active -> warranty when hb_on and m1 == submitted and m2 == cancelled do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.outcome == ok
transition approve_m1_after_cm_nohb: active -> completed when not hb_on and m1 == submitted and m2 == cancelled do next.m1 == released and next.released == released + 2 and next.held == held - 2 and next.outcome == ok

transition dispute_m1: active -> disputed when m1 == submitted do next.disp_kind == milestone_k and next.outcome == ok
transition resolve_m1_rel_hb: disputed -> active when disp_kind == milestone_k and hb_on and m2 == pending do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.disp_kind == none_k and next.outcome == ok
transition resolve_m1_rel_hb_arb2: disputed -> active when disp_kind == milestone_k and hb_on and m2 == pending and arb == arb2 set disp_resolved_by_arb2 do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.hb_bal == hb_bal + 1 and next.disp_kind == none_k and next.outcome == ok

transition cancel_m2_open: active -> active when m2 == pending and (m1 == pending or m1 == submitted) do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition cancel_m2_last_hb: active -> warranty when m2 == pending and m1 == released and hb_bal > 0 do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition cancel_m2_last_nohb: active -> completed when m2 == pending and m1 == released and hb_bal == 0 do next.m2 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition cancel_m1_all_canc: active -> cancelled when m1 == pending and m2 == cancelled and released == 0 and hb_bal == 0 do next.m1 == cancelled and next.refunded == refunded + 2 and next.held == held - 2 and next.outcome == ok
transition cancel_escrow_after_cm: active -> active when m1 == pending and m2 == cancelled do next.outcome == err_state

transition release_hb: warranty -> completed do next.released == released + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and next.outcome == ok
transition dispute_hb: warranty -> disputed when hb_bal > 0 do next.disp_kind == holdback_k and next.outcome == ok
transition resolve_hb_refund: disputed -> completed when disp_kind == holdback_k do next.refunded == refunded + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and next.disp_kind == none_k and next.outcome == ok

transition prop_buyer_active: active -> active when not pending set pending clear cool_done do next.prop_by == buyer and next.outcome == ok
transition elapse_active: active -> active when pending and not cool_done set cool_done
transition fin_seller_active: active -> active when pending and cool_done and prop_by == buyer and arb == arb1 do next.arb == arb2 and next.prop_by == none_p and next.outcome == ok clear pending, cool_done
transition fin_proposer_rejected: active -> active when pending and cool_done and prop_by == buyer do next.outcome == err_auth
transition prop_disputed_rejected: disputed -> disputed do next.outcome == err_state
transition fin_disputed_rejected: disputed -> disputed when pending do next.outcome == err_state

invariant state == created or released + refunded + held == 4
invariant hb_bal <= held
forbid state == completed and (held != 0 or hb_bal != 0)
forbid state == cancelled and (held != 0 or hb_bal != 0)
forbid state == warranty and hb_bal == 0
forbid state == disputed and disp_kind == none_k
forbid state != disputed and disp_kind != none_k
forbid disp_resolved_by_arb2 and arb != arb2
forbid state == created and (m1 != pending or m2 != pending or hb_bal != 0 or held != 0 or released != 0 or refunded != 0)
forbid state == warranty and (m1 != released or (m2 != cancelled and m2 != released) or hb_bal != 1 or held != 1)
forbid state == active and (m1 == pending or m1 == submitted) and (m2 == pending or m2 == submitted) and (released != 0 or hb_bal != 0)
forbid state == active and m1 == released and (m2 == pending or m2 == submitted) and (hb_on and (hb_bal != 1 or released != 1 or held != 3) or not hb_on and (hb_bal != 0 or released != 2 or held != 2))
forbid state == active and m1 == released and m2 == cancelled
forbid state == active and m1 == cancelled
forbid state == active and m2 == pending and refunded != 0
forbid state == active and m2 == submitted and refunded != 0
forbid state == active and m2 == cancelled and refunded != 2
forbid state == disputed and disp_kind == holdback_k and (hb_bal != 1 or held != 1)
forbid state == disputed and disp_kind == milestone_k and ((m1 == released and m2 != submitted) or (m2 == released and m1 != submitted))
forbid state == disputed and disp_kind == milestone_k and m1 == submitted and m2 == pending and (released != 0 or refunded != 0 or hb_bal != 0 or held != 4)
forbid state == disputed and disp_kind == milestone_k and m1 == submitted and m2 == cancelled and (released != 0 or refunded != 2 or hb_bal != 0 or held != 2)
forbid state == disputed and disp_kind == milestone_k and m1 == submitted and m2 == submitted and (released != 0 or refunded != 0 or hb_bal != 0 or held != 4)
forbid state == disputed and disp_kind == milestone_k and m1 != submitted
forbid state == active and (m1 == pending or m1 == submitted) and m2 == cancelled and (released != 0 or hb_bal != 0)
forbid m1 == split or m1 == refunded or m2 == split or m2 == refunded or m2 == released
