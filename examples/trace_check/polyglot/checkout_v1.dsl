# Shared checkout contract (v1) spanning TypeScript BFF (`pino`) and Go API (`log/slog`).
mode induction
horizon 6

states idle, requested, authorized, captured
initial idle
roles bff, api
flags idempotency_checked, auth_ok
counter auth_retries 3

#: src: services/bff/src/checkout.ts:42#submitOrder
transition submit_order: idle -> requested by bff
#: src: services/api/payment/handler.go:64#checkIdempotency
transition verify_idempotency: requested -> requested by api set idempotency_checked
#: src: services/api/payment/handler.go:112#retryAuth
transition retry_auth: requested -> requested by api when auth_retries < 2 inc auth_retries
#: src: services/api/payment/handler.go:88#authorize
transition authorize: requested -> authorized by api when idempotency_checked set auth_ok
#: src: services/bff/src/checkout.ts:95#confirmCapture, services/api/payment/handler.go:138#capture
transition capture: authorized -> captured by api when auth_ok

#: id: retry_limit
#: src: services/api/payment/handler.go:112#retryAuth
forbid auth_retries > 2
#: id: capture_requires_auth
#: src: services/bff/src/checkout.ts:95#confirmCapture, services/api/payment/handler.go:138#capture
forbid_state captured when not auth_ok
