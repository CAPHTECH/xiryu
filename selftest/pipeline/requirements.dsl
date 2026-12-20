mode induction
horizon 6
states input, parsed, solving, partial, certified, verified, violation, rejected, invalid, incompatible
initial input
roles tool
flags first, second
transition parse: input -> parsed by tool
transition bad_input: input -> invalid by tool
transition bad_protocol: parsed -> incompatible by tool
transition solve: parsed -> solving by tool
transition witness: solving -> violation by tool
transition accept_first: solving -> partial by tool set first
transition reject_first: solving -> rejected by tool
transition reject_second: partial -> rejected by tool
transition accept_second: partial -> certified by tool set second
transition finish: certified -> verified by tool
forbid_state verified when not (first and second)
