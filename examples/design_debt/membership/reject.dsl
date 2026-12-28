mode induction
steps 2
states none, row_a, row_b, two_rows
initial none
flags joined
transition join_a: none -> row_a set joined
transition join_b: none -> row_b set joined
transition add_b: row_a -> two_rows when not joined
invariant joined -> state != none
