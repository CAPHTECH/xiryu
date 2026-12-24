mode bmc
steps 8
states created, active, disputed, completed, cancelled
initial created

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
enum disp_target = none | t1 | t2
int funded 0..2
int released 0..2
int refunded 0..2
int held 0..2
flags m1_due, m2_due, m2_due_in_disp

init m1 == pending and m2 == pending and disp_target == none
init funded == 0 and released == 0 and refunded == 0 and held == 0

transition fund: created -> active when funded == 0 do next.funded == 2 and next.held == 2
transition submit_m1: active -> active when m1 == pending do next.m1 == submitted
transition submit_m2: active -> active when m2 == pending do next.m2 == submitted
transition clock_expire: active -> active when m1 == submitted or m2 == submitted do (next.m1_due <-> (m1_due or m1 == submitted)) and (next.m2_due <-> (m2_due or m2 == submitted))
transition clock_expire_disp: disputed -> disputed when (disp_target == t1 and m2 == submitted and not m2_due) set m2_due_in_disp

transition approve_m1_open: active -> active when m1 == submitted and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due
transition approve_m1_done: active -> completed when m1 == submitted and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due
transition approve_m2_open: active -> active when m2 == submitted and m1 != released and m1 != refunded and m1 != split do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due
transition approve_m2_done: active -> completed when m2 == submitted and (m1 == released or m1 == refunded or m1 == split) do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due

transition tick_m1_open: active -> active when m1 == submitted and m1_due and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due
transition tick_m1_done: active -> completed when m1 == submitted and m1_due and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and not next.m1_due
transition tick_m2_open: active -> active when m2 == submitted and m2_due and m1 != released and m1 != refunded and m1 != split do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due
transition tick_m2_done: active -> completed when m2 == submitted and m2_due and (m1 == released or m1 == refunded or m1 == split) do next.m2 == released and next.released == released + 1 and next.held == held - 1 and not next.m2_due
transition tick_disputed_noop: disputed -> disputed

# Q5: raise_dispute requires target milestone not overdue (clock() < review_deadline)
transition dispute_m1: active -> disputed when m1 == submitted and not m1_due do next.disp_target == t1
transition dispute_m2: active -> disputed when m2 == submitted and not m2_due do next.disp_target == t2
# Q6: on resolve, undisputed SUBMITTED m2 with review_deadline > raised_at pauses (m2_due stays false); already-overdue m2_due stays true
transition resolve_m1_release_open: disputed -> active when disp_target == t1 and m2 != released and m2 != refunded and m2 != split do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and not next.m2_due_in_disp
transition resolve_m1_refund_open: disputed -> active when disp_target == t1 and m2 != released and m2 != refunded and m2 != split do next.m1 == refunded and next.refunded == refunded + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and not next.m2_due_in_disp
# Q1: floor split for amount=1 favors buyer (released=0, refunded=1)
transition resolve_m1_split_open: disputed -> active when disp_target == t1 and m2 != released and m2 != refunded and m2 != split do next.m1 == split and next.refunded == refunded + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and not next.m2_due_in_disp
transition resolve_m1_release_done: disputed -> completed when disp_target == t1 and (m2 == released or m2 == refunded or m2 == split) do next.m1 == released and next.released == released + 1 and next.held == held - 1 and next.disp_target == none and not next.m1_due and not next.m2_due_in_disp
transition resolve_m2_release_open: disputed -> active when disp_target == t2 and m1 != released and m1 != refunded and m1 != split do next.m2 == released and next.released == released + 1 and next.held == held - 1 and next.disp_target == none and not next.m2_due and not next.m2_due_in_disp

# Q2/Q3: cancel_escrow only in CREATED, or ACTIVE when EVERY milestone is still PENDING
transition cancel_created: created -> cancelled do next.m1 == cancelled and next.m2 == cancelled
transition cancel_active_all_pending: active -> cancelled when m1 == pending and m2 == pending do next.m1 == cancelled and next.m2 == cancelled and next.refunded == refunded + held and next.held == 0

invariant released + refunded + held == funded
invariant (state != completed and state != cancelled) or held == 0
invariant (state != disputed) or disp_target != none
invariant (state == disputed) or disp_target == none
invariant (state != cancelled) or funded == 0 or (m1 == cancelled and m2 == cancelled)
invariant not m2_due_in_disp or (state == disputed and disp_target == t1 and not m2_due)
