# One parameter in an API where omission defaults to None.
# Observe the call form separately from the effective value.
mode induction
horizon 3
states fresh, classified, omission, present, value, null_value, unknown
initial fresh
flags omitted, supplied, effective_null, effective_value, literal_null, post_default

transition absent_arg: fresh -> classified set omitted, effective_null
transition explicit_null: fresh -> classified set supplied, literal_null, effective_null
transition explicit_value: fresh -> classified set supplied, effective_value
transition only_resolved_null: fresh -> classified set post_default, effective_null
transition no_observation: fresh -> classified

transition claim_omitted: classified -> omission when omitted
transition claim_supplied: classified -> present when supplied
transition claim_value: classified -> value when effective_value
transition claim_null: classified -> null_value when effective_null
transition form_unknown: classified -> unknown when not omitted and not supplied
transition value_unknown: classified -> unknown when not effective_null and not effective_value

forbid omitted and supplied
forbid omitted and not effective_null
forbid literal_null and (not supplied or not effective_null)
forbid post_default and (omitted or supplied)
forbid effective_null and effective_value
forbid_state omission when not omitted or supplied
forbid_state present when not supplied or omitted
forbid_state value when not effective_value
forbid_state null_value when not effective_null
