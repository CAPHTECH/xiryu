mode bmc
steps 12
states active, disputed, warranty, completed, cancelled, d_res_m1, d_cancel_m2, d_approve_m2, d_prop_disp, d_fin_who, d_term_arb, d_cancel_esc_after_cm
initial active

enum m1 = pending | submitted | released | refunded | cancelled
enum m2 = pending | submitted | released | refunded | cancelled
enum outcome = none | ok | err
enum arb_prop = none | pending | ready
int hb_bal 0..1

init m1 == pending and m2 == pending and outcome == none and arb_prop == none and hb_bal == 0

# External inputs
transition in_submit_m1: active -> active when m1 == pending do next.m1 == submitted
transition in_approve_m1_hb: active -> active when m1 == submitted do next.m1 == released and next.hb_bal == 1 and next.outcome == ok
transition in_dispute_m1: active -> disputed when m1 == submitted do next.outcome == ok
transition in_resolve_m1_rel: disputed -> d_res_m1
transition in_cancel_m1: active -> active when m1 == pending do next.m1 == cancelled and next.outcome == ok
transition in_submit_m2: active -> active when m2 == pending do next.m2 == submitted
transition in_approve_m2: active -> d_approve_m2 when m2 == submitted
transition in_cancel_m2_last: active -> d_cancel_m2 when m2 == pending and (m1 == released or m1 == refunded or m1 == cancelled)
transition in_prop_arb_active: active -> active when arb_prop == none do next.arb_prop == pending
transition in_cool_arb: active -> active when arb_prop == pending do next.arb_prop == ready
transition in_prop_arb_disp: disputed -> d_prop_disp when arb_prop == none
transition in_fin_by_arbiter: active -> d_fin_who when arb_prop == ready
transition in_complete_with_arb: active -> d_term_arb when m1 == released and m2 == submitted and arb_prop == pending and hb_bal == 0
transition in_cancel_esc_after_cm: active -> d_cancel_esc_after_cm when m1 == cancelled and m2 == pending

# Internal undecided outcomes
# 1. Milestone resolve_dispute with holdback_bps > 0 (C1.2 vs api_v2 dispute_history.holdback_retained)
transition r_res_m1_no_hb: d_res_m1 -> active do next.m1 == released and next.hb_bal == 0 and next.outcome == ok
transition r_res_m1_with_hb: d_res_m1 -> active do next.m1 == released and next.hb_bal == 1 and next.outcome == ok

# 2. cancel_milestone leaving mixed {RELEASED, CANCELLED} with hb_bal > 0 or == 0 (C1.3 vs C2.3)
transition r_cm2_stay_active: d_cancel_m2 -> active when m1 == released do next.m2 == cancelled and next.outcome == ok
transition r_cm2_to_completed: d_cancel_m2 -> completed when m1 == released and hb_bal == 0 do next.m2 == cancelled and next.outcome == ok
transition r_cm2_to_warranty: d_cancel_m2 -> warranty when m1 == released and hb_bal == 1 do next.m2 == cancelled and next.outcome == ok

# 3. approve_milestone leaving {CANCELLED, RELEASED} (C1.3 omits CANCELLED)
transition r_am2_stay_active: d_approve_m2 -> active when m1 == cancelled do next.m2 == released and next.outcome == ok
transition r_am2_to_completed: d_approve_m2 -> completed when m1 == cancelled and hb_bal == 0 do next.m2 == released and next.outcome == ok

# 4. propose_arbiter while DISPUTED (C3.1 "non-terminal" vs v1 Q7 freeze)
transition r_prop_disp_allow: d_prop_disp -> disputed do next.arb_prop == pending and next.outcome == ok
transition r_prop_disp_reject: d_prop_disp -> disputed do next.outcome == err

# 5. finalize_arbiter_change called by arbiter (C3.3 omits authorization list)
transition r_fin_arb_allow: d_fin_who -> active do next.arb_prop == none and next.outcome == ok
transition r_fin_arb_reject: d_fin_who -> active do next.outcome == err

# 6. pending_arbiter_change on reaching COMPLETED (clear vs retain)
transition r_term_arb_keep: d_term_arb -> completed do next.m2 == released and next.outcome == ok
transition r_term_arb_clear: d_term_arb -> completed do next.m2 == released and next.arb_prop == none and next.outcome == ok

# 7. cancel_escrow after cancel_milestone (v1 Q2/Q3 vs C2)
transition r_ce_allow: d_cancel_esc_after_cm -> cancelled do next.m2 == cancelled and next.outcome == ok
transition r_ce_reject: d_cancel_esc_after_cm -> active do next.outcome == err

invariant true
