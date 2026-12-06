mode ltl
horizon 3
states created, reserved, paid
initial created
roles system

transition reserve: created -> reserved by system
transition retry_hold: reserved -> reserved by system
transition capture: reserved -> paid by system
transition done_loop: paid -> paid by system

fair retry_hold
must_settle reserved -> paid
