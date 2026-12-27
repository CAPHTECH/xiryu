# Example generated declarative spec demonstrating Issue #421 origin/synthetic annotations.
# Uses stable public names (reserve, pay, settle, inventory_ok) for check/meta/refine/diff.
mode bmc
horizon 5
states created, reserved, paid, settled
initial created
roles customer, cashier
flags inventory_ok
counter attempts 3

#: Reserve inventory (user-authored rule lowered by an external frontend)
#: src: api/orders.yaml:12
#: x.frontend.origin: openapi-gen/3.1
#: x.meta.role: user
#: x.meta.group: route/orders:reserve
transition reserve: created -> reserved by customer set inventory_ok inc attempts

#: Alternate reservation path without inventory check
#: src: api/orders.yaml:18
#: x.frontend.origin: openapi-gen/3.1
#: x.meta.role: user
#: x.meta.group: route/orders:reserve
transition backorder: created -> reserved by customer

#: Capture payment (grouped for noise-controlled reporting; guard is required)
#: src: api/orders.yaml:28
#: x.frontend.origin: openapi-gen/3.1
#: x.meta.role: user
#: x.meta.group: route/orders:pay
transition pay: reserved -> paid by customer when inventory_ok

#: Generator scaffolding transition excluded by default during `xiryu meta`
#: src: gen/scaffolding.ir:90
#: x.frontend.origin: openapi-gen/3.1
#: x.meta.role: synthetic
#: x.meta.group: gen/scaffolding:settle
transition settle: paid -> settled by cashier when inventory_ok

require_before paid inventory_ok
forbid_state settled when not inventory_ok
