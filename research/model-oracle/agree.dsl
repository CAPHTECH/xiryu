# The library must agree with the hand-written model after every call.
# No transition reaches diverged or sets a *_diff flag, so an observed disagreement is an effect mismatch.
mode induction
horizon 2
states agrees, diverged
initial agrees
roles caller
flags error_diff, result_diff, state_diff
transition call: agrees -> agrees by caller
forbid_state agrees when error_diff or result_diff or state_diff
