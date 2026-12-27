#!/usr/bin/env python3
"""Independent zero-dependency Path B semantics builder for `selftest/v014/plugin/*.vspec`.

Handles `mode = "tier2"`, `op = "semantics"` directly from `.vspec` without importing
`translator.py`.
"""

import json
import sys

PROTOCOL = "xiryu-frontend/v1"


def atom_expr(atom: str) -> list:
    atom = atom.strip()
    if atom.startswith("not "):
        return ["not", atom_expr(atom[len("not "):])]
    if atom.startswith("state != "):
        st = atom[len("state != "):].strip()
        return ["not", ["cur", "wf_state", f"st_{st}"]]
    if atom.startswith("state == "):
        st = atom[len("state == "):].strip()
        return ["cur", "wf_state", f"st_{st}"]
    return ["cur", f"flg_{atom}", True]


def inv_bad_expr(inv: str) -> list:
    inv = inv.strip()
    if " or " in inv:
        left, right = [p.strip() for p in inv.split(" or ", 1)]
        return ["not", ["or", [atom_expr(left), atom_expr(right)]]]
    return ["not", atom_expr(inv)]


def semantics_from_vspec(source: str) -> dict:
    horizon = None
    states = None
    initial = None
    flags = []
    cases = []
    invariants = []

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
        elif line.startswith("case "):
            body = line[len("case "):].strip()
            label, rest = body.split(":", 1)
            src, rhs = rest.split("->", 1)
            set_flag = None
            if " set " in rhs:
                dst, set_flag = rhs.split(" set ", 1)
                set_flag = set_flag.strip()
            else:
                dst = rhs
            cases.append((label.strip(), src.strip(), dst.strip(), set_flag))
        elif line.startswith("invariant "):
            invariants.append(line[len("invariant "):].strip())
        else:
            raise ValueError(f"line {lineno}: unknown directive: {line}")

    if not states or initial is None or not cases or not invariants:
        raise ValueError("source must define states, initial, at least one case, and invariant")
    if horizon is None:
        horizon = 1

    transitions = []
    for label, src, dst, set_flag in cases:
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

    bad_clauses = [inv_bad_expr(inv) for inv in invariants]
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
        sem = semantics_from_vspec(req.get("source", ""))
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
