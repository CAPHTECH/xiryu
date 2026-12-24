# Escrow v2 settled model (CHANGE_v2.md + v1/v2 answers.json)
mode bmc
horizon 9

states created, active, disputed, warranty, completed, cancelled
initial created
roles buyer, seller, arbiter, counterparty, clock, engine

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_kind = none | milestone | holdback
flags hb_on, pending_arb, prop_by_buyer, arb_replaced, arb_due, hb_due
# Amounts scaled: each milestone = 3 (with holdback=1 on seller gross award when hb_on)
int funded 0..6
int released 0..6
int refunded 0..6
int held 0..6
int hb_ret 0..2
int hb_rel 0..2
int hb_ref 0..2
int hb_bal 0..2
int err 0..1

init m1 == pending and m2 == pending and disp_kind == none and funded == 0 and released == 0 and refunded == 0 and held == 0 and hb_ret == 0 and hb_rel == 0 and hb_ref == 0 and hb_bal == 0 and err == 0

transition enable_hb: created -> created by engine when not hb_on set hb_on
transition fund_no_hb: created -> active by buyer when not hb_on do next.funded == 6 and next.held == 6
transition fund_hb: created -> active by buyer when hb_on do next.funded == 6 and next.held == 6

transition submit_m1: active -> active by seller when m1 == pending do next.m1 == submitted
transition submit_m2: active -> active by seller when m2 == pending do next.m2 == submitted
transition approve_m1_hb: active -> active by buyer when m1 == submitted and hb_on and (m2 == pending or m2 == submitted) do next.m1 == released and next.released == released + 2 and next.hb_ret == hb_ret + 1 and next.hb_bal == hb_bal + 1 and next.held == held - 2
transition approve_m1_nohb: active -> active by buyer when m1 == submitted and not hb_on and (m2 == pending or m2 == submitted) do next.m1 == released and next.released == released + 3 and next.held == held - 3
transition approve_m1_done: active -> completed by buyer when m1 == submitted and not hb_on and m2 != pending and m2 != submitted and hb_bal == 0 do next.m1 == released and next.released == released + 3 and next.held == held - 3
transition approve_m1_warr: active -> warranty by buyer when m1 == submitted and hb_on and m2 != pending and m2 != submitted do next.m1 == released and next.released == released + 2 and next.hb_ret == hb_ret + 1 and next.hb_bal == hb_bal + 1 and next.held == held - 2

# Q1: holdback applies uniformly to milestone dispute seller gross awards (release / split)
transition dispute_m1: active -> disputed by buyer when m1 == submitted do next.disp_kind == milestone and next.err == 0
transition res_m1_rel_hb: disputed -> active by arbiter when disp_kind == milestone and hb_on and (m2 == pending or m2 == submitted) do next.disp_kind == none and next.m1 == released and next.released == released + 2 and next.hb_ret == hb_ret + 1 and next.hb_bal == hb_bal + 1 and next.held == held - 2 and next.err == 0
transition res_m1_rel_nohb: disputed -> active by arbiter when disp_kind == milestone and not hb_on and (m2 == pending or m2 == submitted) do next.disp_kind == none and next.m1 == released and next.released == released + 3 and next.held == held - 3 and next.err == 0

# Q2: CANCELLED counts as settled for WARRANTY/COMPLETED check
transition cancel_m2_cont: active -> active by buyer when m2 == pending and (m1 == pending or m1 == submitted) do next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3
transition cancel_m2_all: active -> cancelled by buyer when m2 == pending and m1 == cancelled and released == 0 and hb_bal == 0 do next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3
transition cancel_m2_done: active -> completed by buyer when m2 == pending and (m1 == released or m1 == refunded or m1 == split) and hb_bal == 0 do next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3
transition cancel_m2_warr: active -> warranty by buyer when m2 == pending and (m1 == released or m1 == refunded or m1 == split) and hb_bal > 0 do next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3

# Q8: release_holdback permitted throughout WARRANTY even when hb_due; raise_holdback_dispute blocked when hb_due
transition expire_hb: warranty -> warranty by clock when not hb_due set hb_due
transition rel_hb: warranty -> completed by buyer do next.hb_rel == hb_rel + hb_bal and next.released == released + hb_bal and next.hb_bal == 0 and next.held == held - hb_bal
transition disp_hb: warranty -> disputed by buyer when not hb_due do next.disp_kind == holdback
transition disp_hb_late: warranty -> warranty by buyer when hb_due do next.err == 1
transition res_hb_ref: disputed -> completed by arbiter when disp_kind == holdback do next.disp_kind == none and next.hb_ref == hb_ref + hb_bal and next.refunded == refunded + hb_bal and next.hb_bal == 0 and next.held == held - hb_bal
transition tick_hb: warranty -> completed by clock when hb_due do next.hb_rel == hb_rel + hb_bal and next.released == released + hb_bal and next.hb_bal == 0 and next.held == held - hb_bal

# Q3/Q4/Q7/Q8: arbiter replacement allowed in CREATED/ACTIVE/WARRANTY, frozen in DISPUTED; counterparty finalizes; cancel allowed even when arb_due
transition prop_buyer: * -> * by buyer when (state == created or state == active or state == warranty) and not pending_arb set pending_arb, prop_by_buyer
transition prop_disputed_err: disputed -> disputed by buyer do next.err == 1
transition cancel_arb_anytime: * -> * by buyer when (state == created or state == active or state == warranty) and pending_arb do not next.pending_arb and not next.arb_due
transition arb_cool: * -> * by clock when (state == created or state == active or state == warranty) and pending_arb and not arb_due set arb_due
transition fin_arb_counterparty: * -> * by counterparty when (state == created or state == active or state == warranty) and pending_arb and prop_by_buyer and arb_due do not next.pending_arb and not next.arb_due and next.arb_replaced
transition fin_arb_proposer_err: * -> * by buyer when (state == created or state == active or state == warranty) and pending_arb and prop_by_buyer do next.err == 1
transition fin_arb_disputed_err: disputed -> disputed by counterparty when pending_arb do next.err == 1

# C4.3 invariants
forbid released + refunded + held != funded
forbid hb_bal < 0 or hb_bal > held
forbid hb_ret - hb_rel - hb_ref != hb_bal
forbid state == completed and held != 0
forbid state == cancelled and held != 0
forbid state == warranty and hb_bal == 0
