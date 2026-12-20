mode induction
horizon 4
states start, inside, outside, done
initial start
flags temporary_scope, delivered
transition temporary: start -> inside set temporary_scope
transition muted: start -> inside
transition normal: inside -> outside
transition exception: inside -> outside
transition abort: inside -> outside
action emit: state == outside => next.state == done and (next.delivered <-> not temporary_scope)
transition stay: done -> done
forbid state == done and (delivered <-> temporary_scope)
