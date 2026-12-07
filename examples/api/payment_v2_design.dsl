# Internal v2 Async Payment Service Design (`--design-domain workflow`).
# Refines v1's `pending` and `authorized` states into asynchronous fraud screening,
# bounded gateway timeout retries, authorization webhook handling, and settlement queueing.
mode induction
horizon 1

states received, fraud_screening, gateway_retry, auth_webhook_ok, settlement_queued, settled
initial received
roles customer, risk_engine, gateway_webhook, settlement_worker
flags risk_passed, gateway_authed
counter auth_retries 2

assume (state == received or state == fraud_screening) -> (not risk_passed and not gateway_authed)
assume state == gateway_retry -> (risk_passed and not gateway_authed)
assume (state == auth_webhook_ok or state == settlement_queued or state == settled) -> (risk_passed and gateway_authed)

transition submit_payment: received -> fraud_screening by customer
transition pass_fraud_check: fraud_screening -> gateway_retry by risk_engine set risk_passed
transition retry_gateway_timeout: gateway_retry -> gateway_retry by gateway_webhook when auth_retries < 2 inc auth_retries
transition receive_auth_webhook: gateway_retry -> auth_webhook_ok by gateway_webhook when risk_passed set gateway_authed
transition enqueue_settlement: auth_webhook_ok -> settlement_queued by settlement_worker when risk_passed and gateway_authed
transition settle_capture: settlement_queued -> settled by gateway_webhook when risk_passed and gateway_authed

forbid_state settled when not (risk_passed and gateway_authed)
