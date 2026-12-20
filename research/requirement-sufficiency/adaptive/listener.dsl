mode induction
horizon 6
states ready, done
initial ready
flags original, replacement, delivered
transition bind: ready -> ready when not original and not replacement set original
transition sequential: ready -> ready when original clear original
transition nested: ready -> ready when original clear original
transition subscribe: ready -> ready when not original and not replacement set replacement
transition notify: ready -> ready when replacement set delivered
transition finish: ready -> done
transition stay: done -> done
forbid original and replacement
forbid delivered and not replacement
