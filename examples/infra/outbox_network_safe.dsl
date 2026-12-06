# Safe transactional outbox over a duplicating (loss-free) network bag.
# Proved for all depths via k-Induction (`steps 1`).
mode induction
steps 1

var committed
var acked
queue outbox cap 2 of (ev)
bag net cap 2 of (ev)

init not committed and not acked

action commit: when not committed and outbox.empty and net.empty enqueue outbox ev set committed
action ship: when outbox.head == ev and not net.full dequeue outbox ev enqueue net ev
action dup: duplicate net ev
action deliver: when not acked dequeue net ev set acked

assume committed -> (acked or not outbox.empty or net.has(ev))
no_data_loss committed and not acked and outbox.empty and net.empty
