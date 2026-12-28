mode induction
horizon 4
states pending, rejected, done
initial pending
roles provider, client
counter charges 2

transition lose_reply: pending -> rejected by provider inc charges
transition lose_request: pending -> rejected by provider
transition reject: pending -> rejected by provider
transition accept: pending -> done by provider inc charges
transition retry: rejected -> done by client inc charges
forbid charges > 1
