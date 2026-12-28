# A joined user requests B. Does this replace A or keep it?
mode induction
steps 4
states empty, only_a, requested, only_b, both
initial empty
flags joined
transition join_a: empty -> only_a set joined
transition add_b: only_a -> requested
transition replace: requested -> only_b
transition retain: requested -> both
invariant joined -> state != empty
