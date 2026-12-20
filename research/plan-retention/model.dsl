mode induction
steps 2
flags a, b
init not a and not b
action add_0: true => next.a and (b <-> next.b)
action add_1: true => next.b and (a <-> next.a)
action discard_0: true => not next.a and (b <-> next.b)
action discard_1: true => not next.b and (a <-> next.a)
action union_0: true => next.a and (b <-> next.b)
action union_1: true => next.b and (a <-> next.a)
action reverse: true => (a <-> next.a) and (b <-> next.b)
action clear: true => not next.a and not next.b
invariant a or not a
