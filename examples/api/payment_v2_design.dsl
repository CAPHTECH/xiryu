# Internal v2 Async Payment Service Design (`--design-domain workflow`).
# Refines v1's `pending` and `authorized` states into asynchronous fraud screening,
# bounded gateway timeout retries, authorization webhook handling, and settlement queueing.
mode induction
horizon 6

states received, fraud_screening, gateway_retry, auth_webhook_ok, settlement_queued, settled
initial received
roles customer, risk_engine, gateway_webhook, settlement_worker
flags risk_passed, gateway_authed
counter auth_retries 3

transition submit_payment: received -> fraud_screening by customer
transition dispatch_async_checks: fraud_screening -> gateway_retry by settlement_worker
transition pass_fraud_check: gateway_retry -> gateway_retry by risk_engine set risk_passed
transition retry_gateway_timeout: gateway_retry -> gateway_retry by gateway_webhook when auth_retries < 2 inc auth_retries
transition receive_auth_webhook: gateway_retry -> gateway_retry by gateway_webhook set gateway_authed
transition complete_authorization: gateway_retry -> auth_webhook_ok by gateway_webhook when risk_passed and gateway_authed
transition enqueue_settlement: auth_webhook_ok -> settlement_queued by settlement_worker
transition settle_capture: settlement_queued -> settled by gateway_webhook

forbid auth_retries > 2
forbid_state auth_webhook_ok when not (risk_passed and gateway_authed)
forbid_state settlement_queued when not (risk_passed and gateway_authed)
forbid_state settled when not (risk_passed and gateway_authed)
