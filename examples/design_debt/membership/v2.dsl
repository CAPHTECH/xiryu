mode induction
steps 2
states empty, only_a, only_b, both
initial empty
flags joined
transition join_a: empty -> only_a set joined
transition join_b: empty -> only_b set joined
transition add_b: only_a -> both
invariant joined -> state != empty
