mode induction
steps 1
states editing, pending, approved
initial editing
flags styled
transition style: editing -> editing set styled
transition submit: editing -> pending
transition approve: pending -> approved
transition reject: pending -> editing
transition reopen: approved -> editing
forbid false
