mode induction
steps 2
flags occupied, pair, triple, front_b, middle_b, back_b, returned, value_b, bad
init not occupied and not pair and not triple and not front_b and not middle_b and not back_b and not returned and not value_b and not bad
action push_a: not triple => next.occupied and (next.pair <-> (occupied and not pair)) and (next.triple <-> pair) and (next.middle_b <-> (pair and back_b)) and not next.back_b and not next.returned and not next.value_b
action push_b: not triple => next.occupied and (next.pair <-> (occupied and not pair)) and (next.triple <-> pair) and (next.middle_b <-> (pair and back_b)) and (next.front_b <-> (not occupied or front_b)) and next.back_b and not next.returned and not next.value_b
action pop: true => (next.occupied <-> (pair or triple)) and (next.pair <-> triple) and not next.triple and (next.front_b <-> ((pair and back_b) or (triple and middle_b))) and not next.middle_b and (next.back_b <-> ((pair or triple) and back_b)) and (next.returned <-> occupied) and (next.value_b <-> front_b)
action clear: true => not next.occupied and not next.pair and not next.triple and not next.front_b and not next.middle_b and not next.back_b and not next.returned and not next.value_b
invariant pair -> (occupied and not triple)
invariant triple -> occupied
invariant middle_b -> triple
invariant front_b -> occupied
invariant back_b -> occupied
invariant value_b -> returned
invariant not bad
