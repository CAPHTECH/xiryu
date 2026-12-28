"""Run finite change scenarios. Keep reports and pending decisions in a fresh directory."""
from itertools import combinations
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
X = os.environ.get("XIRYU_BIN", ROOT / "../../xiryu-forge-rs/target/release/xiryu")
PLUGIN = ["--frontend-plugin", "relational/plugin.toml"]
SM = ["--domain", "state_machine"]


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def run(*args, codes=(0,), data=None):
    p = subprocess.run([X, *args, "--json"], cwd=ROOT, text=True, input=data,
                       capture_output=True)
    require(p.returncode in codes, (args, p.returncode, p.stderr, p.stdout))
    return json.loads(p.stdout)


def save(folder, name, value):
    (folder / name).write_text(json.dumps(value, indent=2) + "\n")


def structure(folder):
    # Distinguish gaps in the full state space from traps reachable from init.
    for name, domain, terminal in [
        ("membership/v2", "state_machine", "state == both or state == only_b"),
        ("events/reason", "state_machine", "state == both_saved"),
        ("api/lookup", "workflow", "state == done"),
    ]:
        cmd = [X, "structure", "--domain", domain, "--strict", "--terminal", terminal]
        if name == "api/lookup":
            coverage = subprocess.run([*cmd, "--checks", "coverage", name + ".dsl"],
                                      cwd=ROOT, text=True, capture_output=True)
            require(coverage.returncode == 1 and "unreachable from init" in coverage.stdout
                    and "0 reachable deadlocks" in coverage.stdout, coverage)
            (folder / "lookup-coverage.txt").write_text(coverage.stdout)
            print(coverage.stdout.strip())
            cmd.extend(["--checks", "scc,determinism", "--actions", "lookup_paid,lookup_rejected"])
        else:
            cmd.extend(["--checks", "coverage,scc"])
        out = subprocess.check_output([*cmd, name + ".dsl"], cwd=ROOT, text=True)
        require("trap_sccs=0" in out and "deadlocks=0" in out, out)
        (folder / (Path(name).name + "-structure.txt")).write_text(out)
        print(out.strip())


def membership(folder):
    old, new = "membership/v1.dsl", "membership/v2.dsl"
    delta = run("diff", *SM, old, new, codes=(1,))
    require(delta["status"] == "CHANGED" and delta["changes"] == ["requirements"], delta)
    ends = []
    for trace in (delta["old_trace"], delta["new_trace"]):
        require([step["action"] for step in trace[1:]] == ["join_a", "add_b"], trace)
        ends.append(trace[-1]["state"]["state"])
    require(ends == ["only_b", "both"], ends)
    save(folder, "diff.json", delta)
    query = ["--observe", "state", "--inputs", "join_a,add_b"]
    ambiguous = "scenarios/ambiguous.dsl"
    report = run("ambiguity", *SM, "--input-actions", "join_a,add_b", "--internal-actions",
                 "replace,retain", *query, ambiguous, codes=(1,))
    require(report["status"] == "DIVERGENT" and
            {report[k]["state"] for k in ("observation_a", "observation_b")} == set(ends), report)
    save(folder, "ambiguity.json", report)
    entry = run("judgment", *SM, "--store", folder / "pending.json", "--spec", ambiguous,
                "--from-ambiguity", folder / "ambiguity.json")
    require(entry["undecided_count"] == 1 and entry["entry"]["status"] == "undecided", entry)
    fixed = run("ambiguity", *SM, "--input-actions", "join_a,join_b,add_b", *query, new)
    require(fixed["status"] == "NO_DIVERGENCE", fixed)
    # Require both observed outcomes for the SAME call. Can one deterministic result do so?
    clauses = [{"id": version, "literals": [{"variable": "retain_A", "negated": state == "only_b"}]}
               for version, state in zip(("v1", "v2"), ends)]
    save(folder, "conflict.json", {"mode": "analyze", "formula": {
        "space_id": "same_add_b", "clauses": clauses}})
    save(folder, "v2-ambiguity.json", fixed)
    print("add_b:", ends, "DIVERGENT in draft, NO_DIVERGENCE in v2,", entry["entry"]["id"], "undecided")


def sqlite_replay(folder):
    for version, key in (("v1", "user"), ("v2", "user,tenant")):
        db = sqlite3.connect(":memory:")
        try:
            db.execute(f"CREATE TABLE memberships(user TEXT,tenant TEXT, PRIMARY KEY({key}))")
            trace = [{"state": {"state": "empty", "joined": False}}]
            for action, tenant in [("join_a", "A"), ("add_b", "B")]:
                db.execute("INSERT OR REPLACE INTO memberships VALUES ('U',?)", (tenant,))
                rows = tuple(r[0] for r in db.execute("SELECT tenant FROM memberships ORDER BY tenant"))
                state = {("A",): "only_a", ("B",): "only_b", ("A","B"): "both"}[rows]
                trace.append({"action": action, "state": {"state": state, "joined": True}})
        finally:
            db.close()
        log = "".join(json.dumps(row) + "\n" for row in trace)
        (folder / f"{version}.jsonl").write_text(log)
        for contract in ("v1", "v2"):
            same = contract == version
            report = run("trace", "check", *SM, "--jsonl", f"membership/{contract}.dsl", "-",
                         data=log, codes=(0,) if same else (5,))
            require(report["status"] == "CONFORMS" if same else
                    report["reason_code"] == "EFFECT_MISMATCH" and report["invalid_step"] == 2, report)
            print(f"SQLite {version} / {contract}: {report['status']}")


