You are an expert formal-methods engineer designing a **Declarative DSFL schema** (`.toml`) for `xiryu`.

Instead of writing Python translator/reference modules, output a SINGLE valid TOML file declaring the domain vocabulary, bounds, features, property macros, and self-test `[[examples]]`. xiryu automatically compiles every spec via two independent lowering paths (`.xry` + `BSemantics`), validates each translation step-by-step with DRAT (`domain_tv`), and cross-checks with explicit-state exploration across `bmc`, `induction`, `ltl`, and `ltl_complete`.

## Schema Structure

```toml
[domain]
name = "<target_domain_name>"
extends = "workflow" # optional: "workflow" | "state_machine" | "protocol"
description = "..."
default_mode = "bmc" # "bmc" | "induction" | "ltl" | "ltl_complete"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]
default_steps = 5

[limits]
max_steps = 64
max_states = 32
max_enums = 16
max_enum_values = 64
max_flags = 32
max_ints = 16
max_int_width = 64
max_roles = 16
max_users = 8
max_records = 4
max_transitions = 128

[features]
state_machine = true
initial_required = true
roles = true
users = true
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = true
fairness = true
includes = true
stutter = false
default_fairness = "none" # "none" | "weak" | "strong"

[keywords]
# Optional renames for allowlisted surface directives (steps, states, initial, transition, assume, forbid),
# e.g. steps = "horizon", transition = "step", assume = "fact"

[properties.<macro_name>]
kind = "forbid" # or "eventually" | "always_eventually"
optional_when = false
params = [{ name = "s", type = "state" }]
# Valid param types: state | flag | int | enum | record | role | user | expr | state_or_flag
# Distinct check if needed: distinct_params = [["p1", "p2"]]
expr = "(state == {s})" # use trigger = "..." and goal = "..." for always_eventually

[defaults]
# Optional: assumes = [...], forbids = [...], fair = [...]

[[examples]]
name = "safe_case"
expect = "VERIFIED"
spec = """
...
"""

[[examples]]
name = "unsafe_case"
expect = "VIOLATION"
spec = """
...
"""
```

## Notes
- Domain name (`[domain].name` / CLI `name`) must match `^[a-z][a-z0-9_]{0,63}$`.
- Always include at least one `VERIFIED` and one `VIOLATION` case in `[[examples]]` exercising EVERY custom `[properties.*]` macro declared directly in the schema (each custom macro must be non-vacuous and flip a `VIOLATION` example when disabled).
- Note that deadlocking runs are never LTL counterexamples; if you include LTL examples with `state_machine = true`, enable `stutter = true` or add self-loops when halted states should violate liveness.
- In `[properties.*]` expression templates, use `state == {param}` to refer to the state machine variable (if `state_machine = true`), boolean operators `not`/`and`/`or`/`->`/`<->`, and `{when}` if `optional_when = true`.
- Output ONLY the TOML file contents wrapped in:
=== FILE: domain.toml ===
...
=== END ===
