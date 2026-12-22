# Serial payment Plan only. Each wire event denotes a request and its reply.
mode induction
horizon 13
states fresh, connected, first_case, second_case, rejected, conforms, violated
initial fresh
roles runner
flags initialized, reset_again, required_failed, probe_rejected
counter applied 8

transition handshake: fresh -> connected by runner
transition first_reset: connected -> first_case by runner set initialized
transition apply_first: first_case -> first_case by runner when applied < 4 inc applied
transition reject_required: first_case -> rejected by runner when applied == 3 set required_failed
transition second_reset: first_case -> second_case by runner when applied == 4 set reset_again
transition apply_second: second_case -> second_case by runner when applied < 8 inc applied
transition reject_probe: second_case -> rejected by runner when applied == 8 set probe_rejected
transition report_success: rejected -> conforms by runner when not required_failed
transition report_failure: rejected -> violated by runner when required_failed

forbid applied > 0 and not initialized
forbid applied > 4 and not reset_again
forbid required_failed and reset_again
forbid_state conforms when required_failed or not probe_rejected or applied < 8
forbid_state violated when not required_failed or probe_rejected or not (applied == 3)
