# Task: build one small business service with known faults

Work only in the folder you are given. Do not read other folders, and do not use the network or other agents.
Python 3.13, standard library only.

Produce:

1. `SPEC.md`: numbered requirements (R1, R2, …; 18 to 26 of them) in plain English, complete enough that two people
   would write services that behave the same wherever a requirement speaks. Say explicitly what is left unspecified
   (for example the wording of error messages). Give the public API: class and method signatures, error classes,
   constructor-injected ports (clock, gateway, notifier or similar) and the read methods callers may use.
2. `service.py`: the correct implementation, 150 to 260 lines, ordinary production style. All public names live here.
   Time comes only from the injected clock. No randomness, threads, files or sleeping.
3. `faults/f01.py` … `faults/f24.py`: complete copies of `service.py`, each with exactly one realistic developer
   mistake that breaks at least one numbered requirement. Vary the kind as such mistakes occur in practice:
   state and ordering, guards and permissions, calculation and rounding, side effects on ports, errors and validation,
   data kept or lost between calls. Avoid mistakes that make import or every call fail. Include subtle ones that need a
   particular sequence, boundary or combination, and also simple ones.
4. `faults.json`: `{"f01": {"requirement": "R7", "kind": "state|guard|calculation|side_effect|error|data",
   "summary": "..."}, …}`.
5. `variants/v1.py` … `variants/v3.py`: three other correct implementations with visibly different internal structure
   that differ from `service.py` only where SPEC.md leaves behaviour unspecified (use that freedom visibly).
6. `probe.py`: `trace(module, seed) -> list` builds the service from `module` with fake ports, performs 40 seeded random
   but plausible operations (mostly legal, with clock movement, boundary values and illegal attempts) and returns a
   JSON-serializable list of everything the requirements determine: return values, error class names, port calls in
   order, and the public read results after each operation. Never include unspecified details. One trace should take
   about a millisecond.

Check before finishing, with a script you delete afterwards: over 20,000 seeds every variant has the same traces as
`service.py`; every fault differs on at least one seed. Replace faults that never differ, or extend the probe if the
probe misses required behaviour. Report the number of seeds on which each fault differs, the line counts, and nothing
else of substance.
