# Before step insertion: tx.pc = at_prepare | at_commit | done (Issue #422).
mode induction
steps 2

var prepared
var committed

init not prepared and not committed

sequence tx {
  step prepare: set prepared
  step commit: when prepared set committed
}

assume committed -> prepared
forbid committed and tx.pc == at_prepare
