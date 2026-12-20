mode induction
horizon 5
states idle, waiting, settled
initial idle
counter ticks 3
counter charges 2

transition submit: idle -> waiting
#: x.conformance.role: env
transition tick: waiting -> waiting when ticks < 3 inc ticks
#: x.conformance.role: env
transition webhook: waiting -> settled inc charges
forbid charges > 1
forbid state == waiting and ticks >= 3
