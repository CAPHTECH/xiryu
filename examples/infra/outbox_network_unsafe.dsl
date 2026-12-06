# Unsafe outbox over an unreliable network bag that can drop the only in-flight event
# without retransmission, violating `no_data_loss`.
mode bmc
steps 3

var committed
var acked
queue outbox cap 2 of (ev)
bag net cap 2 of (ev)

init not committed and not acked

action commit: when not committed and outbox.empty and net.empty enqueue outbox ev set committed
action ship: when outbox.head == ev and not net.full dequeue outbox ev enqueue net ev
action lose: drop net ev
action deliver: when not acked dequeue net ev set acked

no_data_loss committed and not acked and outbox.empty and net.empty
