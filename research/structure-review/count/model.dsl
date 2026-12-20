mode induction
steps 2
flags present, cleared
int size 0..4
init not present and not cleared and size == 0
action put: true => not next.cleared and next.present and ((size < 3 and next.size == size + 1) or (size >= 3 and next.size == size))
action clear: true => next.cleared and not next.present and next.size == 0
invariant size <= 3
invariant present <-> (size > 0)
invariant not (present and cleared)
