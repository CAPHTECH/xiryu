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


def observed_outcomes(report, plan, digest):
    if not isinstance(report, dict) or not isinstance(report.get("plan"), dict):
        raise ValueError("expected conformance JSON with a fixed plan")
    evidence = report["plan"]
    if (report["schema"] != "xiryu-conformance/v1" or report["status"] != "CONFORMS"
            or report["exit_code"] != 0 or evidence["sha256"] != digest or evidence["document"] != plan):
        raise ValueError("expected a successful conformance report for this exact base plan")
    for case, result in zip(plan["cases"], evidence["results"], strict=True):
        rows = result["observations"]
        if (result["id"] != case["id"] or result["status"] != "PASS" or len(rows) != len(case["steps"]) + 1
                or rows[0]["op"] != "reset" or result["purpose"] != case["purpose"]
                or [{"action": row["action"]} for row in rows[1:]] != case["steps"]):
            raise ValueError("report does not match the base cases")
    properties = report["settings"]["check_properties"]
    if not isinstance(properties, bool) or (plan.get("check_properties") and not properties):
        raise ValueError("incompatible property settings")
    return tp.summarize(evidence["results"])["outcomes"], properties


def select_probes(candidates, targets, room, slots):
    # Keep reset boundaries. Recompute marginal actions after each choice.
    remaining = set(targets)
    choices = []
    for case in candidates:
        actions = {step["action"] for step in case["steps"]}
        choices.append((case, actions, len(case["steps"])))
    selected = []
    while remaining and room > 0 and len(selected) < slots:
        feasible = ((case, actions & remaining, cost) for case, actions, cost in choices if cost <= room)
        best = max(feasible, key=lambda item: (len(item[1]) / item[2], len(item[1])), default=None)
        if not best or not best[1]:
            break
        case, gain, cost = best
        selected.append(case)
        remaining -= gain
        room -= cost
    return selected, remaining


