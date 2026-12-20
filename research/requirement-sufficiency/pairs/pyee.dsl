mode induction
horizon 5
states start, named, registered, sending, done
initial start
flags inactive, raised
transition ordinary: start -> named
transition empty: start -> named
transition error_event: start -> named
transition persistent: named -> registered
transition once: named -> registered
transition keep: registered -> sending
transition remove_one: registered -> sending set inactive
transition remove_event: registered -> sending set inactive
transition remove_all: registered -> sending set inactive
transition normal: sending -> done
transition throwing: sending -> done when not inactive set raised
transition stay: done -> done
forbid raised and inactive
