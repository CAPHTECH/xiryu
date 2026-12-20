"""Generate a serial DSFL plan, extract a regression or minimize a reproduced failure."""
import argparse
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

CLI = ROOT / "xiryu-forge-rs" / "target" / "release" / ("xiryu.exe" if os.name == "nt" else "xiryu")


def generate(args):
    run = subprocess.run([CLI, "capability", "--domain", args.domain, "--req", args.req,
                          "--test-paths", "--json", args.spec], stdout=subprocess.PIPE)
    if run.returncode:
        sys.stderr.buffer.write(run.stdout)
        raise SystemExit(run.returncode)
    data = json.loads(run.stdout)
    if data["schema"] != "xiryu-capability/v1" or data["status"] != "SATISFIED":
        raise ValueError("model obligations not established")
    spec = runner._read_input(args.spec)
    obs = runner._read_input(args.obs)
    base, name = runner.include_base(args.spec)
    parsed, decl, naming, roles, _ = cf.load_declarative_conformance_spec(
        spec, args.domain, base_dir=base, source_name=name)
    projection = cf.tr.load_obs(obs, parsed, str(args.obs), naming=naming)
    model = cf._Model(parsed, projection, roles, naming)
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
    plan = dict(schema=tp.SCHEMA, domain=args.domain, cases=cases, inputs=tp.inputs(args.domain, spec, obs, decl),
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


def failure(report):
    v = report.get("violation")
    if report.get("status") != "CONFORMANCE_VIOLATED" or not v or v["episode"] is None:
        raise ValueError("expected a single-episode implementation violation")
    action = v["log"][-1].get("action")
    return v["reason_code"], action, v["observed"], v["prev_belief_sample"]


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
    calls = 0
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "candidate.json"
        cmd = [CLI, "conformance", "--domain", plan["domain"], args.spec, args.obs,
               "--plan", path, "--cmd", args.cmd, "--json"]
        if report["settings"]["check_properties"]:
            cmd.append("--check-properties")

        def reproduces(steps):
            nonlocal calls
            calls += 1
            path.write_text(json.dumps(dict(plan, cases=[dict(case, steps=steps)])), encoding="utf-8")
            result = subprocess.run(cmd, stdout=subprocess.PIPE)
            if result.returncode != 1:
                return False
            doc = json.loads(result.stdout)
            return doc["violation"]["episode"] == 0 and failure(doc) == expected

        steps = case["steps"]
        if args.budget < 2 or not reproduces(steps) or not reproduces(steps):
            raise ValueError("need budget >= 2 and two reproductions of the same failure")
        i = 0
        while i < len(steps) - 1 and calls + 2 <= args.budget:
            candidate = steps[:i] + steps[i+1:]
            if reproduces(candidate) and reproduces(candidate):
                steps = candidate
            else:
                i += 1
        reason = "budget" if i < len(steps) - 1 else "single deletion pass"
        print(f"{calls} runs, {len(case['steps'])} -> {len(steps)} steps, stopped: {reason}", file=sys.stderr)
        return dict(plan, cases=[dict(case, steps=steps)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    gen = modes.add_parser("generate")
    gen.add_argument("--domain", required=True)
    gen.add_argument("--req", type=Path, required=True)
    gen.add_argument("--boundaries", metavar="ACTION")
    ext = modes.add_parser("extract")
    shrink = modes.add_parser("minimize")
    shrink.add_argument("--cmd", required=True)
    shrink.add_argument("--budget", type=int, default=30)
    for mode in (ext, shrink):
        mode.add_argument("report", type=Path)
    for mode in (gen, shrink):
        mode.add_argument("spec", type=Path)
        mode.add_argument("obs", type=Path)
    args = parser.parse_args()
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
        main()
    except (ValueError, OSError, KeyError, TypeError, IndexError, runner.XiryuError) as e:
        print(f"dsfl_plan: {e}", file=sys.stderr)
        sys.exit(2)
