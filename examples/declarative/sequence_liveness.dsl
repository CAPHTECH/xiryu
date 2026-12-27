# Named sequence block liveness check with weak fairness on step labels (Issue #422).
# An explicit terminal `idle` action prevents deadlock once `tx.pc == done`.
mode ltl_complete
steps 4

var prepared
var committed

init not prepared and not committed

sequence tx {
  step prepare: set prepared
  step commit: when prepared set committed
}

action idle: tx.pc == done => unchanged(prepared, committed)

weak_fair tx.prepare
weak_fair tx.commit

eventually tx.pc == done
