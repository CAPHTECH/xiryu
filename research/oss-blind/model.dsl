mode induction
steps 2
flags a, b, inconsistent
init not a and not b and not inconsistent
action put_a: true => next.a
action put_b: true => next.b
action get_a: a => next.a
action get_b: b => next.b
action remove_a: a => not next.a
action remove_b: b => not next.b
action advance: true => not next.a and not next.b
action clear: true => not next.a and not next.b
action expire: true => (a <-> next.a)
invariant not inconsistent
