mode induction
steps 2
flags rejected, retained, bounded
init not rejected and not retained and not bounded
action negative_size: not rejected and not retained and not bounded => next.rejected
action repeat_peek_without_cache: not rejected and not retained and not bounded => next.retained
action reverse_prefix: not rejected and not retained and not bounded => next.bounded
invariant not ((rejected and retained) or (retained and bounded) or (rejected and bounded))
