# Multi-tenant BOLA / IDOR authorization boundary model (Issue #398).
# Written from requirements & threat model BEFORE reading implementation code.
mode bmc
steps 4

enum caller = anon | tenant_a | tenant_b
var order_a_read

init caller == anon and not order_a_read

#: Switch request context to tenant_a (clears per-request read result).
action set_caller_a: true => next.caller == tenant_a and not next.order_a_read

#: Switch request context to tenant_b (clears per-request read result).
action set_caller_b: true => next.caller == tenant_b and not next.order_a_read

#: Read tenant_a's order; permitted ONLY when caller == tenant_a.
#: src: examples/security/code_logic/bola_impl.py#fn:OrderStore.read_order
action read_order_a: caller == tenant_a => next.order_a_read

forbid_boundary_bypass order_a_read and caller != tenant_a
