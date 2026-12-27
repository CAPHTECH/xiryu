#!/usr/bin/env python3
"""Minimal zero-dependency Tier 1 xiryu-frontend/v1 plugin (Python 3 stdlib only).

Compiles a tiny line-oriented state-machine syntax (.kv):
  steps <N>
  states s0, s1, ...
  initial <state>
  flag <name>
  step <label>: <from> -> <to> [set <flag>]
  invariant <expr>

Emits schema_toml, dsl_text, and origin. Because Tier 1 has only a single
executable, lowering from .kv to .dsl is NOT independently translation-validated.
"""

import json
import sys

PROTOCOL = "xiryu-frontend/v1"
ORIGIN = "sample-kv-frontend/1.0"

SCHEMA_TOML = """\
[domain]
name = "sample_kv_sm"
description = "Sample key-value state machine schema for xiryu-frontend/v1"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 8
max_ints = 4
max_int_width = 16
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""


def lower_kv(source: str) -> str:
    steps = None
    states = None
    initial = None
    flags = []
    transitions = []
    invariants = []

    for lineno, raw in enumerate(source.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("steps "):
            if steps is not None:
                raise ValueError(f"line {lineno}: duplicate steps directive")
            steps = line[len("steps "):].strip()
        elif line.startswith("states "):
            if states is not None:
                raise ValueError(f"line {lineno}: duplicate states directive")
            states = [s.strip() for s in line[len("states "):].split(",") if s.strip()]
        elif line.startswith("initial "):
            if initial is not None:
                raise ValueError(f"line {lineno}: duplicate initial directive")
            initial = line[len("initial "):].strip()
        elif line.startswith("flag "):
            flags.append(line[len("flag "):].strip())
        elif line.startswith("step "):
            body = line[len("step "):].strip()
            if ":" not in body or "->" not in body:
                raise ValueError(f"line {lineno}: invalid step syntax: {line}")
            label, rest = body.split(":", 1)
            src, rhs = rest.split("->", 1)
            set_flag = None
            if " set " in rhs:
                dst, set_flag = rhs.split(" set ", 1)
                set_flag = set_flag.strip()
            else:
                dst = rhs
            tr = f"transition {label.strip()}: {src.strip()} -> {dst.strip()}"
            if set_flag:
                tr += f" set {set_flag}"
            transitions.append(tr)
        elif line.startswith("invariant "):
            invariants.append(line[len("invariant "):].strip())
        else:
            raise ValueError(f"line {lineno}: unknown directive: {line}")

    if not states or initial is None or not transitions or not invariants:
        raise ValueError("source must define states, initial, at least one step, and invariant")
    if steps is None:
        steps = "1"

    out = [
        "mode bmc",
        f"steps {steps}",
        f"states {', '.join(states)}",
        f"initial {initial}",
    ]
    if flags:
        out.append(f"flags {', '.join(flags)}")
    out.extend(transitions)
    for inv in invariants:
        out.append(f"invariant {inv}")
    return "\n".join(out) + "\n"


def reply(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        req = json.loads(sys.stdin.read())
    except Exception as exc:
        reply({"protocol": PROTOCOL, "ok": False, "error_kind": "invalid_json", "message": str(exc)})
        return 0

    if req.get("protocol") != PROTOCOL or req.get("mode") != "tier1" or req.get("op") != "compile":
        reply({
            "protocol": PROTOCOL,
            "ok": False,
            "error_kind": "unsupported_request",
            "message": f"expected tier1 compile under {PROTOCOL}",
        })
        return 0

    try:
        dsl_text = lower_kv(req.get("source", ""))
    except ValueError as exc:
        reply({"protocol": PROTOCOL, "ok": False, "error_kind": "parse_error", "message": str(exc)})
        return 0

    reply({
        "protocol": PROTOCOL,
        "ok": True,
        "schema_toml": SCHEMA_TOML,
        "dsl_text": dsl_text,
        "origin": ORIGIN,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
