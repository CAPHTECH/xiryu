# TOML Kit must agree with plain Python containers and tomllib after every call.
# No transition reaches diverged or sets a *_diff flag, so an observed disagreement is an effect mismatch.
mode induction
horizon 2
states agrees, diverged
initial agrees
roles caller
flags outcome_diff, error_type_diff, value_diff, view_diff, text_diff, reparse_diff, layout_diff, comment_diff, result_diff
transition parse: agrees -> agrees by caller
transition new: agrees -> agrees by caller
transition set: agrees -> agrees by caller
transition delete: agrees -> agrees by caller
transition pop: agrees -> agrees by caller
transition setdefault: agrees -> agrees by caller
transition update: agrees -> agrees by caller
transition add: agrees -> agrees by caller
transition append_key: agrees -> agrees by caller
transition clear: agrees -> agrees by caller
transition append: agrees -> agrees by caller
transition insert: agrees -> agrees by caller
transition extend: agrees -> agrees by caller
transition remove_value: agrees -> agrees by caller
transition reverse: agrees -> agrees by caller
transition comment: agrees -> agrees by caller
transition indent: agrees -> agrees by caller
transition multiline: agrees -> agrees by caller
transition add_line: agrees -> agrees by caller
transition copy: agrees -> agrees by caller
transition sorted_dump: agrees -> agrees by caller
transition arith: agrees -> agrees by caller
transition get: agrees -> agrees by caller
forbid_state agrees when outcome_diff or error_type_diff or value_diff or view_diff or text_diff or reparse_diff or layout_diff or comment_diff or result_diff
