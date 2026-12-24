# Escrow v2 model (CHANGE_v2.md promises only; open interactions left nondeterministic)
mode bmc
horizon 8

states created, active, disputed, warranty, completed, cancelled
initial created
roles buyer, seller, arbiter, new_arbiter, clock, engine

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_kind = none | milestone | holdback
enum op = none | req_res_m1 | req_cancel_m2 | req_prop_disp | req_fin
flags hb_on, pending_arb, arb_replaced, arb_due, hb_due
# Amounts scaled: each milestone = 3 (with holdback=1 on approve/tick when hb_on)
int funded 0..6
int released 0..6
int refunded 0..6
int held 0..6
int hb_ret 0..2
int hb_rel 0..2
int hb_ref 0..2
int hb_bal 0..2
int err 0..2

init m1 == pending and m2 == pending and disp_kind == none and op == none and funded == 0 and released == 0 and refunded == 0 and held == 0 and hb_ret == 0 and hb_rel == 0 and hb_ref == 0 and hb_bal == 0 and err == 0

transition fund_no_hb: created -> active by buyer when op == none and not hb_on do next.funded == 6 and next.held == 6
transition fund_hb: created -> active by buyer when op == none and hb_on do next.funded == 6 and next.held == 6
transition enable_hb: created -> created by engine when op == none and not hb_on set hb_on

transition submit_m1: active -> active by seller when op == none and m1 == pending do next.m1 == submitted
transition submit_m2: active -> active by seller when op == none and m2 == pending do next.m2 == submitted
transition approve_m1_hb: active -> active by buyer when op == none and m1 == submitted and hb_on and (m2 == pending or m2 == submitted) do next.m1 == released and next.released == released + 2 and next.hb_ret == hb_ret + 1 and next.hb_bal == hb_bal + 1 and next.held == held - 2
transition approve_m1_nohb: active -> active by buyer when op == none and m1 == submitted and not hb_on and (m2 == pending or m2 == submitted) do next.m1 == released and next.released == released + 3 and next.held == held - 3
transition approve_m1_done: active -> completed by buyer when op == none and m1 == submitted and not hb_on and m2 != pending and m2 != submitted and hb_bal == 0 do next.m1 == released and next.released == released + 3 and next.held == held - 3
transition approve_m1_warr: active -> warranty by buyer when op == none and m1 == submitted and hb_on and m2 != pending and m2 != submitted do next.m1 == released and next.released == released + 2 and next.hb_ret == hb_ret + 1 and next.hb_bal == hb_bal + 1 and next.held == held - 2

# C1.2 vs R4.3: milestone dispute resolution with holdback_bps > 0 (retain vs no retain!)
transition dispute_m1: active -> disputed by buyer when op == none and m1 == submitted do next.disp_kind == milestone
transition call_res_m1_rel: disputed -> disputed by arbiter when op == none and disp_kind == milestone and hb_on do next.op == req_res_m1
transition res_m1_retain: disputed -> active by engine when op == req_res_m1 and (m2 == pending or m2 == submitted) do next.op == none and next.disp_kind == none and next.m1 == released and next.released == released + 2 and next.hb_ret == hb_ret + 1 and next.hb_bal == hb_bal + 1 and next.held == held - 2 and next.err == 0
transition res_m1_noretain: disputed -> active by engine when op == req_res_m1 and (m2 == pending or m2 == submitted) do next.op == none and next.disp_kind == none and next.m1 == released and next.released == released + 3 and next.held == held - 3 and next.err == 0

# C2.2/C2.3 vs C1.3: cancel_milestone m2 when m1 is released (stay active vs completed vs warranty!)
transition call_cancel_m2: active -> active by buyer when op == none and m2 == pending and m1 == released do next.op == req_cancel_m2
transition cancel_m2_stuck: active -> active by engine when op == req_cancel_m2 do next.op == none and next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3
transition cancel_m2_complete: active -> completed by engine when op == req_cancel_m2 and hb_bal == 0 do next.op == none and next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3
transition cancel_m2_warranty: active -> warranty by engine when op == req_cancel_m2 and hb_bal > 0 do next.op == none and next.m2 == cancelled and next.refunded == refunded + 3 and next.held == held - 3

# C1.4: WARRANTY -> release / dispute / resolve / tick
transition rel_hb: warranty -> completed by buyer when op == none do next.hb_rel == hb_rel + hb_bal and next.released == released + hb_bal and next.hb_bal == 0 and next.held == held - hb_bal
transition disp_hb: warranty -> disputed by buyer when op == none and not hb_due do next.disp_kind == holdback
transition res_hb_ref: disputed -> completed by arbiter when op == none and disp_kind == holdback do next.disp_kind == none and next.hb_ref == hb_ref + hb_bal and next.refunded == refunded + hb_bal and next.hb_bal == 0 and next.held == held - hb_bal
transition expire_hb: warranty -> warranty by clock when op == none and not hb_due set hb_due
transition tick_hb: warranty -> completed by clock when op == none and hb_due do next.hb_rel == hb_rel + hb_bal and next.released == released + hb_bal and next.hb_bal == 0 and next.held == held - hb_bal

# C3.1/C3.3 vs Q11: propose_arbiter during DISPUTED (allowed vs frozen!) and finalize_arbiter_change actor
transition call_prop_disp: disputed -> disputed by buyer when op == none and not pending_arb do next.op == req_prop_disp
transition prop_disp_ok: disputed -> disputed by engine when op == req_prop_disp set pending_arb do next.op == none and next.err == 0
transition prop_disp_err: disputed -> disputed by engine when op == req_prop_disp do next.op == none and next.err == 1
transition prop_active: active -> active by buyer when op == none and not pending_arb set pending_arb
transition arb_cool: active -> active by clock when op == none and pending_arb and not arb_due set arb_due
transition call_fin_arb: active -> active by arbiter when op == none and pending_arb and arb_due do next.op == req_fin
transition fin_arb_ok: active -> active by engine when op == req_fin do not next.pending_arb and not next.arb_due and next.arb_replaced and next.op == none and next.err == 0
transition fin_arb_err: active -> active by engine when op == req_fin do next.op == none and next.err == 1

# C4.3 invariants
forbid released + refunded + held != funded
forbid hb_bal < 0 or hb_bal > held
forbid hb_ret - hb_rel - hb_ref != hb_bal
forbid state == completed and held != 0
forbid state == cancelled and held != 0
forbid state == warranty and hb_bal == 0
