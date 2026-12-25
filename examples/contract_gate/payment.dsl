# Minimal payment authorization & settlement boundary contract for `xiryu contract check`.
mode induction
horizon 6

states received, authorizing, settled, failed
initial received
roles gateway, worker
flags approved, charged
counter retries 3

#: src: src/payments.rs#start_auth
transition start_auth: received -> authorizing by worker

#: src: src/payments.rs#approve
transition approve: authorizing -> authorizing by gateway when not approved set approved

#: src: src/payments.rs#retry
transition retry: authorizing -> authorizing by gateway when not approved and retries < 2 inc retries

#: src: src/payments.rs#charge
transition charge: authorizing -> settled by worker when approved and not charged set charged

#: src: src/payments.rs#fail
transition fail: authorizing -> failed by worker when not approved and retries == 2

#: id: no_charge_without_approval
#: label: never settle without approval
#: src: src/payments.rs#charge
forbid_state settled when not approved

#: id: retry_budget
#: label: retry count stays within policy
#: src: src/payments.rs#retry
forbid retries > 2
