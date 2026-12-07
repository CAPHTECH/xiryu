# Unsafe Web/BFF checkout timeout & out-of-order webhook race (`--domain protocol`):
# User clicks "Pay" and browser HTTP request times out (`browser_timed_out`).
# Payment gateway delivers `webhook_succeeded` (`ledger_paid`), and then the user's
# delayed timeout-cancel request hits the BFF without a monotone finality guard,
# transitioning the order and UI to `cancelled` AFTER the customer was already charged!
mode bmc
steps 4

var ledger_paid
var browser_timed_out
enum order_status = cart | processing | cancelled | paid
enum ui_state = show_checkout | show_processing | show_cancelled | show_paid

init not ledger_paid and not browser_timed_out and order_status == cart and ui_state == show_checkout

action click_pay: order_status == cart => next.order_status == processing and next.ui_state == show_processing
action browser_timeout: order_status == processing and not browser_timed_out => next.browser_timed_out
action gateway_webhook_succeeded: order_status != cart and not ledger_paid => next.ledger_paid and next.order_status == paid and next.ui_state == show_paid
# BUG: non-monotone BFF cancel overwrites `paid` with `cancelled` when late timeout-cancel arrives!
action bff_blind_cancel_on_timeout: browser_timed_out => next.order_status == cancelled and next.ui_state == show_cancelled

never ledger_paid and (order_status == cancelled or ui_state == show_cancelled)
never ui_state == show_paid and not ledger_paid
