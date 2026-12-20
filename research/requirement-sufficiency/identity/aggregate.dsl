# Weak control: accept either another shipment or a no-op after the first.
mode induction
horizon 4
states ready, done
initial ready
counter total 3

action notify_a: state == ready => (total > 0 and next.total == total) or (total < 3 and next.total == total + 1)
action notify_b: state == ready => (total > 0 and next.total == total) or (total < 3 and next.total == total + 1)
transition close: ready -> done when total > 0
transition stay: done -> done
forbid state == done and total == 0
