mode bmc
steps 8
states active, disputed, deciding_fin, deciding_fin_disp, deciding_prop
initial active

enum arb_prop = none | by_buyer | by_seller
enum fin_actor = none | buyer | seller | arbiter
enum outcome = none | ok | auth_err | state_err
flags ready

init arb_prop == none and fin_actor == none and outcome == none

transition in_prop_buyer: active -> active when arb_prop == none do next.arb_prop == by_buyer and not next.ready and next.outcome == ok
transition in_cool: active -> active when arb_prop != none set ready do next.outcome == ok and next.fin_actor == none
transition in_dispute: active -> disputed do next.outcome == ok and next.fin_actor == none
transition in_prop_disputed: disputed -> deciding_prop do next.outcome == none
transition in_fin_buyer: active -> deciding_fin when arb_prop != none and ready do next.fin_actor == buyer and next.outcome == none
transition in_fin_seller: active -> deciding_fin when arb_prop != none and ready do next.fin_actor == seller and next.outcome == none
transition in_fin_arbiter: active -> deciding_fin when arb_prop != none and ready do next.fin_actor == arbiter and next.outcome == none
transition in_fin_disputed: disputed -> deciding_fin_disp when arb_prop != none and ready do next.fin_actor == seller and next.outcome == none

# v2 Q3: frozen in DISPUTED
transition r_prop_disp_reject: deciding_prop -> disputed do next.outcome == state_err
transition r_fin_disp_reject: deciding_fin_disp -> disputed do next.outcome == state_err
# v2 Q4: counterparty confirmation only
transition r_fin_ok_seller: deciding_fin -> active when arb_prop == by_buyer and fin_actor == seller do next.arb_prop == none and not next.ready and next.outcome == ok
transition r_fin_reject_proposer: deciding_fin -> active when arb_prop == by_buyer and fin_actor == buyer do next.outcome == auth_err
transition r_fin_reject_arbiter: deciding_fin -> active when fin_actor == arbiter do next.outcome == auth_err

invariant (outcome != ok) or (fin_actor != arbiter)
