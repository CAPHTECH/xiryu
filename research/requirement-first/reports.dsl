mode induction
steps 1
enum phase = editing | asked | accepted | refused
enum report = genuine | failed_run | other_plan | repeated_key | missing_state | missing_candidates | extra_field | truncated | empty_cases | other_version
init phase == editing and report == genuine
action edit_failed: phase == editing and report == genuine => next.report == failed_run
action edit_plan: phase == editing and report == genuine => next.report == other_plan
action edit_repeated: phase == editing and report == genuine => next.report == repeated_key
action edit_state: phase == editing and report == genuine => next.report == missing_state
action edit_candidates: phase == editing and report == genuine => next.report == missing_candidates
action edit_extra: phase == editing and report == genuine => next.report == extra_field
action edit_truncated: phase == editing and report == genuine => next.report == truncated
action edit_version: phase == editing and report == genuine => next.report == other_version
action ask: phase == editing => next.phase == asked
# Documented: failed or stale reports are refused, a genuine one is accepted, unreadable JSON is an input error.
action accept: phase == asked and report != failed_run and report != other_plan and report != truncated => next.phase == accepted
action refuse: phase == asked and report != genuine => next.phase == refused
forbid phase == accepted and (report == failed_run or report == other_plan or report == truncated)
