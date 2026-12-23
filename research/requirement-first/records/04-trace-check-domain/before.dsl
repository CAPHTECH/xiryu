# What `trace check --domain` answers for one log. Only what Issue #311 and the documents promise is fixed.
mode induction
steps 1
enum translation = passed | differs | incomplete | proof_refused
enum log = full_states | core_counterexample | domain_counterexample
# How the log names a variable, a value or an action. `short` leaves out who acted or which slot.
enum names = exact | missing | unknown | short
# `steps 0`: the translation check does not cover a step.
var no_step_checked
var starts_right
var keeps_assumptions
var follows_steps
var keeps_properties
var skip_init
var expect_violation
enum phase = waiting | asked | answered
enum answer = none | conforms | violated | invalid | no_verdict
int code 0..5
init phase == waiting and answer == none and code == 0
action ask: phase == waiting => next.phase == asked
# No verdict without a passed translation check, and the causes are told apart.
action stop_on_translation: phase == asked and translation != passed => next.phase == answered and next.answer == no_verdict and next.code == 2
action stop_on_refused_proof: phase == asked and translation == proof_refused => next.phase == answered and next.answer == no_verdict and next.code == 4
action stop_on_uncovered_step: phase == asked and translation == passed and no_step_checked => next.phase == answered and next.answer == no_verdict and next.code == 2
# Never left out silently. What cannot be restored is refused.
action stop_on_input: phase == asked and translation == passed and (names != exact or log != full_states) => next.phase == answered and next.answer == no_verdict and next.code == 2
action say_invalid: phase == asked and translation == passed and (names == exact or names == short) and (not keeps_assumptions or not follows_steps or (not starts_right and not skip_init)) => next.phase == answered and next.answer == invalid and next.code == 5
action say_violated: phase == asked and translation == passed and (names == exact or names == short) and keeps_assumptions and follows_steps and (starts_right or skip_init) and not keeps_properties => next.phase == answered and next.answer == violated and ((expect_violation and next.code == 0) or (not expect_violation and next.code == 1))
action say_conforms: phase == asked and translation == passed and (names == exact or names == short) and keeps_assumptions and follows_steps and (starts_right or skip_init) and keeps_properties => next.phase == answered and next.answer == conforms and ((expect_violation and next.code == 1) or (not expect_violation and next.code == 0))
forbid answer != none and answer != no_verdict and translation != passed
forbid answer != none and answer != no_verdict and (names == missing or names == unknown)
forbid (answer == conforms or answer == violated) and not (keeps_assumptions and follows_steps)
forbid answer == invalid and code != 5
forbid answer == no_verdict and code != 2 and code != 4
