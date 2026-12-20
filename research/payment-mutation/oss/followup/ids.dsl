mode induction
steps 2
flags present, returned_a, malformed, marked
init not present and not returned_a and not malformed and not marked
action insert_a: not present => next.present and not next.returned_a and not next.marked
action mark_all: present => next.marked and next.returned_a
action remove_by_id: present => not next.present and not next.marked and next.returned_a
invariant not malformed and (marked -> present)
