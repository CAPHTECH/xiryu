# Whether a program that xiryu started still runs after xiryu itself ended. Only documented promises are fixed.
mode induction
steps 3
enum system = posix | windows
enum program = none | implementation | python | solver | llm
enum end = running | finished | signal | forced
enum left = unknown | gone | stays
init program == none and end == running and left == unknown
action start_implementation: program == none and end == running => next.program == implementation
action start_python: program == none and end == running => next.program == python
action start_solver: program == none and end == running => next.program == solver
action start_llm: program == none and end == running => next.program == llm
action finish: program != none and end == running => next.end == finished
action signal: program != none and end == running => next.end == signal
action force: program != none and end == running => next.end == forced
action goes: end != running and left == unknown => next.left == gone
# Documented: an implementation and a delegated Python end with a signal, and on Windows with any end of xiryu.
action remains: end != running and end != finished and left == unknown and (program == solver or program == llm or (system == posix and end == forced)) => next.left == stays
forbid left == stays and (program == implementation or program == python) and (system == windows or end == signal)
