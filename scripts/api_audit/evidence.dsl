# One API/mode, one serial Plan run. Inputs are classifications, not raw JSON.
mode induction
horizon 10
states review, candidate, excluded, mapping, unmapped, unresolved, planning, no_plan, absent, execution, skipped, collecting, deciding, held, unknown, different, reached
initial review
flags included, bound, planned, attempted, conflict, complete_match, left_only, right_only, missing, differs

transition defer_review: review -> candidate
transition exclude_with_reason: review -> excluded
transition include_mode: review -> mapping set included
transition no_action: mapping -> unmapped
transition unknown_action: mapping -> unresolved
transition bind_action: mapping -> planning set bound
transition no_document: planning -> no_plan
transition no_occurrence: planning -> absent
transition plan_action: planning -> execution set planned
transition all_unrun: execution -> skipped
transition cannot_join: execution -> held set conflict
transition no_execution_evidence: execution -> unknown set missing
transition observe_step: execution -> collecting set attempted

# Each event describes ONE call at a corresponding step. Partial keys never accumulate into a match.
transition full_call: collecting -> collecting set complete_match
transition first_key_only: collecting -> collecting set left_only, missing
transition second_key_only: collecting -> collecting set right_only, missing
transition incomplete_record: collecting -> collecting set missing
transition different_call: collecting -> collecting set differs
transition foreign_run: collecting -> collecting set conflict
transition wrong_step: collecting -> collecting set conflict

# One decision after all records have been checked.
transition close_records: collecting -> deciding
transition hold: deciding -> held when conflict
transition credit: deciding -> reached when not conflict and complete_match
transition insufficient: deciding -> unknown when not conflict and not complete_match and (missing or not differs)
transition mismatch: deciding -> different when not conflict and not complete_match and not missing and differs

forbid bound and not included
forbid planned and not bound
forbid attempted and not planned
forbid (left_only or right_only) and not missing
forbid_state reached when not attempted or conflict or not complete_match
forbid_state different when not attempted or conflict or complete_match or missing or not differs
forbid_state unknown when conflict or complete_match or (differs and not missing)
forbid_state held when not conflict
forbid_state skipped when attempted or not planned
forbid_state collecting when not attempted
forbid_state deciding when not attempted
