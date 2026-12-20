mode induction
steps 2
flags failed, rejected, consumed, empty
init not failed and not rejected and not consumed and not empty
action one: true => not next.failed and not next.rejected and not next.consumed and not next.empty
action negative: true => next.rejected and not next.consumed and not next.empty
action zero: true => not next.rejected and not next.consumed and next.empty
invariant not failed
invariant not consumed
invariant not (rejected and empty)
