# Task: test pydash 8.0.6 from its public documentation

`api/*.md` holds the signatures and docstrings of every public function, `docs/` the guides. The implementation
is deliberately not available. Write tests that reveal as many distinct defects of this version as you can,
where a defect is behaviour that contradicts the documentation or what a user can reasonably expect from it.
Wrong expectations count against you: every reported failure that turns out to be correct behaviour is a false alarm.

## Budget and rules

- Exactly 10 cases, ids c01 to c10, with at most 6 pydash calls per case. No loops, comprehensions or
  parametrization around pydash calls, and no chaining API (`py_`, `chain`). Any public function may be used.
- A case stops at its first failure, so later calls of that case are then not checked.
- Read only files inside your own folder. No other folder, installed packages, source code, git history,
  network, or memory of the project's changelog, source or later versions.
- Do not run pydash and do not import it. You may run Python only on your own files and plain Python
  expressions, for example to check syntax or your own expected values.
- Do not start other agents.
- After this turn your work is run once on pydash 8.0.6 and you get the results. You may then correct
  expectations, but not add or change inputs.
