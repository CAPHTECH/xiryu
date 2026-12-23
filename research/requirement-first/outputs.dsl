mode induction
steps 1
enum phase = choosing | ran | failed | done
enum target = fresh | old_report | an_input | other_output | in_pbt
enum file = absent | old | own | input | lost
init phase == choosing and target == fresh and file == absent
action to_old: phase == choosing and target == fresh => next.target == old_report and next.file == old
action to_input: phase == choosing and target == fresh => next.target == an_input and next.file == input
action to_other: phase == choosing and target == fresh => next.target == other_output
action to_pbt: phase == choosing and target == fresh => next.target == in_pbt
action run_verdict: phase == choosing => next.phase == ran
action run_error: phase == choosing => next.phase == failed
action write: phase == ran and target != in_pbt => next.phase == done and next.file == own
action refuse: (phase == ran or phase == failed) and target != fresh => next.phase == done
action drop_old: phase == failed and target == old_report => next.phase == done and next.file == absent
action leave: phase == failed => next.phase == done
forbid target == in_pbt and file == own
