mode bmc
horizon 5
states created, reserved, paid, settled
initial created
roles customer, cashier
flags inventory_ok
counter attempts 3

transition reserve: created -> reserved by customer set inventory_ok inc attempts
transition pay: reserved -> paid by customer when inventory_ok
transition settle: paid -> settled by cashier

require_before paid inventory_ok
forbid_state settled when not inventory_ok
