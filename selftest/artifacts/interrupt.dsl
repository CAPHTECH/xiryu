# What `conformance --json-out` leaves behind when SIGTERM ends it at any moment.
mode induction
steps 1
enum phase = idle | start | handshake | reset | step | closing | writing | stopped
enum exit = none | by_signal | other
enum report = old | own | broken
var child
var folder
init phase == idle and exit == none and report == old and not child and not folder
action launch: phase == idle => next.phase == start and next.child and next.folder
action shake: phase == start => next.phase == handshake
action begin: phase == handshake => next.phase == reset
action act: phase == reset => next.phase == step
action close: phase == step => next.phase == closing
# The report is on disk, and nobody reads the output yet.
action write: phase == closing => next.phase == writing and next.report == own and not next.child and not next.folder
action stop: phase != idle and phase != stopped => next.phase == stopped and next.exit == by_signal and not next.child and not next.folder
forbid phase == stopped and (child or folder or exit != by_signal)
forbid report == broken
invariant not child or (phase != idle and phase != writing and phase != stopped)
invariant not folder or (phase != idle and phase != writing and phase != stopped)
invariant phase == stopped or exit == none
