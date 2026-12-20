mode induction
steps 2
flags present, cleared
init not present and not cleared
action extend: true => not next.cleared and next.present
action clear: true => next.cleared and not next.present
action empty: true => (next.present <-> present)
action oversized: true => (next.present <-> present)
invariant not (present and cleared)
