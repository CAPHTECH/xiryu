mode induction
horizon 1
states ready, violated, incomplete
initial ready
roles tester
flags witness_unreached, witness_passed, probe_violation, probe_undriven, other_undriven, global_never, exit_one, exit_three
transition reject: ready -> violated by tester set witness_unreached, probe_violation, other_undriven, global_never, exit_one
transition accept: ready -> incomplete by tester set witness_passed, probe_undriven, other_undriven, exit_three
forbid_state violated when not (witness_unreached and probe_violation and global_never and exit_one and other_undriven)
forbid_state incomplete when not (witness_passed and probe_undriven and other_undriven and exit_three)
