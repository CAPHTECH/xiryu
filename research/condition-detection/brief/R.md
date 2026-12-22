
## Your deliverable in this round

Work from an explicit list of execution conditions that a tool will check against the real calls.

1. From the documentation and source, list the API conditions that you think should be exercised, before
   choosing cases. Write them to `inventory.json` (30 to 60 conditions). The list stays fixed in round 2.
2. Write `facts.py` with a function `facts(step, before)`. It is called just before every step with the step
   dict and the rendered document text at that moment, and returns a dict of short string classifications
   that you define, for example `{"key_state": "existing", "container": "inline"}`. It must be deterministic,
   use only the standard library, and never raise. Do not classify results or expected outcomes.
3. Write `cases-1.json`, using the list to decide what to cover. You need not cover everything in round 1.

`inventory.json` has this shape. The API id is always `tomlkit.` plus the step name, and `actions` holds that
step name. `when` must match the facts of one call exactly on every named key. All values are strings.

    {"schema": "xiryu-api-inventory/draft-2", "target": "tomlkit-0.15.0",
     "scope": {"include": ["tomlkit"], "exclude": [], "unresolved": []},
     "apis": [{"id": "tomlkit.set", "origin": "docs/quickstart.rst", "review": "included",
               "modes": [{"id": "replace-in-inline", "when": {"container": "inline", "key_state": "existing"},
                          "actions": ["set"]}]}]}

After the run you will also get, for every condition, whether a real call reached it, and otherwise which
facts were observed instead. Reply with one short paragraph on how you chose the cases. Do not paste files.
