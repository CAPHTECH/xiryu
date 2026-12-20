mode induction
horizon 4
states ready, done
initial ready
counter calls 3
action single: state == ready => ((calls < 2 and next.calls == calls + 1) or (calls == 2 and next.calls == 2))
action nested: state == ready and calls == 0 => next.calls == 2
action deeper: state == ready and calls == 0 => next.calls == 2
transition finish: ready -> done when calls == 2
transition stay: done -> done
forbid calls > 2
