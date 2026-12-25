# Escrow v1 lifecycle model (SPEC_v1.md promises only; open outcomes left nondeterministic)
mode bmc
horizon 8

states created, active, disputed, completed, cancelled
initial created
roles buyer, seller, arbiter, clock, engine

enum m1 = pending | submitted | released | cancelled
enum m2 = pending | submitted | released | cancelled
enum op = none | req_cancel | req_approve_m1 | req_dispute_m1 | req_resolve_m1
flags m1_due, m2_due, m1_ts, m2_ts
int funded 0..2
int released 0..2
int refunded 0..2
int held 0..2
int err 0..1

init m1 == pending and m2 == pending and op == none and funded == 0 and released == 0 and refunded == 0 and held == 0 and err == 0

transition fund: created -> active by buyer when op == none do next.funded == 2 and next.held == 2 and next.err == 0
transition submit_m1: active -> active by seller when op == none and m1 == pending do next.m1 == submitted and next.err == 0
transition submit_m2: active -> active by seller when op == none and m2 == pending do next.m2 == submitted and next.err == 0
transition expire_m1: active -> active by clock when op == none and m1 == submitted and not m1_due set m1_due
transition expire_m2: active -> active by clock when op == none and m2 == submitted and not m2_due set m2_due
transition expire_m2_disp: disputed -> disputed by clock when op == none and m2 == submitted and not m2_due set m2_due

transition call_approve_m1: active -> active by buyer when op == none and m1 == submitted do next.op == req_approve_m1
transition app_m1_ok: active -> active by engine when op == req_approve_m1 do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 1 and next.held == held - 1 and next.err == 0
transition app_m1_late_err: active -> active by engine when op == req_approve_m1 and m1_due do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 1 and next.held == held - 1 and next.err == 1

transition call_cancel: * -> * by buyer when op == none and (state == created or state == active) do next.op == req_cancel
transition cancel_created_nots: created -> cancelled by engine when op == req_cancel do next.op == none and next.m1 == cancelled and next.m2 == cancelled and not next.m1_ts and not next.m2_ts and next.err == 0
transition cancel_created_ts: created -> cancelled by engine when op == req_cancel do next.op == none and next.m1 == cancelled and next.m2 == cancelled and next.m1_ts and next.m2_ts and next.err == 0
transition cancel_act_pend: active -> cancelled by engine when op == req_cancel and m1 == pending and m2 == pending do next.op == none and next.m1 == cancelled and next.m2 == cancelled and next.m1_ts and next.m2_ts and next.refunded == refunded + held and next.held == 0 and next.err == 0
transition cancel_act_sub_ok: active -> cancelled by engine when op == req_cancel and m1 == submitted and m2 == pending do next.op == none and next.m1 == cancelled and next.m2 == cancelled and next.m1_ts and next.m2_ts and next.refunded == refunded + held and next.held == 0 and next.err == 0
transition cancel_act_sub_err: active -> active by engine when op == req_cancel and m1 == submitted do next.op == none and next.err == 1
transition cancel_act_part_ok: active -> cancelled by engine when op == req_cancel and m1 == released and m2 == pending do next.op == none and next.m2 == cancelled and next.m2_ts and next.refunded == refunded + held and next.held == 0 and next.err == 0
transition cancel_act_part_err: active -> active by engine when op == req_cancel and m1 == released and m2 == pending do next.op == none and next.err == 1

transition call_dispute_m1: active -> active by buyer when op == none and m1 == submitted do next.op == req_dispute_m1
transition disp_enter: active -> disputed by engine when op == req_dispute_m1 do next.op == none and next.err == 0
transition disp_late_auto: active -> active by engine when op == req_dispute_m1 and m1_due do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 1 and next.held == held - 1 and next.err == 1

transition call_resolve_m1: disputed -> disputed by arbiter when op == none and m1 == submitted do next.op == req_resolve_m1
transition res_keep_due: disputed -> active by engine when op == req_resolve_m1 and m2 == submitted do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 1 and next.held == held - 1 and next.err == 0
transition res_pause_due: disputed -> active by engine when op == req_resolve_m1 and m2 == submitted and m2_due do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and not next.m2_due and next.released == released + 1 and next.held == held - 1 and next.err == 0
transition res_m2_pend: disputed -> active by engine when op == req_resolve_m1 and m2 == pending do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 1 and next.held == held - 1 and next.err == 0
transition res_m2_term: disputed -> completed by engine when op == req_resolve_m1 and (m2 == released or m2 == cancelled) do next.op == none and next.m1 == released and not next.m1_due and next.m1_ts and next.released == released + 1 and next.held == held - 1 and next.err == 0

transition tick_m2: active -> active by clock when op == none and m2 == submitted and m2_due do next.m2 == released and not next.m2_due and next.m2_ts and next.released == released + 1 and next.held == held - 1 and next.err == 0
transition finish: active -> completed by engine when op == none and m1 != pending and m1 != submitted and m2 != pending and m2 != submitted

forbid released + refunded + held != funded
forbid state == completed and held != 0
forbid state == cancelled and held != 0
forbid state == created and funded != 0
forbid state == active and funded != 2
