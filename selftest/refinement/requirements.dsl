mode induction
horizon 3
states pending, authorized, captured, blocked
initial pending
roles client
transition authorize: pending -> authorized by client
transition capture: authorized -> captured by client
forbid_state blocked
