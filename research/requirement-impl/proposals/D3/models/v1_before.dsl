mode bmc
steps 8
states created, active, disputed, completed, cancelled
initial created

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_target = none | t1 | t2
enum last_err = none | rejected
int funded 0..2
int released 0..2
int refunded 0..2
int held 0..2
flags m1_due, m2_due, m2_due_during_disp, split_zero_side

init m1 == pending and m2 == pending and disp_target == none and last_err == none
init funded == 0 and released == 0 and refunded == 0 and held == 0

transition fund: created -> active when funded == 0 do next.funded == 2 and next.held == 2 and next.last_err == none
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted and next.last_err == none
transition submit_m2: active -> active when m2 == pending do next.m2 == submitted and next.last_err == none
# Undecided (R3.1 vs R3.4/R4.2): submit_milestone while DISPUTED
transition submit_m2_disputed_allow: disputed -> disputed when m2 == pending do next.m2 == submitted and next.last_err == none
transition submit_m2_disputed_reject: disputed -> disputed when m2 == pending do next.last_err == rejected

transition clock_expire: active -> active when m1 == submitted or m2 == submitted do (next.m1_due <-> (m1_due or m1 == submitted)) and (next.m2_due <-> (m2_due or m2 == submitted)) and next.last_err == none
transition clock_expire_disp: disputed -> disputed when m2 == submitted set m2_due_during_disp do next.last_err == none

transition approve_m1_open: active -> active when m1 == submitted and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due and next.last_err == none
transition approve_m1_done: active -> completed when m1 == submitted and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due and next.last_err == none
transition approve_m2_open: active -> active when m2 == submitted and m1 != released and m1 != refunded and m1 != split do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due and next.last_err == none
transition approve_m2_done: active -> completed when m2 == submitted and (m1 == released or m1 == refunded or m1 == split) do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due and next.last_err == none

transition tick_m1_open: active -> active when m1 == submitted and m1_due and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due and next.last_err == none
transition tick_m1_done: active -> completed when m1 == submitted and m1_due and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due and next.last_err == none
transition tick_m2_open: active -> active when m2 == submitted and m2_due and m1 != released and m1 != refunded and m1 != split do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due and next.last_err == none
transition tick_m2_done: active -> completed when m2 == submitted and m2_due and (m1 == released or m1 == refunded or m1 == split) do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due and next.last_err == none
transition tick_disputed_noop: disputed -> disputed do next.last_err == none

transition dispute_m1: active -> disputed when m1 == submitted do next.disp_target == t1 and next.last_err == none
transition resolve_m1_release_open: disputed -> active when disp_target == t1 and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and not next.m2_due_during_disp and (next.m2_due <-> (m2_due or m2_due_during_disp)) and next.last_err == none
transition resolve_m1_release_pause: disputed -> active when disp_target == t1 and m2_due_during_disp and m2 == submitted do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and not next.m2_due_during_disp and not next.m2_due and next.last_err == none
transition resolve_m1_refund_open: disputed -> active when disp_target == t1 and m2 != released and m2 != refunded and m2 != split do next.m1 == refunded and next.refunded == refunded + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and next.last_err == none
transition resolve_m1_split_open: disputed -> active when disp_target == t1 and m2 != released and m2 != refunded and m2 != split do next.m1 == split and next.refunded == refunded + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and next.split_zero_side and next.last_err == none
transition resolve_m1_release_done: disputed -> completed when disp_target == t1 and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and next.last_err == none

transition cancel_created: created -> cancelled do next.m1 == cancelled and next.m2 == cancelled and next.last_err == none
transition cancel_active_all: active -> cancelled when m1 != released and m1 != refunded and m1 != split and m2 != released and m2 != refunded and m2 != split do next.m1 == cancelled and next.m2 == cancelled and next.refunded == refunded + held and next.held == 0 and not next.m1_due and not next.m2_due and next.last_err == none
transition cancel_partial_m1_done: active -> cancelled when (m1 == released or m1 == refunded or m1 == split) and (m2 == pending or m2 == submitted) do next.m2 == cancelled and next.refunded == refunded + held and next.held == 0 and not next.m2_due and next.last_err == none
transition cancel_partial_m2_done: active -> cancelled when (m2 == released or m2 == refunded or m2 == split) and (m1 == pending or m1 == submitted) do next.m1 == cancelled and next.refunded == refunded + held and next.held == 0 and not next.m1_due and next.last_err == none
transition cancel_active_reject: active -> active when m1 == submitted or m2 == submitted or m1 == released do next.last_err == rejected

invariant released + refunded + held == funded
invariant (state != completed and state != cancelled) or held == 0
invariant (state != disputed) or disp_target != none
invariant (state == disputed) or disp_target == none
