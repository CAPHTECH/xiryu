mode induction
steps 2
flags a, b, ma, mb, bad_ids, inconsistent
init not a and not b and not ma and not mb and not bad_ids and not inconsistent
action auto_pair: not a and not b => next.a and next.b and not next.bad_ids
action explicit_pair: not a and not b => next.a and next.b and not next.bad_ids
action mark_one: a and b => next.ma and not next.bad_ids
action mark_both: a and b => next.ma and next.mb and not next.bad_ids
action mark_none: a and b => not next.bad_ids
invariant not bad_ids and not inconsistent and (ma -> a) and (mb -> b)
