"""Tier 2 reference. Construct BSemantics directly from tuple and key comparisons."""
from itertools import combinations, product
import json
import re
import sys
import tomllib


def bit(name, value=True, phase="cur"):
    return [phase, name, value]


def negate(term):
    return ["not", term]


def expression(text, prefix):
    """Boolean subset used by the relational and membership examples."""
    tokens = re.findall(r"->|!=|==|[()]|\w+|\S", text)[::-1]

    def parse(minimum=0):
        token = tokens.pop()
        if token == "(":
            left = parse()
            if tokens.pop() != ")":
                raise ValueError("missing closing parenthesis")
        elif token == "not":
            left = negate(parse(4))
        elif token == "state":
            op = tokens.pop()
            if op not in ("==", "!="):
                raise ValueError("expected state comparison")
            left = bit("wf_state", "st_" + tokens.pop())
            if op == "!=":
                left = negate(left)
        elif token in ("true", "false"):
            left = ["const", token == "true"]
        else:
            left = bit(prefix + token)
        precedence = {"->": 1, "or": 2, "and": 3}
        while tokens and precedence.get(tokens[-1], -1) >= minimum:
            op = tokens.pop()
            right = parse(precedence[op] + (op != "->"))
            left = ["or", [negate(left), right]] if op == "->" else [op, [left, right]]
        return left

    result = parse()
    if tokens:
        raise ValueError(f"unsupported expression: {text}")
    return result


def semantics(states, start, variables, initial, actions, bad, horizon):
    variables = list(variables)
    init = [bit("wf_state", "st_" + start)] + [bit(v, v in initial) for v in variables]
    frames = {v: ["or", [["and", [bit(v, b), bit(v, b, "next")]] for b in (False, True)]]
              for v in variables}
    transitions = []
    for label, src, dst, guard, changes in actions:
        relation = [bit("wf_state", "st_" + src), bit("wf_state", "st_" + dst, "next"), *guard]
        relation.extend(bit(v, changes[v], "next") if v in changes else frames[v] for v in variables)
        transitions.append(dict(name="act_" + label, label=label, rel=["and", relation]))
    return dict(mode="induction", horizon=horizon,
                vars=[dict(name="wf_state", kind="enum", values=["st_" + s for s in states])] +
                     [dict(name=v, kind="bool", values=[True, False]) for v in variables],
                init=["and", init], assume=["const", True], transitions=transitions,
                bad=["or", bad], eventuallies=[], always_eventuallies=[], justices=[], compassions=[])


def requirement(lines):
    fields, actions, bad = {}, [], []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, value = line.strip().split(maxsplit=1)
        if key == "transition":
            match = re.fullmatch(r"(\w+): (\w+) -> (\w+)(?: set (\w+))?", value)
            if not match:
                raise ValueError("unsupported membership transition")
            label, src, dst, flag = match.groups()
            actions.append((label, src, dst, [], {"flg_" + flag: True} if flag else {}))
        elif key == "invariant":
            bad.append(negate(expression(value, "flg_")))
        elif key in ("steps", "initial", "states", "flags"):
            fields[key] = value
        else:
            raise ValueError("unsupported requirement " + key)
    return semantics(fields["states"].split(", "), fields["initial"],
                     ["flg_" + f for f in fields["flags"].split(", ")], set(),
                     actions, bad, int(fields["steps"]))


def database(spec):
    tables = spec["table"]
    rows, initial, bad, actions = {}, set(), [], []
    for name, table in tables.items():
        cols = table["columns"]
        domains = [spec["domain"][c] + (["NULL"] if c in table.get("nullable", []) else [])
                   for c in cols]
        for values in product(*domains):
            if len(rows) >= 64:
                raise ValueError("too many rows")
            symbol = "_".join(("var", name, *values))
            rows[symbol] = (name, dict(zip(cols, values)))
            if list(values) in table.get("initial", []):
                initial.add(symbol)

    # A forbidden pair cannot coexist. A dependent must have one matching parent.
    incompatible, depends = [], []
    for a, b in combinations(rows, 2):
        name, x = rows[a]
        other, y = rows[b]
        if name != other:
            continue
        table = tables[name]
        for key in [table["primary"], *table.get("unique", [])]:
            if all(x[c] == y[c] != "NULL" for c in key):
                incompatible.append({a, b})
                bad.append(["and", [bit(a), bit(b)]])
                break
    for child, (name, record) in rows.items():
        for parent in tables[name].get("references", []):
            key = tables[parent]["primary"]
            if any(record[k] == "NULL" for k in key):
                continue
            candidates = [v for v, (t, r) in rows.items()
                          if t == parent and all(record[k] == r[k] for k in key)]
            depends.append((child, candidates))
            bad.append(["and", [bit(child), negate(["or", list(map(bit, candidates))])]])

    for label, op in spec["action"].items():
        for symbol, (name, record) in rows.items():
            if name != op["table"] or ("row" in op and list(record.values()) != op["row"]):
                continue
            action = label if "row" in op else "_".join([label, *record.values()])
            guard, changes = [], {}
            if "when" in op:
                guard.append(expression(op["when"], "var_"))
            if op["op"] in ("delete", "update"):
                changes[symbol] = False
            if op["op"] == "insert":
                changes[symbol] = True
            if op["op"] == "update":
                changes["_".join(["var", name, *op["to"]])] = True
            for key, value in changes.items():
                guard.append(bit(key, not value))
            for pair in incompatible:
                if any(changes.get(k) for k in pair):
                    guard.extend(bit(k, False) for k in sorted(pair - changes.keys()))
            for child, candidates in depends:
                if changes.get(child):
                    guard.append(["or", list(map(bit, candidates))])
                if any(changes.get(p) is False for p in candidates) and not any(changes.get(p) for p in candidates):
                    guard.append(bit(child, False))
            actions.append((action, "live", "live", guard, changes))
    bad.extend(negate(expression(inv, "var_")) for inv in spec["invariants"])
    return semantics(["live", "idle"], "live", rows, initial, actions, bad, 2)


if __name__ == "__main__":
    request = json.load(sys.stdin)
    reply = dict(protocol="xiryu-frontend/v1", ok=False)
    try:
        if (request.get("protocol"), request.get("mode"), request.get("op")) != (reply["protocol"], "tier2", "semantics"):
            raise ValueError("expected tier2 semantics")
        source = request["source"]
        lines = source.splitlines()
        result = requirement(lines[1:]) if lines[:1] == ["mode induction"] else database(tomllib.loads(source))
        reply.update(ok=True, semantics=result)
    except (ValueError, IndexError, KeyError, TypeError) as exc:
        reply.update(error_kind="parse_error", message=str(exc))
    print(json.dumps(reply))
