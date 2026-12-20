mode induction
horizon 4
states ready, done
initial ready
flags beta, rejected
action forward: state == ready => next.beta and (next.rejected <-> beta)
action back: state == ready => not next.beta and (next.rejected <-> not beta)
action internal: state == ready => not next.rejected
action reflexive: state == ready => not next.rejected
action blocked: state == ready => next.rejected
action early: state == ready => next.rejected
action late: state == ready => not next.beta and next.rejected
transition finish: ready -> done when not rejected
transition stay: done -> done
forbid state == done and rejected
