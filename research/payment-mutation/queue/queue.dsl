mode induction
steps 2
flags occupied, pair, front_b, back_b, returned, value_b, bad
init not occupied and not pair and not front_b and not back_b and not returned and not value_b and not bad
action push_a: not pair => next.occupied and (next.pair <-> occupied) and not next.back_b and not next.returned and not next.value_b
action push_b: not pair => next.occupied and (next.pair <-> occupied) and (next.front_b <-> (not occupied or front_b)) and next.back_b and not next.returned and not next.value_b
action pop: true => (next.occupied <-> pair) and not next.pair and (next.front_b <-> (pair and back_b)) and (next.back_b <-> (pair and back_b)) and (next.returned <-> occupied) and (next.value_b <-> front_b)
action clear: true => not next.occupied and not next.pair and not next.front_b and not next.back_b and not next.returned and not next.value_b
invariant (pair -> occupied) and (front_b -> occupied) and (back_b -> occupied) and (value_b -> returned) and not bad
