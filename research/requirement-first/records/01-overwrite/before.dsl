# What a command may do to the file at its output path. Only documented promises are fixed.
mode induction
steps 1
enum role = unused | given | included | selected | unselected
enum spec = valid | broken
enum file = free | kept | lost
enum exit = none | refused | done
init role == unused and spec == valid and file == free and exit == none
action to_given: role == unused and exit == none => next.role == given and next.file == kept
action to_included: role == unused and exit == none => next.role == included and next.file == kept
action to_selected: role == unused and exit == none => next.role == selected and next.file == kept
action to_unselected: role == unused and exit == none => next.role == unselected and next.file == kept
action break_spec: spec == valid and exit == none => next.spec == broken
action run: exit == none => next.exit == none
# Documented: an input given on the command line is refused before anything is written.
action refuse: exit == none and role != unused => next.exit == refused
action write: exit == none and role == unused => next.exit == done
action overwrite: exit == none and (role == included or role == selected or role == unselected) => next.exit == done and next.file == lost
forbid role == given and file == lost
