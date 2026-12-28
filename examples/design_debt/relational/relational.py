"""Finite relational design frontend for xiryu-frontend/v1 (Python 3.11+)."""
import itertools
import json
from pathlib import Path
import re
import sys
import tomllib

PROTOCOL = "xiryu-frontend/v1"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def names(items):
    require(isinstance(items, list) and items and len(set(items)) == len(items),
            f"expected distinct nonempty names: {items}")
    for item in items:
        require(re.fullmatch("[A-Za-z][A-Za-z0-9]*", item), f"bad identifier: {item}")
    return items


def lower(spec):
    require(spec.keys() <= {"domain", "table", "action", "invariants"}, "unknown directive")
    domains, tables = spec["domain"], spec["table"]
    require(isinstance(domains, dict) and isinstance(tables, dict) and
            isinstance(spec["action"], dict), "domain, table and action must be tables")
    names(list(domains))
    names(list(tables))
    for values in domains.values():
        require("NULL" not in names(values), "NULL is reserved, use nullable")

    rows = {}
    initial = set()
    conflicts = set()
    parents = []
    primary_groups = {}
    for table, definition in tables.items():
        require(isinstance(definition, dict), f"bad table {table}")
        for field in ("initial", "unique", "references"):
            require(isinstance(definition.get(field, []), list), f"expected list for {field}")
        require(definition.keys() <= {"columns", "primary", "unique", "references", "initial", "nullable"},
                f"unknown field in {table}")
        columns = names(definition["columns"])
        primary = names(definition["primary"])
        require(set(primary) <= set(columns), f"invalid primary key in {table}")
        nullable = names(definition["nullable"]) if "nullable" in definition else []
        require(set(nullable) <= set(columns) - set(primary), "invalid nullable columns")
        rows[table] = {}
        values_by_column = [domains[c] + (["NULL"] if c in nullable else []) for c in columns]
        for values in itertools.product(*values_by_column):
            require(len(rows[table]) < 64, "table exceeds 64 possible rows")
            flag = "_".join((table, *values))
            rows[table][values] = flag
        for values in definition.get("initial", []):
            require(isinstance(values, list), "expected initial row array")
            flag = rows[table][tuple(values)]
            require(flag not in initial, f"duplicate initial row {flag}")
            initial.add(flag)
        for key in [primary, *definition.get("unique", [])]:
            indexes = [columns.index(c) for c in names(key)]
            groups = {}
            for values, flag in rows[table].items():
                projected = tuple(values[i] for i in indexes)
                if "NULL" not in projected:
                    groups.setdefault(projected, []).append(flag)
            if key == primary:
                primary_groups[table] = groups
            for group in groups.values():
                conflicts.update(itertools.combinations(group, 2))

    flags = [flag for relation in rows.values() for flag in relation.values()]
    require(len(flags) <= 64, "model exceeds 64 possible rows")
    for table, definition in tables.items():
        for target in definition.get("references", []):
            require(table != target, "self references unsupported")
            indexes = [definition["columns"].index(c) for c in tables[target]["primary"]]
            for values, child in rows[table].items():
                key = tuple(values[i] for i in indexes)
                if "NULL" not in key:
                    # A non-key column in a parent may change without removing its key.
                    parents.append((child, primary_groups[target][key]))

    require(not any(a in initial and b in initial for a, b in conflicts), "initial key conflict")
    require(all(c not in initial or initial.intersection(ps) for c, ps in parents),
            "initial foreign key violation")
    out = ["mode induction", "steps 2", "states live, idle", "initial live"]
    out.extend("var " + f for f in flags)
    out.append("init " + " and ".join(f if f in initial else "not " + f for f in flags))
    labels = set()
    for label, action in spec["action"].items():
        require(re.fullmatch("[a-z][A-Za-z0-9_]*", label), f"bad action name {label}")
        require(isinstance(action, dict), f"bad action {label}")
        for field in ("row", "to"):
            if field in action:
                require(isinstance(action[field], list), f"expected row array for {field}")
        require(action.keys() <= {"table", "op", "row", "to", "when"}, f"bad action {label}")
        op = action["op"]
        require(op in ("insert", "delete", "update") and (op == "update") == ("to" in action),
                f"bad operation {label}")
        require(op != "update" or "row" in action, "update requires an exact source row")
        relation = rows[action["table"]]
        for row in (relation if "row" not in action else [tuple(action["row"])]):
            name = label if "row" in action else "_".join((label, *row))
            require(name not in labels, f"duplicate action {name}")
            labels.add(name)
            old = None if op == "insert" else relation[row]
            new = None if op == "delete" else relation[tuple(action.get("to", row))]
            require(old != new, f"unchanged row in {name}")
            guards = []
            if "when" in action:
                guards.append("(" + action["when"] + ")")
            if old:
                guards.append(old)
            if new:
                guards.append("not " + new)
                for pair in sorted(conflicts):
                    if new in pair and old not in pair:
                        guards.append("not " + next(f for f in pair if f != new))
            for child, matches in parents:
                if new == child:
                    guards.append("(" + " or ".join(matches) + ")")
                if old in matches and new not in matches:
                    guards.append("not " + child)
            effect = (" set " + new if new else "") + (" clear " + old if old else "")
            out.append(f"transition {name}: live -> live when " + " and ".join(guards) + effect)
    require(0 < len(labels) <= 128, "expected 1..128 actions")
    for a, b in sorted(conflicts):
        out.append(f"invariant not ({a} and {b})")
    for child, matches in parents:
        out.append(f"invariant {child} -> (" + " or ".join(matches) + ")")
    require(isinstance(spec["invariants"], list) and spec["invariants"], "missing business invariants")
    out.extend("invariant " + inv for inv in spec["invariants"])
    require(all(len(line.splitlines()) == 1 for line in out), "multiline expression")
    return "\n".join(out) + "\n"


def compile_source(source):
    source = source.replace("\r\n", "\n")
    if source.startswith("mode induction\n"):
        return source
    return lower(tomllib.loads(source))


def main():
    request = json.load(sys.stdin)
    response = {"protocol": PROTOCOL, "ok": False}
    mode = request.get("mode")
    if request.get("protocol") != PROTOCOL or (mode, request.get("op")) not in (("tier1", "compile"), ("tier2", "lower")):
        response.update(error_kind="unsupported_request", message="expected tier1 compile or tier2 lower")
    else:
        try:
            dsl = compile_source(request["source"])
            if mode == "tier1":
                response["origin"] = "relational/1"
            response.update(ok=True, dsl_text=dsl,
                            schema_toml=Path(__file__).with_name("schema.toml").read_text())
        except (ValueError, KeyError, TypeError) as exc:
            response.update(error_kind="parse_error", message=str(exc))
    print(json.dumps(response))


if __name__ == "__main__":
    main()