def variant(source, config):
    changes = {"member_unique": ("[table.member]", "unique"),
               "grant_unique": ("[table.grant]", "unique"),
               "grant_references": ("[table.grant]", "references"),
               "leave_when": ("[action.leave]", "when"),
               "promote_when": ("[action.promote]", "when")}
    for name, value in config.items():
        if name == "changes":
            continue
        section, key = changes[name]
        before, body = source.split(section)
        lines = body.splitlines()
        end = next((i for i, line in enumerate(lines) if line.startswith("[")), len(lines))
        kept = [line for line in lines[:end] if not line.startswith(key + " ")]
        replacement = f"{key} = {json.dumps(value)}"
        source = before + "\n".join([section, replacement, *kept, *lines[end:]]) + "\n"
    return source


def path_dependence(folder):
    spec = "futures/order.dsl"
    report = run("check", *SM, spec, codes=(1,))["results"][0]
    require(report["status"] == "VIOLATION", report)
    paths = run("capability", *SM, "--req", "futures/order.req", spec)
    ends = {c["name"]: c["witness"][-1]["state"] for c in paths["checks"]}
    for key, recorded in (("early", True), ("late", False)):
        require(ends[key] == dict(state="reporting", capture=True, roles=True,
                                  historical_grant=recorded), ends)
    require([s["transition"] for s in report["witness"]["changes"]] ==
            ["enable_first", "grant_unrecorded", "ensure_logging", "enable_report"], report)
    save(folder, "histories.json", dict(**ends, counterexample=report, paths=paths))


def tenant_matrix(folder):
    source = (ROOT / "relational/tenants.toml").read_text()
    designs = tomllib.loads((ROOT / "scenarios/designs.toml").read_text())
    context = {}
    outcomes = json.loads((ROOT / "scenarios/outcomes.json").read_text())
    columns = ["integrity", *outcomes]
    constants = {"account_U", "account_V", "org_A", "org_B", "org_C", "org_D"}
    options = json.loads((ROOT / "relational/options.json").read_text())
    candidates = []
    print("design", *columns)
    for design, config in designs.items():
        model = folder / (design + ".toml")
        model.write_text(variant(source, config))
        safety = run("check", *PLUGIN, model, codes=(0, 1))["results"][0]
        require(safety["status"] in ("VERIFIED", "VIOLATION"), safety)
        report = run("capability", *PLUGIN, "--req", "scenarios/tenant.req", model, codes=(0, 1))
        save(folder, design + ".json", {"safety": safety, "capabilities": report})
        checked = report["checks"]
        require([c["name"] for c in checked] == columns[1:] and
                all(c["status"] in ("SATISFIED", "UNSATISFIED") for c in checked), report)
        passed = ["integrity"] if safety["status"] == "VERIFIED" else []
        for check in checked:
            if check["status"] == "SATISFIED":
                state = check["witness"][-1]["state"]
                rows = {k for k, value in state.items() if value is True}
                require(rows == constants.union(outcomes[check["name"]]), (design, check["name"], rows))
                passed.append(check["name"])
            else:
                require(check["ground"]["failing_action"], check)
        context[design] = passed
        print(design, *("+" if c in passed else "-" for c in columns))
        candidates.append(dict(id=design, scores=dict(changes_now=config["changes"],
                               blocked_scenarios=len(set(columns[2:]) - set(passed))),
                               violated_hard_constraints=[c for c in ("integrity", "existing") if c not in passed]))
    require(context == json.loads((ROOT / "scenarios/expected.json").read_text()), context)
    save(folder, "context.json", {"context": dict(objects=list(context), attributes=columns, incidences=context)})
    options["problem"]["candidates"] = candidates
    save(folder, "rollout.json", options)
    # Pick a minimum set of observations distinguishing all designs in this matrix.
    pairs = [sorted(set(a) ^ set(b)) for a, b in combinations(context.values(), 2)]
    require(all(pairs), "two designs are indistinguishable on this scenario set")
    save(folder, "distinguish.json", {"mode": "hitting_set", "problem": {
        "universe_sets": pairs, "max_nodes": 1000}})


if __name__ == "__main__":
    folder = Path(sys.argv[1]).resolve()
    folder.mkdir()
    print("Reports:", folder)
    structure(folder)
    membership(folder)
    sqlite_replay(folder)
    tenant_matrix(folder)
    path_dependence(folder)
    subprocess.run([sys.executable, "-B", ROOT / "futures/evaluate.py", folder], check=True)
