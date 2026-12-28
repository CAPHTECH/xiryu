# Self-verification model of xiryu's two-certificate pipeline using named `sequence`
# and nested `[steps.*]` macros (Issues #422, #424, #421).
mode induction
steps 6

var parsed
var first
var second
var verified
var failed

init not parsed and not first and not second and not verified and not failed

sequence verify {
  apply pipe: two_cert_pipeline(parsed, first, second, verified)
}

action bad_input: not parsed and not failed and not verified => next.failed
action bad_protocol: parsed and not first and not failed and not verified => next.failed
action witness: parsed and not first and not failed and not verified => next.failed
action reject_first: parsed and not first and not failed and not verified => next.failed
action reject_second: first and not second and not failed and not verified => next.failed

forbid verified and not (first and second)
forbid verified and not parsed
forbid second and not first
forbid first and not parsed
