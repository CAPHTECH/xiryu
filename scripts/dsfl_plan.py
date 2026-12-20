"""Generate or compare serial DSFL plans, extract a regression or minimize a reproduced failure."""
import argparse
from collections import Counter
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "xiryu-forge"))
import conformance as cf
import runner
import test_plan as tp

DEFAULT_CLI = ROOT / "xiryu-forge-rs" / "target" / "release" / ("xiryu.exe" if os.name == "nt" else "xiryu")
CLI = Path(os.environ.get("XIRYU_TEST_CLI") or DEFAULT_CLI)


def load_model(args):
    spec = runner._read_input(args.spec)
    obs = runner._read_input(args.obs)
    base, name = runner.include_base(args.spec)
    parsed, decl, naming, roles, _ = cf.load_declarative_conformance_spec(
        spec, args.domain, base_dir=base, source_name=name)
    projection = cf.tr.load_obs(obs, parsed, str(args.obs), naming=naming)
    model = cf._Model(parsed, projection, roles, naming)
    return model, tp.inputs(args.domain, spec, obs, decl)


def missing_cases(before, after):
    # ID is only a label. Preserve multiplicity, reset boundaries and every obligation.
    def key(case):
        return json.dumps({k: v for k, v in case.items() if k != "id"}, sort_keys=True)

    remaining = Counter(map(key, after))
    missing = []
    for case in before:
        signature = key(case)
        if not remaining[signature]:
            missing.append(case)
        else:
            remaining[signature] -= 1
    return missing


def compare(args):
    model, identity = load_model(args)
    limits = (cf.MAX_EPISODES, cf.MAX_DEPTH)
    old, new = [tp.read(path, args.domain, model.to_internal, identity, limits)[0]
                for path in (args.original, args.candidate)]
    lost = missing_cases(old["cases"], new["cases"])
    weakened = old.get("check_properties", False) and not new.get("check_properties", False)
    result = dict(schema="xiryu-plan-comparison/v1", status="hold" if lost or weakened else "review",
                  lost=lost, added=missing_cases(new["cases"], old["cases"]),
                  properties_removed=weakened, scope="Static case comparison only. Replay before adoption.")
    if args.retain:
        if old.get("requirements_sha256") != new.get("requirements_sha256"):
            raise ValueError("cannot merge plans with different requirement digests")
        cases = list(new["cases"])
        if len(cases) + len(lost) > limits[0]:
            raise ValueError("retained plan exceeds case limit")
        ids = {c["id"] for c in cases}
        for case in lost:
            label = case["id"]
            while label in ids:
                label = "retained/" + label
            ids.add(label)
            cases.append(dict(case, id=label))
        retained = dict(new, cases=cases, check_properties=weakened or new.get("check_properties", False))
        with args.retain.open("x", encoding="utf-8") as f:
            print(json.dumps(retained, indent=2), file=f)
        result["retained_cases"] = len(cases)
    print(json.dumps(result, indent=2))
    return 3 if result["status"] == "hold" else 0


def generate(args):
    run = subprocess.run([CLI, "capability", "--domain", args.domain, "--req", args.req,
                          "--test-paths", "--json", args.spec], stdout=subprocess.PIPE)
    if run.returncode:
        sys.stderr.buffer.write(run.stdout)
        raise SystemExit(run.returncode)
    data = json.loads(run.stdout)
    if data["schema"] != "xiryu-capability/v1" or data["status"] != "SATISFIED":
        raise ValueError("model obligations not established")
    model, identity = load_model(args)
    cases = []
    seen = set()
    for check in data["checks"]:
        label = check["name"]
        if label in seen or check["status"] != "SATISFIED":
            raise ValueError(f"duplicate or unsatisfied requirement {label}")
        seen.add(label)
        if check["kind"] == "capability":
            actions = [{"action": s["action"]} for s in check["witness"][1:]]
            cases.append(dict(id=label, purpose="witness", requirement=label, steps=actions))
        else:
            paths = [p for p in data["test_paths"] if p["name"] == label]
            if not paths or len(paths) != check["matched_states"]:
                raise ValueError(f"incomplete paths for {label}")
            for index, path in enumerate(paths):
                cases.append(dict(id=f"{label}/{index}", purpose="must_enable", requirement=label,
                                  steps=[{"action": a} for a in path["actions"]], before=path["before"]))
    if args.boundaries:
        cases.extend(boundaries(model, args.boundaries))
    plan = dict(schema=tp.SCHEMA, domain=args.domain, cases=cases, inputs=identity,
                requirements_sha256=tp.digest(runner._read_input(args.req)))
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "generated.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        tp.read(path, args.domain, model.to_internal, plan["inputs"], (cf.MAX_EPISODES, cf.MAX_DEPTH))
    return plan


