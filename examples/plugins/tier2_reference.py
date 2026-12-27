#!/usr/bin/env python3
"""Minimal zero-dependency Tier 2 Path B reference semantics (Python 3 stdlib only).

Handles `mode: "tier2"`, `op: "semantics"` only. Computes BSemantics JSON
directly from the `.kv` source without invoking `tier2_translator.py`.
"""

import json
import sys

PROTOCOL = "xiryu-frontend/v1"


def parse_expr_to_bad(inv: str) -> list:
    # Minimal parser supporting `state != <st> or <flag>` and `state != <st>`
    # matching the sample `.kv` invariants cleanly without sharing Path A code.
    inv = inv.strip()
    if " or " in inv:
        left, right = [p.strip() for p in inv.split(" or ", 1)]
        return ["not", ["or", [parse_atom(left), parse_atom(right)]]]
    return ["not", parse_atom(inv)]


def parse_atom(atom: str) -> list:
    atom = atom.strip()
    if atom.startswith("state != "):
        st = atom[len("state != "):].strip()
        return ["not", ["cur", "wf_state", f"st_{st}"]]
    if atom.startswith("state == "):
        st = atom[len("state == "):].strip()
        return ["cur", "wf_state", f"st_{st}"]
    return ["cur", f"flg_{atom}", True]


def build_semantics(source: str) -> dict:
    horizon = None
    states = None
    initial = None
    flags = []
    raw_steps = []
    invariants = []

    # Pass 1: collect all declarations (including all flags) before building
    # transition frame clauses so flags declared after a step are still framed.
    for lineno, raw in enumerate(source.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("steps "):
            if horizon is not None:
                raise ValueError(f"line {lineno}: duplicate steps directive")
            horizon = int(line[len("steps "):].strip())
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
            label, rest = body.split(":", 1)
            src, rhs = rest.split("->", 1)
            set_flag = None
            if " set " in rhs:
                dst, set_flag = rhs.split(" set ", 1)
                set_flag = set_flag.strip()
            else:
                dst = rhs
            raw_steps.append((label.strip(), src.strip(), dst.strip(), set_flag))
        elif line.startswith("invariant "):
            invariants.append(line[len("invariant "):].strip())
        else:
            raise ValueError(f"line {lineno}: unknown directive: {line}")

    if not states or initial is None or not raw_steps or not invariants:
        raise ValueError("source must define states, initial, at least one step, and invariant")
    if horizon is None:
        horizon = 1

    # Pass 2: build transitions framing every declared flag not explicitly set.
    transitions = []
    for label, src, dst, set_flag in raw_steps:
        clauses = [
            ["cur", "wf_state", f"st_{src}"],
            ["next", "wf_state", f"st_{dst}"],
        ]
        if set_flag:
            clauses.append(["next", f"flg_{set_flag}", True])
        for f in flags:
            if f != set_flag:
                clauses.append([
                    "or",
                    [
                        ["and", [["cur", f"flg_{f}", True], ["next", f"flg_{f}", True]]],
                        ["and", [["cur", f"flg_{f}", False], ["next", f"flg_{f}", False]]],
                    ],
                ])
        transitions.append({
            "name": f"act_{label}",
            "label": label,
            "rel": ["and", clauses],
        })

    vars_list = [{"name": "wf_state", "kind": "enum", "values": [f"st_{s}" for s in states]}]
    init_clauses = [["cur", "wf_state", f"st_{initial}"]]
    for f in flags:
        vars_list.append({"name": f"flg_{f}", "kind": "bool", "values": [True, False]})
        init_clauses.append(["cur", f"flg_{f}", False])

    bad_clauses = [parse_expr_to_bad(inv) for inv in invariants]
    bad = bad_clauses[0] if len(bad_clauses) == 1 else ["or", bad_clauses]

    return {
        "mode": "bmc",
        "horizon": horizon,
        "vars": vars_list,
        "transitions": transitions,
        "init": ["and", init_clauses],
        "assume": ["const", True],
        "bad": bad,
        "eventuallies": [],
        "always_eventuallies": [],
        "justices": [],
        "compassions": [],
    }


def reply(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        req = json.loads(sys.stdin.read())
    except Exception as exc:
        reply({"protocol": PROTOCOL, "ok": False, "error_kind": "invalid_json", "message": str(exc)})
        return 0

    if req.get("protocol") != PROTOCOL or req.get("mode") != "tier2" or req.get("op") != "semantics":
        reply({
            "protocol": PROTOCOL,
            "ok": False,
            "error_kind": "unsupported_request",
            "message": f"expected tier2 semantics under {PROTOCOL}",
        })
        return 0

    try:
        sem = build_semantics(req.get("source", ""))
    except ValueError as exc:
        reply({"protocol": PROTOCOL, "ok": False, "error_kind": "parse_error", "message": str(exc)})
        return 0

    reply({
        "protocol": PROTOCOL,
        "ok": True,
        "semantics": sem,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
