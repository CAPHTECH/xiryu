mode induction
horizon 5
states open, done
initial open
flags approved, sent, cancelled

transition approve: open -> open when not cancelled set approved
transition dispatch: open -> open when approved and not cancelled set sent
transition cancel: open -> open when not sent set cancelled
transition finish: open -> done when sent or cancelled
transition stay: done -> done
forbid state == done and not sent and not cancelled
