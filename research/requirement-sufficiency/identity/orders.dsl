# One shipment per order. Repeat notifications must be accepted.
mode induction
horizon 4
states ready, done
initial ready
counter sent_a 2
counter sent_b 2
counter total 3

action notify_a: state == ready => next.sent_a == 1 and next.total == sent_b + 1
action notify_b: state == ready => next.sent_b == 1 and next.total == sent_a + 1
transition close: ready -> done when total > 0
transition stay: done -> done
forbid sent_a > 1 or sent_b > 1
forbid total != sent_a + sent_b
forbid state == done and total == 0
