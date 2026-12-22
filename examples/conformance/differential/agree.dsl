# Two implementations must agree after every call.
# No transition reaches diverged or sets a flag, so an observed disagreement is an effect mismatch.
mode induction
horizon 2
states agrees, diverged
initial agrees
roles caller
flags error_diff, text_diff
transition put_name: agrees -> agrees by caller
transition put_quote: agrees -> agrees by caller
transition put_path: agrees -> agrees by caller
transition drop_name: agrees -> agrees by caller
forbid_state agrees when error_diff or text_diff
