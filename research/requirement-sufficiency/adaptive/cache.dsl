mode induction
horizon 8
states ready, done
initial ready
flags a, b, c, short_a, short_b
transition put_a: ready -> ready when not c set a clear short_a
transition put_b: ready -> ready when not c set b clear short_b
transition lease_a: ready -> ready when not c set a, short_a
transition lease_b: ready -> ready when not c set b, short_b
action tick: state == ready and not c => (next.a <-> (a and not short_a)) and (next.b <-> (b and not short_b)) and not next.short_a and not next.short_b
transition drop_a: ready -> ready when not c clear a, short_a
transition drop_b: ready -> ready when not c clear b, short_b
transition flush: ready -> ready when not c clear a, b, short_a, short_b
transition add_a: ready -> ready when not c and not a set a
transition add_b: ready -> ready when not c and not b set b
transition put_c: ready -> ready when not (a and b) and not c set c
transition finish: ready -> done
transition stay: done -> done
forbid a and b and c
forbid short_a and not a
forbid short_b and not b
