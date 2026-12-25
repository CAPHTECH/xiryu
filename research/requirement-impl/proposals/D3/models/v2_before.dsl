mode bmc
steps 8
states created, active, disputed, warranty, completed, cancelled
initial created

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_kind = none | milestone | holdback
enum arb_prop = none | pending | ready
int funded 0..2
int released 0..2
int refunded 0..2
int held 0..2
int hb_bal 0..2
flags m1_hb, w_due

init m1 == pending and m2 == pending and disp_kind == none and arb_prop == none
init funded == 0 and released == 0 and refunded == 0 and held == 0 and hb_bal == 0

transition fund: created -> active when funded == 0 do next.funded == 2 and next.held == 2
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted
transition submit_m2: active -> active when m2 == pending do next.m2 == submitted

# C1.2: approve_milestone with holdback retention (unit model: 1 cent = 100%, retain 1 on m1 when modeling holdback > 0)
transition approve_m1_hb: active -> active when m1 == submitted and m2 == pending do next.m1 == released and next.hb_bal == hb_bal + 1 and next.m1_hb
transition approve_m1_no_hb: active -> active when m1 == submitted and m2 == pending do next.m1 == released and next.released == released + 1 and next.held == held - 1
transition approve_m2_to_completed: active -> completed when m2 == submitted and (m1 == released or m1 == refunded or m1 == split) and hb_bal == 0 do next.m2 == released and next.released == released + 1 and next.held == held - 1
transition approve_m2_to_warranty: active -> warranty when m2 == submitted and (m1 == released or m1 == refunded or m1 == split) and hb_bal > 0 do next.m2 == released and next.released == released + 1 and next.held == held - 1

# C1.4: WARRANTY operations
transition release_hb: warranty -> completed do next.released == released + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and not next.w_due
transition expire_w: warranty -> warranty set w_due
transition tick_hb: warranty -> completed when w_due do next.released == released + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and not next.w_due
transition dispute_hb: warranty -> disputed when not w_due do next.disp_kind == holdback
transition resolve_hb_release: disputed -> completed when disp_kind == holdback do next.released == released + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and next.disp_kind == none and not next.w_due
transition resolve_hb_refund: disputed -> completed when disp_kind == holdback do next.refunded == refunded + hb_bal and next.held == held - hb_bal and next.hb_bal == 0 and next.disp_kind == none and not next.w_due

# C1.2 vs milestone resolve_dispute (undecided: holdback applied or not?)
transition dispute_m1: active -> disputed when m1 == submitted do next.disp_kind == milestone
transition res_m1_rel_no_hb: disputed -> active when disp_kind == milestone and m2 == pending do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.disp_kind == none
transition res_m1_rel_with_hb: disputed -> active when disp_kind == milestone and m2 == pending do next.m1 == released and next.hb_bal == hb_bal + 1 and next.m1_hb and next.disp_kind == none
transition res_m1_ref: disputed -> active when disp_kind == milestone and m2 == pending do next.m1 == refunded and next.refunded == refunded + 1 and next.held == held - 1 and next.disp_kind == none

# C2: cancel_milestone (undecided mixed terminal outcome with RELEASED / REFUNDED / CANCELLED)
transition cancel_m1_pending: active -> active when m1 == pending and m2 != cancelled do next.m1 == cancelled and next.refunded == refunded + 1 and next.held == held - 1
transition cancel_m2_all_cancelled: active -> cancelled when m2 == pending and m1 == cancelled and released == 0 and hb_bal == 0 do next.m2 == cancelled and next.refunded == refunded + 1 and next.held == held - 1
transition cancel_m2_after_rel_stay: active -> active when m2 == pending and (m1 == released or m1 == refunded) do next.m2 == cancelled and next.refunded == refunded + 1 and next.held == held - 1
transition cancel_m2_after_rel_done: active -> completed when m2 == pending and (m1 == released or m1 == refunded) and hb_bal == 0 do next.m2 == cancelled and next.refunded == refunded + 1 and next.held == held - 1
transition cancel_m2_after_rel_warr: active -> warranty when m2 == pending and m1 == released and hb_bal > 0 do next.m2 == cancelled and next.refunded == refunded + 1 and next.held == held - 1
transition cancel_m2_after_ref_cancelled: active -> cancelled when m2 == pending and m1 == refunded and hb_bal == 0 do next.m2 == cancelled and next.refunded == refunded + 1 and next.held == held - 1

# C3: arbiter replacement (undecided during DISPUTED and on terminal)
transition prop_arb_active: active -> active when arb_prop == none do next.arb_prop == pending
transition prop_arb_disputed: disputed -> disputed when arb_prop == none do next.arb_prop == pending
transition cool_arb: active -> active when arb_prop == pending do next.arb_prop == ready
transition fin_arb_active: active -> active when arb_prop == ready do next.arb_prop == none
transition fin_arb_disputed: disputed -> disputed when arb_prop == ready do next.arb_prop == none

transition cancel_created: created -> cancelled do next.m1 == cancelled and next.m2 == cancelled
transition cancel_active_all_pending: active -> cancelled when m1 == pending and m2 == pending do next.m1 == cancelled and next.m2 == cancelled and next.refunded == refunded + held and next.held == 0

invariant released + refunded + held == funded
invariant hb_bal <= held
invariant (state != completed and state != cancelled) or held == 0
invariant (state != warranty) or hb_bal > 0
invariant (state != disputed) or disp_kind != none
invariant (state == disputed) or disp_kind == none
