mode induction
horizon 2
states ready, conforms, violated
initial ready
roles tester
flags first_passed, second_ran, second_passed, second_reset, four_steps, nine_steps, eight_applied, three_applied, one_rejected, enabled_rejected, rejected_state_changed
transition run_normal: ready -> conforms by tester set first_passed, second_ran, second_passed, second_reset, nine_steps, eight_applied, one_rejected
transition run_one_retry: ready -> violated by tester set four_steps, three_applied, one_rejected, enabled_rejected
transition run_changed_rejection: ready -> violated by tester set four_steps, three_applied, one_rejected, rejected_state_changed
forbid_state conforms when not (first_passed and second_ran and second_passed and second_reset and nine_steps and eight_applied and one_rejected)
forbid_state violated when second_ran or second_reset or not (four_steps and three_applied and one_rejected)
forbid_state violated when (enabled_rejected and rejected_state_changed) or not (enabled_rejected or rejected_state_changed)
