mode bmc
steps 10
states created, active, disputed, completed, cancelled, pending_cancel, pending_dispute, pending_resolve, pending_submit
initial created

enum m1 = pending | submitted | released | refunded | cancelled
enum m2 = pending | submitted | released | refunded | cancelled
enum outcome = none | ok | err
flags m1_due, m2_due, m2_expired_in_disp

init m1 == pending and m2 == pending and outcome == none

# External inputs
transition req_fund: created -> active
transition req_submit1: active -> active when m1 == pending do next.m1 == submitted
transition req_submit2: active -> active when m2 == pending do next.m2 == submitted
transition req_expire1: active -> active when m1 == submitted set m1_due
transition req_expire2_disp: disputed -> disputed when m2 == submitted set m2_expired_in_disp
transition req_submit2_disp: disputed -> pending_submit when m2 == pending
transition req_dispute1: active -> pending_dispute when m1 == submitted
transition req_resolve1: disputed -> pending_resolve
transition req_cancel: active -> pending_cancel
transition req_tick_m2: active -> active when m2 == submitted and m2_due do next.m2 == released and not next.m2_due

# Internal decisions left unspecified by SPEC_v1.md
# 1. raise_dispute on overdue SUBMITTED milestone (R3.2 vs R4.1)
transition disp_accept: pending_dispute -> disputed do next.outcome == ok
transition disp_reject_overdue: pending_dispute -> active when m1_due do next.outcome == err
transition disp_autorelease_overdue: pending_dispute -> active when m1_due do next.m1 == released and not next.m1_due and next.outcome == err

# 2. submit_milestone while DISPUTED (R3.1 vs R3.4/R4.2)
transition submit_disp_accept: pending_submit -> disputed do next.m2 == submitted and next.outcome == ok
transition submit_disp_reject: pending_submit -> disputed do next.outcome == err

# 3. resolve_dispute while another SUBMITTED milestone passed deadline during dispute (R3.2, R4.2, R4.4)
transition res_keep_deadline: pending_resolve -> active do next.m1 == released and not next.m1_due and (next.m2_due <-> (m2_due or m2_expired_in_disp)) and not next.m2_expired_in_disp and next.outcome == ok
transition res_pause_deadline: pending_resolve -> active when m2_expired_in_disp do next.m1 == released and not next.m1_due and not next.m2_expired_in_disp and next.outcome == ok

# 4. cancel_escrow when milestone is SUBMITTED, overdue, or already RELEASED (R5.1-R5.3 vs R3.2)
transition cancel_accept_open: pending_cancel -> cancelled when m1 != released do next.m1 == cancelled and next.m2 == cancelled and next.outcome == ok
transition cancel_accept_partial: pending_cancel -> cancelled when m1 == released do next.m2 == cancelled and next.outcome == ok
transition cancel_reject: pending_cancel -> active when m1 == submitted or m1 == released do next.outcome == err
transition cancel_autorelease_due: pending_cancel -> cancelled when m1_due do next.m1 == released and next.m2 == cancelled and not next.m1_due and next.outcome == ok

invariant state != disputed or m1 == submitted
