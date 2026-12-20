mode induction
steps 2
flags one, two, three
init not one and not two and not three
action push_a: not three => (next.one <-> (not one and not two)) and (next.two <-> one) and (next.three <-> two)
invariant not (one and two) and not (two and three) and not (one and three)
