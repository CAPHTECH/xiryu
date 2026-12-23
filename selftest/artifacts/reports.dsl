# Which saved conformance reports a later command may use as evidence.
# A report of another release counts. `extract` and `minimize` get no plan to compare with, so they take a report of any
# plan, also with incomplete rows; `minimize` reproduces the failure itself.
mode bmc
steps 2
enum report = genuine | wrong_status | wrong_exit | other_schema | other_plan | repeated_key | missing_state | missing_candidates | truncated | extra_field | other_version
enum answer = none | accepted | refused
init report == genuine and answer == none
action edit_status: report == genuine and answer == none => next.report == wrong_status
action edit_exit: report == genuine and answer == none => next.report == wrong_exit
action edit_schema: report == genuine and answer == none => next.report == other_schema
action edit_plan: report == genuine and answer == none => next.report == other_plan
action edit_repeat: report == genuine and answer == none => next.report == repeated_key
action edit_state: report == genuine and answer == none => next.report == missing_state
action edit_candidates: report == genuine and answer == none => next.report == missing_candidates
action edit_cut: report == genuine and answer == none => next.report == truncated
action edit_extra: report == genuine and answer == none => next.report == extra_field
action edit_version: report == genuine and answer == none => next.report == other_version
# The coverage of a passing run.
action guide: answer == none => ((report == genuine or report == extra_field or report == other_version) and next.answer == accepted) or (not (report == genuine or report == extra_field or report == other_version) and next.answer == refused)
action analyze: answer == none => ((report == genuine or report == extra_field or report == other_version) and next.answer == accepted) or (not (report == genuine or report == extra_field or report == other_version) and next.answer == refused)
# The failing case of a violation.
action extract: answer == none => ((report == wrong_status or report == wrong_exit or report == other_schema or report == repeated_key or report == truncated) and next.answer == refused) or (not (report == wrong_status or report == wrong_exit or report == other_schema or report == repeated_key or report == truncated) and next.answer == accepted)
action minimize: answer == none => ((report == wrong_status or report == wrong_exit or report == other_schema or report == repeated_key or report == truncated) and next.answer == refused) or (not (report == wrong_status or report == wrong_exit or report == other_schema or report == repeated_key or report == truncated) and next.answer == accepted)
forbid answer == accepted and (report == wrong_status or report == wrong_exit or report == other_schema or report == repeated_key or report == truncated)
