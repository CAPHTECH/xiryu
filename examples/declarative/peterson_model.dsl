var flag0
var flag1
int turn 0..1
enum pc0 = idle | wait | crit
enum pc1 = idle | wait | crit

init not flag0 and not flag1
init pc0==idle and pc1==idle
init turn==0

action p0_req:   pc0==idle => next.pc0==wait and next.flag0 and next.turn==1
action p0_enter: pc0==wait and (not flag1 or turn==0) => next.pc0==crit
action p0_exit:  pc0==crit => next.pc0==idle and not next.flag0

action p1_req:   pc1==idle => next.pc1==wait and next.flag1 and next.turn==0
action p1_enter: pc1==wait and (not flag0 or turn==1) => next.pc1==crit
action p1_exit:  pc1==crit => next.pc1==idle and not next.flag1
