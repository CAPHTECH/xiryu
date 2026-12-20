mode induction
steps 2
flags stored, changed, fetched, read_new
init not stored and not changed and not fetched and not read_new
action write_one: true => next.stored and not next.changed and not next.fetched and not next.read_new
action write_two: true => next.stored and next.changed and not next.fetched and not next.read_new
action fetch_value: stored => next.fetched and (next.read_new <-> changed)
invariant (read_new -> fetched) and (changed -> stored)
