mode induction
horizon 4
states pending, unknown, rejected, done
initial pending
roles provider, client
counter charges 2

transition lose_reply: pending -> unknown by provider inc charges
transition lose_request: pending -> unknown by provider
transition lookup_paid: unknown -> done by client when charges == 1
transition lookup_rejected: unknown -> rejected by client when charges == 0
transition reject: pending -> rejected by provider
transition accept: pending -> done by provider inc charges
transition retry: rejected -> done by client inc charges
forbid charges > 1
