mode induction
steps 2
flags a, b, c, last_a, last_b, last_c, inconsistent
init not a and not b and not c and not last_a and not last_b and not last_c and not inconsistent
action put_a: true => next.a and (next.b <-> (b and (not c or last_b))) and (next.c <-> (c and (not b or last_c))) and next.last_a and not next.last_b and not next.last_c
action put_b: true => next.b and (next.a <-> (a and (not c or last_a))) and (next.c <-> (c and (not a or last_c))) and next.last_b and not next.last_a and not next.last_c
action put_c: true => next.c and (next.a <-> (a and (not b or last_a))) and (next.b <-> (b and (not a or last_b))) and next.last_c and not next.last_a and not next.last_b
action get_a: a => next.last_a and not next.last_b and not next.last_c
action get_b: b => next.last_b and not next.last_a and not next.last_c
action get_c: c => next.last_c and not next.last_a and not next.last_b
action clear: true => not next.a and not next.b and not next.c and not next.last_a and not next.last_b and not next.last_c
invariant not (a and b and c) and not inconsistent
