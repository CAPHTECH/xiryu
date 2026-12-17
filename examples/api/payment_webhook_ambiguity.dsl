# Order Fulfillment Webhook Handler (`--domain workflow`).
# Current safety requirements prevent shipping more times than payment-success
# webhooks received (verified for all depths by `xiryu check --domain workflow`).
# However, receiving a duplicate `recv_payment_ok` webhook satisfies those safety
# requirements under BOTH `dedup_ignore` (1 shipment) and `ship_order` (2 shipments).
# Run `xiryu ambiguity` to surface this choice for human judgment rather than
# silently guessing whether duplicate webhooks should be deduplicated.
mode induction
horizon 4

states ready, processing
initial ready
roles payment_gateway, fulfillment_worker
flags already_shipped
counter payments_received 2
counter shipments 2

transition recv_payment_ok: ready -> processing by payment_gateway when payments_received < 2 inc payments_received
transition ship_order: processing -> ready by fulfillment_worker when shipments < 2 inc shipments set already_shipped
transition dedup_ignore: processing -> ready by fulfillment_worker when already_shipped

forbid shipments > payments_received
forbid state == processing and shipments >= payments_received
