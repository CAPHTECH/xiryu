# Safe Payment + Inventory Saga with `Idempotency-Key`, Refund & Stock Compensation (`--domain protocol`).
# Verifies both safety (no double charge across network timeout retries, no confirmed order
# without payment, no unrefunded charge on compensated/cancelled orders, conserved
# `stock + reserved + sold == 2`) and liveness (`pay_failed` always refunds any timed-out
# debit and releases reserved inventory) under `mode ltl_complete`.
mode ltl_complete
steps 5

int stock 0..2
int reserved 0..2
int sold 0..2
int charged 0..2
var gateway_idem_recorded
enum order_state = pending | stock_reserved | paid_pending_ack | confirmed | pay_failed | compensated

init stock == 2 and reserved == 0 and sold == 0 and charged == 0 and not gateway_idem_recorded and order_state == pending

action reserve_stock: order_state == pending and stock > 0 and reserved == 0 => next.order_state == stock_reserved and next.stock == stock - 1 and next.reserved == reserved + 1
# Gateway debits card and stores `Idempotency-Key`, but HTTP response times out before Saga advances.
action charge_card_timeout_after_debit: order_state == stock_reserved and not gateway_idem_recorded and charged < 2 => next.charged == charged + 1 and next.gateway_idem_recorded
# Direct first-attempt payment success.
action charge_card_first_ok: order_state == stock_reserved and not gateway_idem_recorded and charged < 2 => next.order_state == paid_pending_ack and next.charged == charged + 1 and next.gateway_idem_recorded
# Retry with same `Idempotency-Key` replays cached success without charging the card a second time.
action charge_card_retry_dedup: order_state == stock_reserved and gateway_idem_recorded => next.order_state == paid_pending_ack
# Payment declined cleanly before any debit; triggers compensating stock release.
action charge_card_declined: order_state == stock_reserved and not gateway_idem_recorded and charged == 0 => next.order_state == pay_failed
# Checkout aborts/expires after a timed-out debit; enters `pay_failed` so compensation refunds and releases stock.
action abort_after_timeout_debit: order_state == stock_reserved and gateway_idem_recorded and charged > 0 => next.order_state == pay_failed
action confirm_order: order_state == paid_pending_ack and reserved > 0 and sold < 2 => next.order_state == confirmed and next.reserved == reserved - 1 and next.sold == sold + 1
action compensate_release_stock: order_state == pay_failed and charged == 0 and reserved > 0 and stock < 2 => next.order_state == compensated and next.reserved == reserved - 1 and next.stock == stock + 1
action compensate_refund_and_release: order_state == pay_failed and charged > 0 and reserved > 0 and stock < 2 => next.order_state == compensated and next.charged == charged - 1 and next.reserved == reserved - 1 and next.stock == stock + 1
action terminal_steady: order_state == confirmed or order_state == compensated => true

weak_fair reserve_stock
weak_fair charge_card_first_ok
weak_fair charge_card_retry_dedup
weak_fair confirm_order
weak_fair compensate_release_stock
weak_fair compensate_refund_and_release

# Safety obligations (encoded as G(bad -> F false) == G(not bad) on all fair runs)
leads_to charged > 1 -> false
leads_to (order_state == confirmed and charged != 1) -> false
leads_to (order_state == compensated and charged != 0) -> false
leads_to (stock + reserved + sold != 2) -> false

# Liveness obligations: failed payment always refunds any debit and releases reserved inventory
leads_to (order_state == pay_failed and (reserved > 0 or charged > 0)) -> (order_state == compensated and reserved == 0 and stock == 2 and charged == 0)
inevitable order_state == confirmed or order_state == compensated
