mode induction
horizon 6
states ready, done
initial ready
flags bound, returned_original
counter count 2
transition filter_zero: ready -> ready set bound
action emit_zero: state == ready and bound => next.count == 1
action emit_one: state == ready and bound => next.count == 0
transition attach: ready -> ready set bound
transition await_wrapped: ready -> ready when bound set returned_original
transition finish: ready -> done when bound
transition stay: done -> done
forbid returned_original and not bound
