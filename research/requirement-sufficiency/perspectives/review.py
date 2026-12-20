"""User supplies the semantic binding. Validate the public API and check exact paths."""
import ast
import json
from pathlib import Path
import subprocess
import sys
import tomllib

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from external_study import compare, plan_adequacy, run

BASE = "876a12a1988c1789799a1d6919abdce38a62a0ff"
END = "669f3a027828d19786e708b511277fabcd6b9532"


def contracts(repo):
    source = subprocess.check_output(["git", "show", BASE+":src/blinker/base.py"], cwd=repo)
    signal, = [c for c in ast.parse(source).body if isinstance(c, ast.ClassDef) and c.name == "Signal"]
    return {f.name: [f.lineno, ast.get_docstring(f)] for f in signal.body
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and not f.name.startswith("_")}


def review(cases, api, model, mapping, traces):
    if run("check", model)["status"] != "VERIFIED":
        raise ValueError("unsafe model")
    text = model.read_text()
    cf = plan_adequacy.cf
    spec, decl, naming, roles, _ = cf.load_declarative_conformance_spec(text, "workflow")
    explored, reason = plan_adequacy.explore(cf._Model(spec, None, roles, naming))
    if not explored:
        raise ValueError(reason)
    paths, graph = explored
    initial, = [k for k, path in paths.items() if not path]
    fields = set(json.loads(initial))
    actions = {action.label for action in decl.actions}
    reachable = {a for edges in graph.values() for a in edges}
    if any(not path.startswith("$.") or "." in path[2:] for path in mapping.values()):
        raise ValueError("only direct snapshot fields supported")
    result = {}
    for name, (aspect, method, question, seq, expected) in cases.items():
        line, doc = api[method]
        if not doc or not expected:
            raise ValueError("need documented API and expected effect")
        steps = seq.split()
        unknown = sorted(set(steps) - actions)
        missing = sorted(set(expected) - fields)
        unobserved = sorted(set(expected) - mapping.keys())
        status = "unmodeled"
        if not unknown:
            case = dict(steps=steps, source=method, expect=expected)
            status = ("unreachable" if set(steps) - reachable
                      else compare(text, [case])[0]["status"])
            cap = run("capability", model, "--capability", "case: " + " -> ".join(steps))
            if (cap["status"] == "SATISFIED") != (status != "unreachable"):
                raise ValueError("graph/witness disagreement")
        events = [t for t in traces if t["steps"] == steps]
        values = [{k: t["snapshot"].get(mapping[k][2:]) for k in expected if k in mapping}
                  for t in events]
        if unobserved or not values or any(None in row.values() for row in values):
            effect = "unchecked"
        else:
            effect = "consistent" if all(row == expected and all(type(row[k]) is type(expected[k]) for k in row) for row in values) else "mismatch"
        result[name] = dict(aspect=aspect, source=f"Signal.{method}:{line}", question=question,
                            missing_actions=unknown, missing_fields=missing, unobserved=unobserved,
                            model=status, executed=bool(events), effect=effect)
    return result


if __name__ == "__main__":
    api = contracts(sys.argv[1])
    cases = json.loads((HERE/"cases.json").read_text())
    mapping = tomllib.loads((HERE/"obs.toml").read_text())["map"]
    traces = json.loads((HERE/"baseline.json").read_text())
    print(json.dumps(review(cases, api, HERE/"signal.dsl", mapping, traces), indent=2))
