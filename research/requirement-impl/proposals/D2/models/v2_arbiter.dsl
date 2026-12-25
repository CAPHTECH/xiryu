mode induction
steps 5

states created, active, disputed, warranty, completed, cancelled, d_prop_disp, d_fin_disp, d_fin_actor, d_term_pend
initial created

enum arb = arb1 | arb2
enum outcome = ok | err_state | err_auth
flags pending, cool_done, disp_resolved_by_arb2

init arb == arb1 and outcome == ok and not pending and not cool_done and not disp_resolved_by_arb2

transition fund: created -> active
transition prop_active: active -> active when not pending set pending clear cool_done do next.outcome == ok
transition prop_disputed: disputed -> d_prop_disp when not pending
transition i_pd_allow: d_prop_disp -> disputed set pending clear cool_done do next.outcome == ok
transition i_pd_block: d_prop_disp -> disputed do next.outcome == err_state

transition elapse_active: active -> active when pending and not cool_done set cool_done
transition elapse_disp: disputed -> disputed when pending and not cool_done set cool_done
transition dispute: active -> disputed

transition fin_by_party: active -> active when pending and cool_done and arb == arb1 do next.arb == arb2 and next.outcome == ok clear pending, cool_done
transition fin_in_disp: disputed -> d_fin_disp when pending and cool_done and arb == arb1
transition i_fd_allow: d_fin_disp -> disputed do next.arb == arb2 and next.outcome == ok clear pending, cool_done
transition i_fd_block: d_fin_disp -> disputed do next.outcome == err_state

transition fin_by_nonparty: active -> d_fin_actor when pending and cool_done and arb == arb1
transition i_fa_allow: d_fin_actor -> active do next.arb == arb2 and next.outcome == ok clear pending, cool_done
transition i_fa_auth: d_fin_actor -> active do next.outcome == err_auth

transition resolve_arb2: disputed -> active when arb == arb2 set disp_resolved_by_arb2 do next.outcome == ok
transition complete_with_pend: active -> d_term_pend when pending
transition i_tp_clear: d_term_pend -> completed clear pending, cool_done
transition i_tp_keep: d_term_pend -> completed

forbid state == completed and outcome == err_auth
forbid disp_resolved_by_arb2 and arb != arb2
