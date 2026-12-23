# What a command writes to the path the user gives it.
mode bmc
steps 2
enum target = fresh | old_report | spec | linked_spec | hard_linked_spec
enum file = absent | old | own | input
enum exit = none | done | refused
init target == fresh and file == absent and exit == none
action to_old: target == fresh and exit == none => next.target == old_report and next.file == old
action to_spec: target == fresh and exit == none => next.target == spec and next.file == input
action to_link: target == fresh and exit == none => next.target == linked_spec and next.file == input
action to_hard_link: target == fresh and exit == none => next.target == hard_linked_spec and next.file == input
action conformance: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action contracts: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action distinguish: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action replay_log: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action check: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action meta: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action trace_check: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action guard: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
# Without a verdict there is no report of this run, and an old one stays.
action failing_run: exit == none => next.exit == refused
forbid target != fresh and target != old_report and file != input
forbid exit == refused and file == own
