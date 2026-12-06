mode ltl_complete
horizon 1
states created, reserved, paid
initial created
roles system

transition reserve: created -> reserved by system
transition capture: reserved -> paid by system
transition done_loop: paid -> paid by system

weak_fair capture
must_settle reserved -> paid
