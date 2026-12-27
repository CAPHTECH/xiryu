# After inserting `step audit`: tx.prepare, tx.commit, at_prepare, at_commit, and done keep their names.
mode induction
steps 2

var prepared
var audited
var committed

init not prepared and not audited and not committed

sequence tx {
  step prepare: set prepared
  step audit: when prepared set audited
  step commit: when prepared and audited set committed
}

assume committed -> (prepared and audited)
forbid committed and tx.pc == at_prepare
