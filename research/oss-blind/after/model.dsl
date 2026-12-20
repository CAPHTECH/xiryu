mode induction
steps 2
flags ready, inserted, wrong
init not ready and not inserted and not wrong
action seed: not ready => next.ready
action insert_range: ready and not inserted => next.inserted
action extend_empty: ready => next.ready
invariant not wrong
