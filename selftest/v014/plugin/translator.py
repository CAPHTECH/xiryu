#!/usr/bin/env python3
"""Zero-dependency Path A translator for `selftest/v014/plugin/*.vspec` (Python 3 stdlib only).

Handles both `mode = "tier1"` (disclosing `origin`) and `mode = "tier2"` `op = "lower"`.
"""

import json
import sys

PROTOCOL = "xiryu-frontend/v1"
ORIGIN = "selftest-vspec/0.14"

SCHEMA_TOML = """\
[domain]
name = "vspec_verdict_matrix"
description = "Self-audit verdict matrix schema for xiryu-frontend/v1"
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


def lower_vspec(source: str) -> str:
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
        elif line.startswith("case "):
            body = line[len("case "):].strip()
            if ":" not in body or "->" not in body:
                raise ValueError(f"line {lineno}: invalid case syntax: {line}")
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
        raise ValueError("source must define states, initial, at least one case, and invariant")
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

    mode = req.get("mode")
    op = req.get("op")
    valid = (mode == "tier1" and op == "compile") or (mode == "tier2" and op == "lower")
    if req.get("protocol") != PROTOCOL or not valid:
        reply({
            "protocol": PROTOCOL,
            "ok": False,
            "error_kind": "unsupported_request",
            "message": f"expected tier1 compile or tier2 lower under {PROTOCOL}",
        })
        return 0

    try:
        dsl_text = lower_vspec(req.get("source", ""))
    except ValueError as exc:
        reply({"protocol": PROTOCOL, "ok": False, "error_kind": "parse_error", "message": str(exc)})
        return 0

    resp = {
        "protocol": PROTOCOL,
        "ok": True,
        "schema_toml": SCHEMA_TOML,
        "dsl_text": dsl_text,
    }
    if mode == "tier1":
        resp["origin"] = ORIGIN
    reply(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
