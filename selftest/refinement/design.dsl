mode induction
horizon 3
states created, waiting, approved, paid, blocked
initial created
roles client
transition submit: created -> waiting by client
transition approve: waiting -> approved by client
transition collect: approved -> paid by client
forbid_state blocked
