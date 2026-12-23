# What still runs, and which temporary folders stay, after xiryu itself ended early.
mode induction
steps 1
enum system = posix | windows
enum command = none | implementation | python | solver | llm | search
enum end = none | by_request | forced
# The program that the command started. A search starts none.
var program
var folder
init command == none and end == none and not program and not folder
action run_implementation: command == none => next.command == implementation and next.program and next.folder
action run_python: command == none => next.command == python and next.program
action run_solver: command == none => next.command == solver and next.program and next.folder
action run_llm: command == none => next.command == llm and next.program
action run_search: command == none => next.command == search
# Windows has one request, Ctrl-C, for the three.
action interrupt: command != none and end == none => next.end == by_request and not next.program and not next.folder
action stop: command != none and end == none => next.end == by_request and not next.program and not next.folder
action hang_up: command != none and end == none => next.end == by_request and not next.program and not next.folder
# Nothing can clean up. Windows still ends the program.
action force: command != none and end == none => next.end == forced and (not next.program or (program and system == posix))
forbid end == by_request and (program or folder)
forbid end == forced and program and system == windows
