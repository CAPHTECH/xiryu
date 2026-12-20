"""Local workflow experiment. Never modify a source model or infer business intent."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
API = ROOT / "examples/api"
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
CODES = {
    "check": {"VERIFIED": 0, "VIOLATION": 1},
    "capability": {"SATISFIED": 0, "UNSATISFIED": 1},
    "ambiguity": {"NO_DIVERGENCE": 0, "DIVERGENT": 1, "INCOMPLETE": 3},
}


def run(tool, path, *options):
    proc = subprocess.run([CLI, tool, "--domain", "workflow", "--json", *options, path],
                          capture_output=True, timeout=30)
    if proc.returncode not in CODES[tool].values():
        raise ValueError(f"{tool} exited {proc.returncode}: {proc.stderr[:400]!r}")
    doc = json.loads(proc.stdout)
    schema = "domain-check" if tool == "check" else tool
    if doc["schema"] != f"xiryu-{schema}/v1":
        raise ValueError("unknown evidence schema")
    if tool == "check":
        doc, = doc["results"]
        if doc["mode"] != "induction" or doc["assurance"] != "declarative+tv+explore":
            raise ValueError("unexpected check scope")
    if CODES[tool].get(doc["status"]) != proc.returncode:
        raise ValueError("unexpected verdict")
    return doc


def edit(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"fixture changed: {old}")
    return source.replace(old, new)


def investigate(folder, name, model, counter, limit, requirements, observations=()):
    prop = f"{counter} > {limit}"
    path = folder / f"{name}.dsl"
    path.write_text(model, encoding="utf-8")
    base = run("check", path)
    if base["status"] != "VERIFIED":
        raise ValueError("cannot attribute a violation to a new property on a failing baseline")
    caps = run("capability", path, "--req", requirements)
    candidate = folder / f"{name}-candidate.dsl"
    candidate.write_text(model + "\nforbid " + prop + "\n", encoding="utf-8")
    check = run("check", candidate)
    row = dict(model=name, baseline=base["status"], forbid=prop, check=check["status"],
               scope=check["scope"], capabilities={c["name"]: c["status"] for c in caps["checks"]})
    if check["status"] == "VIOLATION":
        row["counterexample"] = check["witness"]["changes"]
    # A capability witness is a concrete example, not a universal constraint.
    row["required_examples_over_limit"] = [
        dict(name=c["name"], actions=[e["action"] for e in c["witness"][1:]],
             peak=max(e["state"][counter] for e in c["witness"]))
        for c in caps["checks"] if c["kind"] == "capability" and c["status"] == "SATISFIED"
        and any(e["state"][counter] > limit for e in c["witness"])
    ]
    for label, field, extra in observations:
        target = candidate if label == "assertion_only" else path
        pair = run("ambiguity", target, "--input-actions", "recv_payment_ok",
                   "--internal-actions", "ship_order,dedup_ignore", "--observe", field, *extra)
        info = dict(status=pair["status"], field=field, horizon=pair["horizon"])
        if pair["status"] == "DIVERGENT":
            info["inputs"] = [event["action"] for event in pair["common_inputs"]]
            info["paths"] = [dict(actions=[e["action"] for e in pair["trace_"+side][1:]],
                                  observed=pair["observation_"+side]) for side in ("a", "b")]
        row[label] = info
    return row


def experiment(folder):
    webhook = (API/"payment_webhook_ambiguity.dsl").read_text()
    observed = [("shipments", "shipments", [])]
    variants = {
        "original": webhook,
        "force_reship": edit(webhook, "when already_shipped", "when already_shipped and shipments == 0"),
        "block_repeat": edit(webhook, "when payments_received < 2", "when payments_received < 1"),
        "guard_shipment": edit(webhook, "when shipments < 2", "when shipments < 2 and not already_shipped"),
    }
    results = []
    for name, model in variants.items():
        probes = observed.copy()
        if name == "original":
            probes.extend([("coarse", "already_shipped", []), ("assertion_only", "shipments", []),
                           ("budget", "shipments", ["--max-states", "1"])])
        results.append(investigate(folder, name, model, "shipments", 1, HERE/"webhook.txt", probes))
    retry = (API/"payment_v2_design.dsl").read_text()
    req = API/"payment_v2_capabilities.txt"
    for limit in (0, 1, 2):
        results.append(investigate(folder, f"retry_bound_{limit}", retry, "auth_retries", limit, req))
    reduced = edit(retry, "when auth_retries < 2", "when auth_retries < 1")
    results.append(investigate(folder, "restrict_retry", reduced, "auth_retries", 1, req))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="compare the evidence to the saved experiment")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        results = experiment(Path(tmp))
    if args.verify:
        if results != json.loads((HERE/"results.json").read_bytes()):
            raise SystemExit("evidence changed, inspect the experiment before updating results")
        print(f"Matched {len(results)} probes, including negative and incomplete controls.")
    else:
        print(json.dumps(results, indent=2, ensure_ascii=False))