def boundaries(model, action):
    """Probe a named action from each reachable state in a small finite model."""
    if action not in model.to_internal:
        raise ValueError(f"unknown action {action}")
    states = model.all_states(cf.MAX_PAIR_STATES)
    if states is None:
        raise ValueError("boundary enumeration exceeds finite state budget")
    queue = [(s, []) for s in states if all(cf.domain_tv._eval_a(i, s, None) for i in model.spec.inits)]
    seen = {cf._key(s, model.names) for s, _ in queue}
    for index, (s, prefix) in enumerate(queue):
        if index >= cf.MAX_EPISODES or len(prefix) >= cf.MAX_DEPTH:
            raise ValueError("boundary exploration exceeds plan limits")
        yield dict(id=f"boundary/{action}/{index}", purpose="boundary", before=model.pub_state(s),
                   steps=prefix + [{"action": action}])
        for act in model.actions:
            for nxt in model.successors(act, s):
                key = cf._key(nxt, model.names)
                if key not in seen:
                    seen.add(key)
                    queue.append((nxt, prefix + [{"action": model.pub(act)}]))


failure = tp.failure_key


def extract(report):
    failure(report)
    v = report["violation"]
    doc = report["plan"]["document"]
    case = doc["cases"][v["episode"]]
    # Reset failures need a nonempty case. A must_enable target cannot move to an earlier step.
    if "before" not in case and v["step"]:
        case = dict(case, steps=case["steps"][:v["step"]])
    return dict(doc, cases=[case], check_properties=report["settings"]["check_properties"])


def minimize(args, report, plan):
    expected = failure(report)
    case = plan["cases"][0]
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "candidate.json"
        cmd = [CLI, "conformance", "--domain", plan["domain"], args.spec, args.obs,
               "--plan", path, "--cmd", args.cmd, "--json"]
        if report["settings"]["check_properties"]:
            cmd.append("--check-properties")

        def reproduces(steps):
            path.write_text(json.dumps(dict(plan, cases=[dict(case, steps=steps)])), encoding="utf-8")
            result = subprocess.run(cmd, stdout=subprocess.PIPE)
            if result.returncode != 1:
                return False
            doc = json.loads(result.stdout)
            return doc["violation"]["episode"] == 0 and failure(doc) == expected

        steps, calls, reason = tp.reduce_steps(case["steps"], args.budget, reproduces)
        if steps is None:
            raise ValueError("need budget >= 2 and two reproductions of the same failure")
        print(f"{calls} runs, {len(case['steps'])} -> {len(steps)} steps, stopped: {reason}", file=sys.stderr)
        return dict(plan, cases=[dict(case, steps=steps)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    gen = modes.add_parser("generate")
    gen.add_argument("--domain", required=True)
    gen.add_argument("--req", type=Path, required=True)
    gen.add_argument("--boundaries", metavar="ACTION")
    comparison = modes.add_parser("compare", help="hold proposals missing previous cases or property checks")
    comparison.add_argument("--domain", required=True)
    comparison.add_argument("--retain", type=Path, help="write a new plan including missing cases for replay")
    comparison.add_argument("original", type=Path)
    comparison.add_argument("candidate", type=Path)
    ext = modes.add_parser("extract")
    shrink = modes.add_parser("minimize")
    shrink.add_argument("--cmd", required=True)
    shrink.add_argument("--budget", type=int, default=30)
    for mode in (ext, shrink):
        mode.add_argument("report", type=Path)
    for mode in (gen, shrink, comparison):
        mode.add_argument("spec", type=Path)
        mode.add_argument("obs", type=Path)
    args = parser.parse_args()
    if args.mode == "compare":
        return compare(args)
    if args.mode == "generate":
        plan = generate(args)
    else:
        report = json.loads(args.report.read_bytes())
        plan = extract(report)
        if args.mode == "minimize":
            plan = minimize(args, report, plan)
    print(json.dumps(plan, indent=2))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError, IndexError, runner.XiryuError) as e:
        print(f"dsfl_plan: {e}", file=sys.stderr)
        sys.exit(2)
