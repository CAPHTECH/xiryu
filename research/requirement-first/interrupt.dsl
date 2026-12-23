mode induction
steps 1
enum phase = starting | running | closing | reporting | stopped
enum exit = none | by_signal | verdict
enum file = old | own | partial
var child
var folder
init phase == starting and exit == none and file == old and not child and not folder
action launch: phase == starting => next.phase == running and next.child and next.folder
action finish_steps: phase == running => next.phase == closing
action reap: phase == closing => next.phase == reporting and not next.child and not next.folder
action stop: phase != stopped and exit == none => next.phase == stopped and not next.child and not next.folder
# Nothing documented: how it ends, and what is at --json-out.
action die: phase == stopped and exit == none => next.exit == by_signal
action still_report: phase == stopped and exit == none => next.exit == verdict and next.file == own
action die_with_file: phase == stopped and exit == none => next.exit == by_signal and next.file == own
action die_half: phase == stopped and exit == none => next.exit == by_signal and next.file == partial
forbid phase == stopped and (child or folder)
