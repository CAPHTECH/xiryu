# Synthetic control. A decision about accepting a third request is intentionally open.
mode induction
horizon 5
states open, closed
initial open
counter accepted 4
transition accept: open -> open when accepted < 3 inc accepted
transition finish: open -> closed
transition stay: closed -> closed
forbid accepted > 3
