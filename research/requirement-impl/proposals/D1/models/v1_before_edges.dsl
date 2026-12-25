# Escrow v1 numeric/idempotency/error-precedence model (SPEC_v1.md promises only)
mode bmc
horizon 4

states idle, req_split, split_done, idem_set, req_retry, replayed, conflicted, req_bad
initial idle
roles arbiter, caller, engine

int rel_cents 0..3
int ref_cents 0..3
int tiny_rel 0..1
int tiny_ref 0..1
enum idem_out = none | cached_snapshot | conflict_err
enum err_out = none | auth_err | val_err | not_found_err | state_err

init rel_cents == 0 and ref_cents == 0 and tiny_rel == 0 and tiny_ref == 0 and idem_out == none and err_out == none

transition call_split: idle -> req_split by arbiter
transition split_floor: req_split -> split_done by engine do next.rel_cents == 1 and next.ref_cents == 2 and next.tiny_rel == 0 and next.tiny_ref == 1
transition split_ceil: req_split -> split_done by engine do next.rel_cents == 2 and next.ref_cents == 1 and next.tiny_rel == 1 and next.tiny_ref == 0

transition first_call_k: idle -> idem_set by caller
transition retry_diff_k: idem_set -> req_retry by caller
transition idem_replay: req_retry -> replayed by engine do next.idem_out == cached_snapshot
transition idem_conflict: req_retry -> conflicted by engine do next.idem_out == conflict_err

transition bad_call: idle -> req_bad by caller
transition bad_auth: req_bad -> conflicted by engine do next.err_out == auth_err
transition bad_val: req_bad -> conflicted by engine do next.err_out == val_err
transition bad_nf: req_bad -> conflicted by engine do next.err_out == not_found_err
transition bad_state: req_bad -> conflicted by engine do next.err_out == state_err

forbid state == split_done and rel_cents + ref_cents != 3
forbid state == split_done and tiny_rel + tiny_ref != 1
