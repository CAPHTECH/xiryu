# Unsafe Payment + Inventory Saga (`--domain protocol`):
# 1. Omits `Idempotency-Key` deduplication on payment retries after a gateway timeout,
#    allowing a retry to double-charge the customer (`charged == 2`).
# 2. Omits compensating release when payment fails, leaking reserved stock forever.
mode ltl_complete
steps 4

int stock 0..2
int reserved 0..2
int sold 0..2
int charged 0..2
enum order_state = pending | stock_reserved | paid_pending_ack | confirmed | pay_failed

init stock == 2 and reserved == 0 and sold == 0 and charged == 0 and order_state == pending

action reserve_stock: order_state == pending and stock > 0 and reserved == 0 => next.order_state == stock_reserved and next.stock == stock - 1 and next.reserved == reserved + 1
# BUG: gateway debits card on timeout without recording an Idempotency-Key, so retry debits again!
action charge_card_timeout_no_idem: order_state == stock_reserved and charged < 2 => next.charged == charged + 1
action charge_card_retry_blind: order_state == stock_reserved and charged < 2 => next.order_state == paid_pending_ack and next.charged == charged + 1
action charge_card_declined: order_state == stock_reserved and charged == 0 => next.order_state == pay_failed
action confirm_order: order_state == paid_pending_ack and reserved > 0 and sold < 2 => next.order_state == confirmed and next.reserved == reserved - 1 and next.sold == sold + 1
# BUG: terminal stall includes `pay_failed` with no compensating stock release.
action terminal_stall: order_state == confirmed or order_state == pay_failed => true

weak_fair reserve_stock
weak_fair charge_card_retry_blind
weak_fair confirm_order

leads_to charged > 1 -> false
leads_to (order_state == pay_failed and reserved > 0) -> (reserved == 0 and stock == 2)
