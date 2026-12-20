mode induction
steps 2
flags a, b
init not a and not b
action put_a: true => next.a and (b <-> next.b)
action put_b: true => next.b and (a <-> next.a)
action zero_a: true => not next.a and (b <-> next.b)
action zero_b: true => not next.b and (a <-> next.a)
action advance: true => not next.a and not next.b
action clear: true => not next.a and not next.b
action expire: true => (a <-> next.a) and (b <-> next.b)
invariant a or not a
