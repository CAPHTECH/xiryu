mode induction
steps 2
flags populated, inconsistent
init not populated and not inconsistent
action fill: true => next.populated
action drop_first: populated => next.populated
action drop_middle: populated => next.populated
action extend: populated => next.populated
action trim: populated => next.populated
action clear: true => not next.populated
invariant not inconsistent
