mode induction
steps 6

states created, active, disputed, completed, cancelled, d_disp_due, d_canc_cr, d_canc_act, d_split, d_resume
initial created

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum outcome = ok | err_state
enum cr_settled = na | none_val | now_val
flags m1_due, m2_due, m2_was_due
int funded 0..5
int released 0..5
int refunded 0..5
int held 0..5

init m1 == pending and m2 == pending and outcome == ok and cr_settled == na and not m1_due and not m2_due and not m2_was_due and funded == 0 and released == 0 and refunded == 0 and held == 0

transition fund: created -> active do next.funded == 5 and next.held == 5 and next.outcome == ok
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted and next.outcome == ok
transition submit_m2: active -> active when m2 == pending do next.m2 == submitted and next.outcome == ok
transition deadline_m1: active -> active when m1 == submitted and not m1_due set m1_due
transition deadline_m2: active -> active when m2 == submitted and not m2_due set m2_due
transition deadline_m2_disp: disputed -> disputed when m2 == submitted and not m2_due set m2_due
transition tick_m1: active -> active when m1 == submitted and m1_due and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 3 and next.held == held - 3 and next.outcome == ok clear m1_due
transition tick_all_done: active -> completed when m1 == submitted and m1_due and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 3 and next.held == held - 3 and next.outcome == ok clear m1_due
transition approve_m2: active -> active when m2 == submitted and m1 != released and m1 != split and m1 != refunded do next.m2 == released and next.released == released + 2 and next.held == held - 2 and next.outcome == ok clear m2_due
transition approve_m2_done: active -> completed when m2 == submitted and (m1 == released or m1 == split or m1 == refunded) do next.m2 == released and next.released == released + 2 and next.held == held - 2 and next.outcome == ok clear m2_due
transition raise_disp_m1_ontime: active -> disputed when m1 == submitted and not m1_due do next.outcome == ok
transition raise_disp_m1_overdue: active -> d_disp_due when m1 == submitted and m1_due
transition i_disp_accept: d_disp_due -> disputed do next.outcome == ok
transition i_disp_reject: d_disp_due -> active do next.outcome == err_state
transition resolve_split_m1: disputed -> d_split when m1 == submitted
transition i_split_floor: d_split -> d_resume when m2 == submitted or m2 == pending do next.m1 == split and next.released == released + 1 and next.refunded == refunded + 2 and next.held == held - 3 and next.outcome == ok clear m1_due
transition i_split_ceil: d_split -> d_resume when m2 == submitted or m2 == pending do next.m1 == split and next.released == released + 2 and next.refunded == refunded + 1 and next.held == held - 3 and next.outcome == ok clear m1_due
transition i_split_floor_done: d_split -> completed when m2 == released or m2 == refunded or m2 == split do next.m1 == split and next.released == released + 1 and next.refunded == refunded + 2 and next.held == held - 3 and next.outcome == ok clear m1_due
transition i_split_ceil_done: d_split -> completed when m2 == released or m2 == refunded or m2 == split do next.m1 == split and next.released == released + 2 and next.refunded == refunded + 1 and next.held == held - 3 and next.outcome == ok clear m1_due
transition i_resume_keep_due: d_resume -> active do next.m2_was_due <-> m2_due
transition i_resume_pause_due: d_resume -> active when m2_due clear m2_due, m2_was_due
transition cancel_created: created -> d_canc_cr
transition i_canc_cr_none: d_canc_cr -> cancelled do next.m1 == cancelled and next.m2 == cancelled and next.cr_settled == none_val and next.outcome == ok
transition i_canc_cr_now: d_canc_cr -> cancelled do next.m1 == cancelled and next.m2 == cancelled and next.cr_settled == now_val and next.outcome == ok
transition cancel_active: active -> d_canc_act
transition i_canc_act_allow_m1sub: d_canc_act -> cancelled when m1 == submitted and m2 == pending and not m1_due do next.m1 == cancelled and next.m2 == cancelled and next.refunded == refunded + held and next.held == 0 and next.outcome == ok
transition i_canc_act_block_m1sub: d_canc_act -> active when m1 == submitted and m2 == pending and not m1_due do next.outcome == err_state
transition i_canc_act_allow_m1due: d_canc_act -> cancelled when m1 == submitted and m2 == pending and m1_due do next.m1 == cancelled and next.m2 == cancelled and next.refunded == refunded + held and next.held == 0 and next.outcome == ok clear m1_due
transition i_canc_act_block_m1due: d_canc_act -> active when m1 == submitted and m2 == pending and m1_due do next.outcome == err_state
transition i_canc_act_allow_m2rel: d_canc_act -> cancelled when m1 == pending and m2 == released do next.m1 == cancelled and next.refunded == refunded + held and next.held == 0 and next.outcome == ok
transition i_canc_act_block_m2rel: d_canc_act -> active when m1 == pending and m2 == released do next.outcome == err_state
transition i_canc_act_allow_m1pend: d_canc_act -> cancelled when m1 == pending and m2 == pending do next.m1 == cancelled and next.m2 == cancelled and next.refunded == refunded + held and next.held == 0 and next.outcome == ok

invariant released + refunded + held == funded
forbid state == completed and held != 0
forbid state == cancelled and held != 0
forbid state == created and funded != 0
forbid (state == active or state == disputed or state == completed) and funded != 5
forbid state == created and (m1 != pending or m2 != pending)
forbid (m1 == pending or m1 == submitted) and (m2 == pending or m2 == submitted) and (released != 0 or refunded != 0)
forbid (m1 == pending or m1 == submitted) and m2 == released and released != 2
forbid (m1 == released or m1 == split) and (m2 == pending or m2 == submitted) and held != 2
forbid m1 == released and m2 == released and held != 0
forbid m2 == split or m2 == refunded or m1 == refunded
forbid m1 != released and m1 != split and m2 == released and released != 2
