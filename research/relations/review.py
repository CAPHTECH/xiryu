"""Suggest observation questions without executing the supplied Python source."""
import argparse
import ast
import json
from pathlib import Path
import re
import reprlib
import subprocess
from tempfile import TemporaryDirectory

from relations import RULES, inspect_rows

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"


def locations(source):
    """Literal Python dictionary outputs only, no claim of control-flow reachability."""
    fields = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    fields.setdefault(key.value, []).append(key.lineno)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            for kw in node.keywords:
                if kw.arg:
                    fields.setdefault(kw.arg, []).append(kw.lineno)
    return fields


def check(path):
    p = subprocess.run([CLI, "check", "--domain", "protocol", "--json", path],
                       capture_output=True, text=True, timeout=30)
    if p.returncode not in (0, 1):
        raise ValueError(f"model check failed: {p.stdout[-300:]} {p.stderr[-300:]}")
    doc = json.loads(p.stdout)
    row, = doc["results"]
    if (doc["schema"] != "xiryu-domain-check/v1" or row["mode"] != "induction"
            or row["assurance"] != "declarative+tv+explore"
            or {"VERIFIED": 0, "VIOLATION": 1}.get(row["status"]) != p.returncode):
        raise ValueError("expected a definitive protocol induction result")
    return row


def prove(source, kind, fields, tmp):
    """A role mapping is supplied by the reviewer. Only boolean relations lower here."""
    if kind not in ("agreement", "correspondence", "preservation"):
        return {"status": "UNMODELED"}
    a, b, *tail = fields
    guard = None
    if kind == "agreement":
        formula = f"{a} <-> {b}"
    else:
        guard = a
        consequence = b if not tail else f"({b} <-> {tail[0]})"
        formula = f"{a} -> {consequence}"
    if guard:
        tmp.write_text(source + f"\ninvariant not {guard}\n")
        if check(tmp)["status"] == "VERIFIED":
            return {"status": "INACTIVE", "candidate": formula}
    tmp.write_text(source + f"\ninvariant {formula}\n")
    result = check(tmp)
    report = {"status": result["status"], "candidate": formula}
    if result["status"] == "VIOLATION":
        witness = result["witness"]
        report["path"] = [s["transition"] for s in witness["changes"]]
        report["witness"] = witness
    return report


def review(rows, bindings, model=None, source=None, inventory=False):
    known = {role for names, _ in RULES.values() for role in names.split()}
    if set(bindings) - known or not all(isinstance(v, str) and v for v in bindings.values()):
        raise ValueError("unknown role or invalid observation name")
    lines = locations(source.read_text()) if source else {}
    flags = set()
    text = ""
    if model:
        text = model.read_text()
        if check(model)["status"] != "VERIFIED":
            raise ValueError("existing model violation; cannot attribute new counterexamples")
        for declaration in re.findall(r"^\s*flags[ \t]+([^\n#]+)", text, re.M):
            flags.update(re.findall(r"\b[A-Za-z_][A-Za-z_0-9]*\b", declaration))
    logged = {f for r in rows for f in r["observations"]}
    available = flags | set(lines) | logged
    if inventory:
        return {f: {"flag": f in flags, "source_lines": lines.get(f, []),
                    "logged": f in logged} for f in sorted(available)}
    reports = {}
    with TemporaryDirectory() as folder:
        for rule, (roles, _) in RULES.items():
            mapping = {k: bindings.get(k, k) for k in roles.split()}
            fields = list(mapping.values())
            requested = any(role in bindings for role in mapping)
            if requested and len(set(fields)) != len(fields):
                raise ValueError(f"{rule}: cannot compare a field to itself")
            if not requested and not available.issuperset(fields):
                continue
            mapped = [{"path": r["path"], "observations": {
                k: r["observations"][v] for k, v in mapping.items() if v in r["observations"]}}
                for r in rows]
            logs = inspect_rows(mapped, [rule])[rule]
            model_result = {"status": "UNMODELED"}
            if flags.issuperset(fields):
                model_result = prove(text, rule, fields, Path(folder) / "candidate.dsl")
            reports[rule] = dict(mapping=mapping, source_lines={k: lines[k] for k in fields if k in lines},
                                 logs=logs, model=model_result)
    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSON with rows, optional bindings, model and source")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--inventory", action="store_true", help="list fields before assigning roles")
    args = parser.parse_args()
    data = json.loads(args.input.read_text())
    files = {k: args.input.parent / data[k] for k in ("model", "source") if k in data}
    reports = review(data["rows"], data.get("bindings", {}), inventory=args.inventory, **files)
    if args.json or args.inventory:
        print(json.dumps(reports, ensure_ascii=False))
    elif not reports:
        print("NO_CANDIDATES")
    else:
        for name, report in reports.items():
            logs, model = report["logs"], report["model"]
            print(name, report["mapping"], "model", model["status"], "log", logs["status"],
                  f'({logs["conflicts"]}/{logs["checked"]}, missing={logs["missing"]})')
            if not logs["conflicts"] and model["status"] != "VIOLATION":
                continue
            if report["source_lines"]:
                print("  source", files["source"], report["source_lines"])
            if "path" in model:
                print("  model", model["path"])
            if "first" in logs:
                first = logs["first"]
                print("  log", first["path"], reprlib.repr(first["observations"]))
            print(" ", logs["question"])
