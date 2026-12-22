mode induction
horizon 1
states ready, verified, violation, spec_error, vacuous, inconclusive, rejected, error, conforms, conformance_violated, incomplete, coverage_insufficient, invalid_trace
initial ready
roles user
flags exit_one, exit_two, exit_three, exit_four, exit_five
transition safe: ready -> verified by user
transition unsafe: ready -> violation by user set exit_one
transition bad_input: ready -> spec_error by user set exit_two
transition empty: ready -> vacuous by user set exit_three
transition cti: ready -> inconclusive by user set exit_three
transition bad_proof: ready -> rejected by user set exit_four
transition true_theorem: ready -> verified by user
transition false_theorem: ready -> rejected by user set exit_one
transition missing: ready -> error by user set exit_two
transition normal: ready -> conforms by user
transition one_retry: ready -> conformance_violated by user set exit_one
transition unavailable: ready -> error by user set exit_two
transition env: ready -> incomplete by user set exit_three
transition coverage: ready -> coverage_insufficient by user set exit_three
transition projection: ready -> invalid_trace by user set exit_five
forbid_state rejected when not (exit_one or exit_four)
forbid_state verified when exit_one or exit_two or exit_three or exit_four or exit_five
forbid_state vacuous when not exit_three or exit_one or exit_two or exit_four or exit_five
forbid_state inconclusive when not exit_three or exit_one or exit_two or exit_four or exit_five
