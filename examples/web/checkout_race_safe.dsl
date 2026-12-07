# Safe Web/BFF checkout race reconciliation (`--domain protocol`).
# User clicks "Pay", browser times out, and user clicks Cancel/Retry while the payment
# gateway's `webhook_succeeded` arrives out of order. State-monotone BFF reconciliation
# enters `cancel_requested` on timeout and commits `cancelled` only after the gateway confirms
# the payment intent was voided unpaid, keeping UI and ledger consistent (`mode induction`).
mode induction
steps 1

var ledger_paid
var browser_timed_out
enum order_status = cart | processing | cancel_requested | cancelled | paid
enum ui_state = show_checkout | show_processing | show_cancelled | show_paid

init not ledger_paid and not browser_timed_out and order_status == cart and ui_state == show_checkout

action click_pay: order_status == cart => next.order_status == processing and next.ui_state == show_processing
action browser_timeout: order_status == processing and not browser_timed_out => next.browser_timed_out
action user_request_cancel_on_timeout: order_status == processing and browser_timed_out and not ledger_paid => next.order_status == cancel_requested
action gateway_confirm_void_unpaid: order_status == cancel_requested and not ledger_paid => next.order_status == cancelled and next.ui_state == show_cancelled
action gateway_webhook_succeeded: (order_status == processing or order_status == cancel_requested) and not ledger_paid => next.ledger_paid and next.order_status == paid and next.ui_state == show_paid
action reconcile_ui_after_timeout: browser_timed_out and order_status == paid => next.ui_state == show_paid and not next.browser_timed_out

never ledger_paid and (order_status == cancelled or ui_state == show_cancelled)
never ui_state == show_paid and not ledger_paid
invariant ledger_paid <-> (order_status == paid)
invariant (order_status == paid) <-> (ui_state == show_paid)
invariant (order_status == cancelled) <-> (ui_state == show_cancelled)
