mode induction
horizon 6
states ready, done
initial ready
flags first, second
counter count 2
transition attach: ready -> ready set first
transition another: ready -> ready when first set second
transition detach: ready -> ready when first clear first
action emit: state == ready => ((first and second and next.count == 2) or ((first or second) and not (first and second) and next.count == 1) or (not first and not second and next.count == 0))
transition finish: ready -> done when not first and not second
transition stay: done -> done
forbid state == done and (first or second)
