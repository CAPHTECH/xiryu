mode ltl_complete
steps 1

include peterson_model.dsl

action p0_stay: pc0==idle or pc0==crit => true
action p1_stay: pc1==idle or pc1==crit => true

weak_fair p0_enter
weak_fair p0_exit
weak_fair p1_enter
weak_fair p1_exit

eventually_enters pc0==wait -> pc0==crit
eventually_enters pc1==wait -> pc1==crit
