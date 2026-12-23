# What `trace check --domain` answers for one log, as decided.
mode induction
steps 1
enum translation = passed | differs | incomplete | proof_refused
enum log = full_states | core_counterexample | domain_counterexample
# How the log names a variable, a value or an action. `short` leaves out who acted or which slot.
enum names = exact | missing | unknown | short
# `steps 0`: the spec is about single states, and the translation check does not cover a step.
var no_step_checked
# The log has more than one state.
var takes_steps
var starts_right
var keeps_assumptions
var follows_steps
# A property is broken somewhere in the log, and before the first step that the spec does not allow.
var keeps_properties
var broken_before
var skip_init
var expect_violation
enum phase = waiting | asked | answered
enum answer = none | conforms | violated | invalid | no_verdict
enum cause = nothing | mismatch | not_completed | uncovered_step | input
int code 0..5
var earlier_shown
init phase == waiting and answer == none and cause == nothing and code == 0 and not earlier_shown
# Without an earlier state there is nothing earlier to break.
init broken_before -> not keeps_properties and (starts_right or skip_init) and not (keeps_assumptions and follows_steps)
# One state names no action, takes no step and has no earlier state.
init not takes_steps -> names != short and follows_steps and not broken_before
action ask: phase == waiting => next.phase == asked
action stop_on_mismatch: phase == asked and translation == differs => next.phase == answered and next.answer == no_verdict and next.cause == mismatch and next.code == 2
action stop_on_no_proof: phase == asked and (translation == incomplete or translation == proof_refused) => next.phase == answered and next.answer == no_verdict and next.cause == not_completed and next.code == 2
action stop_on_uncovered_step: phase == asked and translation == passed and no_step_checked and takes_steps => next.phase == answered and next.answer == no_verdict and next.cause == uncovered_step and next.code == 2
# If a step is not covered either, both causes are right.
action stop_on_input: phase == asked and translation == passed and (names != exact or log == core_counterexample) => next.phase == answered and next.answer == no_verdict and next.cause == input and next.code == 2
action say_invalid: phase == asked and translation == passed and not (no_step_checked and takes_steps) and names == exact and log != core_counterexample and (not keeps_assumptions or not follows_steps or (not starts_right and not skip_init)) => next.phase == answered and next.answer == invalid and next.code == 5 and (next.earlier_shown <-> broken_before)
action say_violated: phase == asked and translation == passed and not (no_step_checked and takes_steps) and names == exact and log != core_counterexample and keeps_assumptions and follows_steps and (starts_right or skip_init) and not keeps_properties => next.phase == answered and next.answer == violated and ((expect_violation and next.code == 0) or (not expect_violation and next.code == 1))
action say_conforms: phase == asked and translation == passed and not (no_step_checked and takes_steps) and names == exact and log != core_counterexample and keeps_assumptions and follows_steps and (starts_right or skip_init) and keeps_properties => next.phase == answered and next.answer == conforms and ((expect_violation and next.code == 1) or (not expect_violation and next.code == 0))
forbid answer != none and answer != no_verdict and (translation != passed or (no_step_checked and takes_steps) or names != exact)
forbid (answer == conforms or answer == violated) and not (keeps_assumptions and follows_steps)
forbid answer == conforms and not keeps_properties
forbid answer == invalid and code != 5
forbid answer == no_verdict and code != 2
forbid code == 0 and phase == answered and not ((answer == conforms and not expect_violation) or (answer == violated and expect_violation))
# The cause names what happened.
forbid cause == mismatch and translation != differs
forbid cause == uncovered_step and not (no_step_checked and takes_steps)
forbid answer == no_verdict and cause == nothing
forbid answer == invalid and broken_before and not earlier_shown
