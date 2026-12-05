You are an expert formal-methods engineer writing the **independent reference semantics** (`reference.py`) for a domain-specific formal language (domain DSL) used with `xiryu`.

You are given ONLY the domain requirements and the language definition `spec.md`. Another engineer, in a separate session you cannot see, wrote a translator from this language to a SAT-based model checker. `xiryu check --domain` runs BOTH implementations on every user program and refuses to report a verdict when they disagree, so your implementation is one of two independent witnesses: implement `spec.md` literally and completely, from first principles. Where `spec.md` is ambiguous, follow its most literal reading and keep the behaviour deterministic.

## Required file: `reference.py` (explicit-state semantic oracle)
- Must define `evaluate(text: str, mutant: str | None = None) -> dict` returning `{"status": "VERIFIED" | "VIOLATION" | "VACUOUS" | "SPEC ERROR", ...}` (or raising `ValueError` for `"SPEC ERROR"`, i.e. any program `spec.md` declares invalid). Optionally include `"states_explored": int`. For `VIOLATION`, include `"violation_depth": int` = the **shallowest** step at which a violation is reachable (breadth-first search gives this), and `"witness": [ {"step": 0, "state": ..., ...}, {"step": 1, "transition": <name>, "role": <actor>, "state": ..., ...}, ... ]` = your own path to that violation in domain terms (`violation_depth + 1` entries; values must be plain strings / ints / bools, lists or dicts of them). `check --domain` refuses a `VIOLATION` whose shallowest step differs from the translator pipeline, and prints your witness as the counterexample.
- Use a hand-written parser (ideally a character-level tokenizer + recursive descent written directly from `spec.md`; avoid regular expressions) and an explicit-state evaluator (e.g. breadth-first search over concrete states, bounded exactly as `spec.md` says).
- `VERIFIED` means no forbidden/bad state is reachable within the bound `spec.md` defines; `VIOLATION` means one is; `VACUOUS` means no initial state satisfies the program's own constraints.
- Must define `SEMANTIC_MUTANTS: dict[str, str]` (>= 3, ideally covering every semantic element in `spec.md`: transition clauses, permissions/assumptions, properties & property guards, comparisons, bounds/horizon, initial values, frame preservation, list positions). When `evaluate(text, mutant=name)` is called, apply that semantic weakening/drop strictly inside `reference.py`. The acceptance gate requires >= 3 verdict-changing corpus programs per mutant.
- Deterministic, no global mutable state carried between calls, no I/O, no network, no subprocesses.
- Must NOT import `translator`, `faults`, `generator`, `bmc_compiler`, `runner`, `mutator`, `forge`, `domain_engine`, `domain_forge`, `importlib`, any `domains.*` module, use `exec`/`eval`/`__import__`, or contain the string `translator.py`.
- Keep it efficient: `check --domain` runs it under a wall-clock and memory budget per program; exceeding the budget yields `INCONCLUSIVE`, never a verdict.

## Output Format (STRICT)
Emit ONLY this one section and nothing else:

=== FILE: reference.py ===
...
=== END ===
