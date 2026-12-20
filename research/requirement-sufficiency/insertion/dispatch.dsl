mode induction
horizon 8
states init, ready, inside, returned, done
initial init
counter remaining 3
flags inserted, interrupted
action once: state == init => next.state == ready and next.remaining == 1
action twice: state == init => next.state == ready and next.remaining == 2
action persistent: state == init => next.state == ready and next.remaining == 3
action enter: state == ready => next.state == inside and ((remaining == 3 and next.remaining == 3) or (remaining == 0 and next.remaining == 0) or (remaining > 0 and remaining < 3 and next.remaining == remaining - 1))
transition leave: inside -> returned
action repeat: (state == ready or state == inside or state == returned) and not inserted => next.inserted and ((remaining == 3 and next.remaining == 3) or (remaining == 0 and next.remaining == 0) or (remaining > 0 and remaining < 3 and next.remaining == remaining - 1))
action cancel: (state == ready or state == inside or state == returned) and not inserted => next.inserted and next.remaining == 0
action replace: (state == ready or state == inside or state == returned) and not inserted => next.inserted and next.remaining == 3
action clear_all: (state == ready or state == inside or state == returned) and not inserted => next.inserted and next.remaining == 0
transition interrupt: inside -> inside when not inserted set interrupted, inserted
action probe: state == returned and inserted => (remaining == 3 and next.remaining == 3) or (remaining == 0 and next.remaining == 0) or (remaining > 0 and remaining < 3 and next.remaining == remaining - 1)
transition finish: returned -> done when inserted
transition stay: done -> done
forbid interrupted and not inserted
forbid state == inside and remaining == 2 and not inserted