def guide(args):
    if args.max_steps < 0 or bool(args.probes) != bool(args.out):
        raise ValueError("use a nonnegative --max-steps and supply --probes and --out together")
    if args.strategy == "adequacy" and not (args.report and args.probes):
        raise ValueError("adequacy selection requires --report and --probes")
    if args.strategy != "adequacy" and (args.require_case or args.variant or args.cmd):
        raise ValueError("use --strategy adequacy for selection controls")
    if args.bindings and not args.analysis_out:
        raise ValueError("--bindings requires --analysis-out")
    if args.analysis_out and (not args.report or args.probes):
        raise ValueError("--analysis-out requires --report and a separate run from --probes")
    model, identity = load_model(args)
    limits = (cf.MAX_EPISODES, cf.MAX_DEPTH)
    base, digest = tp.read(args.original, args.domain, model.to_internal, identity, limits)
    cases = base["cases"]
    inputs = {name for name, internal in model.to_internal.items() if model.roles[internal] == "input"}
    planned = {s["action"] for case in cases for s in case["steps"]}
    used = sum(len(c["steps"]) for c in cases)
    room = args.max_steps - used
    targets = inputs - planned
    result = dict(schema="xiryu-plan-guidance/v1", base_steps=used, max_steps=args.max_steps,
                  unplanned=sorted(targets), non_inputs=sorted(model.to_internal.keys() - inputs),
                  evidence="plan", scope="Action names only. Replay the output and recheck prior detections.")
    properties = base.get("check_properties", False)
    if args.report:
        report = json.loads(args.report.read_bytes())
        outcomes, properties = observed_outcomes(report, base, digest)
        if args.analysis_out:
            import plan_adequacy
            analysis = plan_adequacy.analyze(model, report, outcomes)
            if args.bindings:
                import plan_bindings
                analysis["bindings"] = plan_bindings.analyze(json.loads(args.bindings.read_bytes()), base, digest,
                                                            report["plan"]["results"])
                result["bindings"] = {k: v for k, v in analysis["bindings"].items() if k != "links"}
            plan_adequacy.save(args.analysis_out, analysis, report)
        targets = inputs - {a for a, counts in outcomes.items() if counts["applied"]}
        result.update(evidence="conformance", not_attempted=sorted(inputs - outcomes.keys()),
                      rejected_only=sorted(targets & outcomes.keys()))
    result["targets"] = sorted(targets)
    remaining = targets
    selected = []
    slots = limits[0] - len(cases)
    if args.probes:
        pool, _ = tp.read(args.probes, args.domain, model.to_internal, identity, limits)
        ids = {case["id"] for case in cases}
        if "requirements_sha256" in pool or any(c["id"] in ids for c in pool["cases"]):
            raise ValueError("use a probe pool without requirements and with fresh case IDs")
        if any(c["purpose"] != "strict_probe" or "requirement" in c or not c["steps"] for c in pool["cases"]):
            raise ValueError("supply nonempty strict_probe cases without requirements")
        candidates = missing_cases(pool["cases"], cases)
        if args.strategy == "adequacy":
            import plan_selection
            selected, remaining = plan_selection.select(args, base, model, report, outcomes, candidates,
                                                        targets, room, slots, result)
        else:
            selected, remaining = select_probes(candidates, targets, room, slots)
        if selected:
            merged = dict(base, cases=cases + selected, check_properties=(
                properties or pool.get("check_properties", False)))
            with args.out.open("x", encoding="utf-8") as f:
                print(json.dumps(merged, indent=2), file=f)
    room -= sum(len(c["steps"]) for c in selected)
    reason = None
    if result.get("missing_required"):
        reason = "missing_required"
    elif result.get("bindings", {}).get("status") == "hold":
        reason = "binding_mismatch"
    elif room < 0:
        reason = "base_over_budget"
    elif remaining and (not room or slots == len(selected)):
        reason = "no_capacity"
    elif remaining and args.probes:
        reason = "no_matching_probe_fits"
    if reason in ("binding_mismatch", "missing_required"):
        request = "Repair the missing obligation or binding and replay from reset."
    elif selected:
        request = "Replay the extended plan, recheck prior detections and rerun guide with the new report."
    elif reason in ("base_over_budget", "no_capacity"):
        request = "Keep the base cases. No room for extra tests within this budget."
    elif not remaining:
        request = "Check state and argument coverage separately. Action names alone do not establish adequacy."
    else:
        request = ("Propose short strict_probe cases from reset with fresh IDs, including enabling steps. "
                   "Check API bindings and arguments. Do not drop base cases.")
    result.update(status="hold" if reason else "review", reason=reason, written=bool(selected),
                  selected=[c["id"] for c in selected],
                  remaining_steps=room, untargeted=sorted(remaining), request=request)
    print(json.dumps(result, indent=2))
    return 3 if reason else 0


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
    gen.add_argument("--domain")
    gen.add_argument("--compose", type=Path, help="generate a protocol fixture from a SAFE product")
    gen.add_argument("--depth", type=int, help="product search depth for --compose")
    gen.add_argument("--max-tuples", type=int, help="product tuple budget for --compose")
    gen.add_argument("--out", type=Path, help="new directory for --compose")
    gen.add_argument("--req", type=Path)
    gen.add_argument("spec", type=Path, nargs="?")
    gen.add_argument("obs", type=Path, nargs="?")
    gen.add_argument("--boundaries", metavar="ACTION")
    comparison = modes.add_parser("compare", help="hold proposals missing previous cases or property checks")
    comparison.add_argument("--domain", required=True)
    comparison.add_argument("--retain", type=Path, help="write a new plan including missing cases for replay")
    comparison.add_argument("original", type=Path)
    comparison.add_argument("candidate", type=Path)
    guidance = modes.add_parser("guide", help="identify missing inputs and fit whole extra probes to a step budget")
    guidance.add_argument("--domain", required=True)
    guidance.add_argument("--max-steps", type=int, required=True, help="total steps including every base case")
    guidance.add_argument("--report", type=Path, help="successful conformance JSON for the original plan")
    guidance.add_argument("--bindings", type=Path, help="optional per-reset driver aliases")
    guidance.add_argument("--analysis-out", type=Path, help="save reachability and coverage for --report in a fresh directory")
    guidance.add_argument("--probes", type=Path, help="optional plan of proposed strict probes")
    guidance.add_argument("--out", type=Path, help="fresh path for the extended plan if any probes fit")
    guidance.add_argument("original", type=Path)
    guidance.add_argument("--strategy", choices=("actions", "adequacy"), default="actions")
    guidance.add_argument("--require-case", action="append", default=[])
    reduce = modes.add_parser("reduce", help="trial deletion of explicitly exploratory probes")
    reduce.add_argument("--domain", required=True)
    reduce.add_argument("--exploratory", action="append", required=True)
    reduce.add_argument("--out", type=Path, required=True)
    reduce.add_argument("--budget", type=int, default=10)
    reduce.add_argument("original", type=Path)
    for mode in (guidance, reduce):
        mode.add_argument("--variant", nargs=2, action="append", default=[], metavar=("NAME", "COMMAND"))
        mode.add_argument("--cmd")
        mode.add_argument("--timeout", type=int, default=30)
    ext = modes.add_parser("extract")
    shrink = modes.add_parser("minimize")
    shrink.add_argument("--cmd", required=True)
    shrink.add_argument("--budget", type=int, default=30)
    for mode in (ext, shrink):
        mode.add_argument("report", type=Path)
    for mode in (shrink, comparison, guidance, reduce):
        mode.add_argument("spec", type=Path)
        mode.add_argument("obs", type=Path)
    args = parser.parse_args()
    if args.mode == "guide":
        return guide(args)
    if args.mode == "reduce":
        import plan_selection
        model, identity = load_model(args)
        plan, _ = tp.read(args.original, args.domain, model.to_internal, identity, (cf.MAX_EPISODES, cf.MAX_DEPTH))
        return plan_selection.reduce_suite(args, plan)
    if args.mode == "compare":
        return compare(args)
    if args.mode == "generate":
        if args.compose:
            import composition_plan
            return composition_plan.generate(CLI, args, load_model)
        if args.depth is not None or args.max_tuples is not None:
            parser.error("--depth and --max-tuples require --compose")
        if args.out or not (args.domain and args.req and args.spec and args.obs):
            parser.error("generate needs --domain, --req, spec and obs or --compose MODEL --out DIR")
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
