# Escrow v1 settled model (SPEC_v1.md + v1/answers.json Q1-Q6, Q11; Q7/Q12 defaults)
mode bmc
horizon 8

states created, active, disputed, completed, cancelled
initial created
roles buyer, seller, arbiter, clock, engine

enum m1 = pending | submitted | released | refunded | split | cancelled
enum m2 = pending | submitted | released | refunded | split | cancelled
flags m1_due, m2_due, m1_ts, m2_ts, disp_m1, m2_had_time, idem_k
int funded 0..6
int released 0..6
int refunded 0..6
int held 0..6
int err 0..2

init m1 == pending and m2 == pending and funded == 0 and released == 0 and refunded == 0 and held == 0 and err == 0

transition fund: created -> active by buyer do next.funded == 6 and next.held == 6 and next.err == 0
transition submit_m1: active -> active by seller when m1 == pending do next.m1 == submitted and not next.m1_due and next.err == 0
transition submit_m2: active -> active by seller when m2 == pending do next.m2 == submitted and not next.m2_due and next.err == 0
transition expire_m1: active -> active by clock when m1 == submitted and not m1_due set m1_due
transition expire_m2: active -> active by clock when m2 == submitted and not m2_due set m2_due
transition expire_m2_disp: disputed -> disputed by clock when m2 == submitted and not m2_due set m2_due
transition approve_m1_cont: active -> active by buyer when m1 == submitted and (m2 == pending or m2 == submitted) do next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 3 and next.held == held - 3 and next.err == 0
transition approve_m1_done: active -> completed by buyer when m1 == submitted and m2 != pending and m2 != submitted do next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 3 and next.held == held - 3 and next.err == 0

# Q3: raise_dispute rejected when m1_due; Q4: record whether m2 had remaining window (m2_had_time)
transition dispute_m1: active -> disputed by buyer when m1 == submitted and not m1_due do next.disp_m1 and (next.m2_had_time <-> (m2 == submitted and not m2_due)) and next.err == 0
transition dispute_m1_late: active -> active by buyer when m1 == submitted and m1_due do next.err == 1
# Q11: whole-escrow freeze while DISPUTED
transition submit_m2_disputed: disputed -> disputed by seller when m2 == pending do next.err == 1
transition dispute_m2_disputed: disputed -> disputed by buyer when m2 == submitted do next.err == 1
transition cancel_disputed: disputed -> disputed by buyer do next.err == 1

# Q4: resolve_dispute keeps m2_due false if m2_had_time (shifted forward), else keeps m2_due
# Q1: split floors seller share: 3 cents @ 5000 bps -> released=1, refunded=2
transition resolve_rel_cont: disputed -> active by arbiter when disp_m1 and (m2 == pending or m2 == submitted) do next.m1 == released and not next.disp_m1 and next.m1_ts and (next.m2_due <-> (m2 == submitted and not m2_had_time and m2_due)) and next.released == released + 3 and next.held == held - 3 and next.err == 0
transition resolve_rel_done: disputed -> completed by arbiter when disp_m1 and m2 != pending and m2 != submitted do next.m1 == released and not next.disp_m1 and next.m1_ts and next.released == released + 3 and next.held == held - 3 and next.err == 0
transition resolve_ref_cont: disputed -> active by arbiter when disp_m1 and (m2 == pending or m2 == submitted) do next.m1 == refunded and not next.disp_m1 and next.m1_ts and (next.m2_due <-> (m2 == submitted and not m2_had_time and m2_due)) and next.refunded == refunded + 3 and next.held == held - 3 and next.err == 0
transition resolve_split_cont: disputed -> active by arbiter when disp_m1 and (m2 == pending or m2 == submitted) do next.m1 == split and not next.disp_m1 and next.m1_ts and (next.m2_due <-> (m2 == submitted and not m2_had_time and m2_due)) and next.released == released + 1 and next.refunded == refunded + 2 and next.held == held - 3 and next.err == 0
transition resolve_split_done: disputed -> completed by arbiter when disp_m1 and m2 != pending and m2 != submitted do next.m1 == split and not next.disp_m1 and next.m1_ts and next.released == released + 1 and next.refunded == refunded + 2 and next.held == held - 3 and next.err == 0

# Q12: tick auto-releases due m2 and completes escrow if m1 terminal
transition tick_m2_cont: active -> active by clock when m2 == submitted and m2_due and (m1 == pending or m1 == submitted) do next.m2 == released and not next.m2_due and next.m2_ts and next.released == released + 3 and next.held == held - 3 and next.err == 0
transition tick_m2_done: active -> completed by clock when m2 == submitted and m2_due and m1 != pending and m1 != submitted do next.m2 == released and not next.m2_due and next.m2_ts and next.released == released + 3 and next.held == held - 3 and next.err == 0

# Q5/Q6/Q7: cancel allowed only in CREATED (settled_at stays None) or ACTIVE with all PENDING
transition cancel_created: created -> cancelled by buyer do next.m1 == cancelled and next.m2 == cancelled and not next.m1_ts and not next.m2_ts and next.err == 0
transition cancel_active_pend: active -> cancelled by buyer when m1 == pending and m2 == pending do next.m1 == cancelled and next.m2 == cancelled and next.m1_ts and next.m2_ts and next.refunded == refunded + held and next.held == 0 and next.err == 0
transition cancel_active_rej: active -> active by buyer when m1 != pending or m2 != pending do next.err == 1

# Q2: idempotency key mismatch raises ConflictError (err == 2) without mutating state
transition idem_record: active -> active by engine when not idem_k set idem_k do next.err == 0
transition idem_mismatch: active -> active by engine when idem_k do next.err == 2

forbid released + refunded + held != funded
forbid state == completed and held != 0
forbid state == cancelled and held != 0
forbid state == created and funded != 0
forbid state == active and funded != 6
forbid state == disputed and not disp_m1
forbid state == active and disp_m1
