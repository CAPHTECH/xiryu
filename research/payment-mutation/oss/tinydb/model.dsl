mode induction
steps 2
flags a, b, marked_a, marked_b, inconsistent
init not a and not b and not marked_a and not marked_b and not inconsistent
action put_a: true => next.a and not next.marked_a
action put_b: true => next.b and not next.marked_b
action mark_a: true => (next.marked_a <-> a)
action mark_all: true => (next.marked_a <-> a) and (next.marked_b <-> b)
action drop_a: true => not next.a and not next.marked_a
action truncate: true => not next.a and not next.b and not next.marked_a and not next.marked_b
invariant (marked_a -> a) and (marked_b -> b) and not inconsistent
