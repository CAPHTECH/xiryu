mode bmc
horizon 4
states created, reserved, paid
initial created
roles customer
flags inventory_ok

transition skip_reserve: created -> paid by customer
require_before paid inventory_ok
