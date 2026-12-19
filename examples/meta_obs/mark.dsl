mode bmc
steps 2
states pending, complete
initial pending
flags recorded
transition finish: pending -> complete apply mark_flag(recorded)
invariant state == pending -> not recorded
