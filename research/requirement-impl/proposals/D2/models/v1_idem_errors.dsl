mode induction
steps 5

states created, active, completed, d_dup_key, d_diff_op, d_diff_actor, d_bad_auth_state, d_bad_auth_nf, d_bad_auth_val, d_bad_nonexist_val, d_tick_disp, disputed
initial created

enum res = none | snap_orig | snap_new | err_val | err_auth | err_nf | err_conflict | err_state
flags key_used_create, key_used_fund

init res == none and not key_used_create and not key_used_fund

transition create_k: created -> created when not key_used_create set key_used_create do next.res == snap_orig
transition fund_ok: created -> active set key_used_fund do next.res == snap_new
transition complete: active -> completed do next.res == snap_new
transition dispute: active -> disputed do next.res == snap_new

transition retry_fund_diff_amt: active -> d_dup_key when key_used_fund
transition i_dup_conflict: d_dup_key -> active do next.res == err_conflict
transition i_dup_replay: d_dup_key -> active do next.res == snap_orig
transition i_dup_val: d_dup_key -> active do next.res == err_val

transition reuse_key_diff_op: created -> d_diff_op when key_used_create
transition i_op_conflict: d_diff_op -> created do next.res == err_conflict
transition i_op_replay: d_diff_op -> created do next.res == snap_orig
transition i_op_apply: d_diff_op -> active do next.res == snap_new

transition retry_wrong_actor: active -> d_diff_actor when key_used_fund
transition i_act_auth: d_diff_actor -> active do next.res == err_auth
transition i_act_conflict: d_diff_actor -> active do next.res == err_conflict
transition i_act_replay: d_diff_actor -> active do next.res == snap_orig

transition unauth_on_completed: completed -> d_bad_auth_state
transition i_as_auth: d_bad_auth_state -> completed do next.res == err_auth
transition i_as_state: d_bad_auth_state -> completed do next.res == err_state

transition unauth_bad_ms: active -> d_bad_auth_nf
transition i_an_auth: d_bad_auth_nf -> active do next.res == err_auth
transition i_an_nf: d_bad_auth_nf -> active do next.res == err_nf

transition unauth_bad_arg: active -> d_bad_auth_val
transition i_av_auth: d_bad_auth_val -> active do next.res == err_auth
transition i_av_val: d_bad_auth_val -> active do next.res == err_val

transition missing_escrow_bad_arg: created -> d_bad_nonexist_val
transition i_nv_nf: d_bad_nonexist_val -> created do next.res == err_nf
transition i_nv_val: d_bad_nonexist_val -> created do next.res == err_val

transition tick_explicit_disputed: disputed -> d_tick_disp
transition i_td_noop: d_tick_disp -> disputed do next.res == snap_new
transition i_td_err: d_tick_disp -> disputed do next.res == err_state

forbid state == completed and res == snap_orig and not key_used_fund
