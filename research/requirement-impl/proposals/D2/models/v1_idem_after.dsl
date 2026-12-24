mode induction
steps 5

states created, active, disputed, completed
initial created

enum res = none | snap_orig | snap_new | err_val | err_auth | err_nf | err_conflict | err_state
flags key_used_create, key_used_fund

init res == none and not key_used_create and not key_used_fund

transition create_k: created -> created when not key_used_create set key_used_create do next.res == snap_orig
transition fund_ok: created -> active set key_used_fund do next.res == snap_new
transition complete: active -> completed do next.res == snap_new
transition dispute: active -> disputed do next.res == snap_new

transition retry_fund_exact: active -> active when key_used_fund do next.res == snap_orig
transition retry_fund_diff_amt: active -> active when key_used_fund do next.res == err_conflict
transition reuse_key_diff_op: created -> created when key_used_create do next.res == err_conflict
transition retry_wrong_actor: active -> active when key_used_fund do next.res == err_conflict
transition retry_fund_exact_completed: completed -> completed when key_used_fund do next.res == snap_orig

transition unauth_on_completed: completed -> completed do next.res == err_auth
transition unauth_bad_ms: active -> active do next.res == err_auth
transition unauth_bad_arg: active -> active do next.res == err_val
transition missing_escrow_bad_arg: created -> created do next.res == err_nf
transition tick_explicit_disputed: disputed -> disputed do next.res == snap_new

forbid state == completed and res == snap_orig and not key_used_fund
forbid state == completed and res == err_conflict and not key_used_fund
