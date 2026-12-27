# Named sequence block with interleaving normal action (Issue #422).
mode bmc
steps 4

var prepared
var committed
var heartbeat

init not prepared and not committed and not heartbeat

sequence tx {
  step prepare: set prepared
  step commit: when prepared set committed
}

action tick: true => next.heartbeat

forbid committed and not prepared
