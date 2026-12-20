mode induction
steps 2
flags a, b, marked_a, marked_b, inconsistent, returned_a, returned_b, invalid_ids
init not a and not b and not marked_a and not marked_b and not inconsistent and not returned_a and not returned_b and not invalid_ids
action put_a: true => next.a and not next.marked_a and not next.returned_a and not next.returned_b and not next.invalid_ids
action put_b: true => next.b and not next.marked_b and not next.returned_a and not next.returned_b and not next.invalid_ids
action mark_a: true => (next.marked_a <-> a) and not next.returned_a and not next.returned_b and not next.invalid_ids
action mark_all: true => (next.marked_a <-> a) and (next.marked_b <-> b) and (next.returned_a <-> a) and (next.returned_b <-> b) and not next.invalid_ids
action drop_a: true => not next.a and not next.marked_a and not next.returned_a and not next.returned_b and not next.invalid_ids
action drop_by_id: a => not next.a and not next.marked_a and next.returned_a and not next.returned_b and not next.invalid_ids
action truncate: true => not next.a and not next.b and not next.marked_a and not next.marked_b and not next.returned_a and not next.returned_b and not next.invalid_ids
invariant (marked_a -> a) and (marked_b -> b) and not inconsistent
