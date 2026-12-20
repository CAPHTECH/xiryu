mode induction
horizon 6
states received, fraud_screening, gateway_retry
initial received
roles customer, settlement_worker, gateway_webhook
flags risk_passed, gateway_authed
counter auth_retries 3
transition submit_payment: received -> fraud_screening by customer
transition dispatch_async_checks: fraud_screening -> gateway_retry by settlement_worker
transition retry_gateway_timeout: gateway_retry -> gateway_retry by gateway_webhook when auth_retries < 2 inc auth_retries
forbid auth_retries > 2
