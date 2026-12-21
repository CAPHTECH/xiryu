mode induction
steps 1
int units 0..1
init units == 0
action reserve: units == 0 => next.units == 1
action release: units == 1 => next.units == 0
forbid units > 1
