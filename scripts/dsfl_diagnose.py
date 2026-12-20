"""Check independent requirements, drive an implementation and review surviving variants."""
import argparse
import itertools
import json
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import dsfl_plan as plans

sys.path.insert(0, str(plans.ROOT / "sdk"))
import bridge


def write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


def check_projection(original, audit):
    """Only attribute a new detection to observation when previous mappings are preserved."""
    def parts(path):
        doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        return doc.pop("map", {}), set(doc.pop("hidden", [])), doc

    old, hidden, opts = parts(original)
    new, remaining, other = parts(audit)
    added = new.keys() - old.keys()
    ignored = set(opts.pop("ignore", []))
    retained = set(other.pop("ignore", []))
    paths = {new[k] for k in added if isinstance(new[k], str)}
    if (not retained <= ignored or not (ignored - retained) <= paths
            or not added or added != hidden - remaining or not remaining < hidden
            or opts != other or any(k not in new or new[k] != v for k, v in old.items())):
        raise ValueError("--audit-obs must only map previously hidden fields")
    return sorted(added)


def suggest_projections(original, out):
    """One explicit opt-in per diagnosis. Never invent a driver field from a model name."""
    doc = tomllib.loads(original.read_text(encoding="utf-8-sig"))
    hidden = doc.get("hidden", [])
    ignored = doc.get("ignore", [])
    fields = sorted(k for k in hidden if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", k)
                    and "$." + k in ignored)
    if not fields:
        raise ValueError("--suggest-obs needs a hidden variable and matching ignored $.name path")
    mapping = doc.pop("map", {})
    if any(isinstance(v, dict) for v in doc.values()):
        raise ValueError("use --audit-obs for additional TOML tables")

    # The supported subset uses strings, booleans and arrays of strings.
    def entry(k, v):
        return json.dumps(k, ensure_ascii=False) + " = " + json.dumps(v, ensure_ascii=False)

    for i, field in enumerate(fields, 1):
        path = "$." + field
        options = dict(doc, hidden=[k for k in hidden if k != field],
                       ignore=[k for k in ignored if k != path])
        lines = [entry(k, v) for k, v in options.items()] + ["", "[map]"]
        lines.extend(entry(k, v) for k, v in {**mapping, field: path}.items())
        obs = out / f"review-obs-{i}.toml"
        obs.write_text("\n".join(lines) + "\n", encoding="utf-8")
        yield obs


def extensions(plan, actions, depth, budget):
    """Extend successful intended histories, including reset. Preserve different histories."""
    prefixes = {(): None}
    for case in plan["cases"]:
        path = tuple(step["action"] for step in case["steps"])
        for i in range(1, len(path)+1):
            prefixes.setdefault(path[:i], case["id"])
    seen = set(prefixes)
    cases = []
    for size in range(1, depth+1):
        for suffix in itertools.product(actions, repeat=size):
            for prefix, origin in prefixes.items():
                path = prefix + suffix
                if path in seen:
                    continue
                if len(cases) == budget or len(path) > plans.cf.MAX_DEPTH:
                    return cases, True
                seen.add(path)
                case = dict(id=f"explore/{len(cases)}", purpose="probe",
                            steps=[{"action": a} for a in path])
                if origin is not None:
                    case["id"] += "/" + origin
                cases.append(case)
    return cases, False


def drive(args, cmd, path, obs):
    proc = subprocess.run([plans.CLI, "conformance", "--domain", args.domain, args.spec,
                           obs, "--plan", path, "--cmd", cmd, "--check-properties",
                           "--timeout", str(args.timeout), "--json"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode == 2:
        raise ValueError(f"conformance failed for {path.name}; check driver, timeout and inputs")
    doc = json.loads(proc.stdout)
    cases = json.loads(path.read_bytes())["cases"]
    if doc["plan"]["document"]["cases"] != cases:
        raise ValueError("conformance returned a different plan")
    if (doc.get("violation") or {}).get("reason_code") == "NEVER_APPLIED":
        # A plan-wide verdict has no single responsible case.
        if proc.returncode != 1 or doc["status"] != "CONFORMANCE_VIOLATED" or doc["exit_code"] != 1:
            raise ValueError("inconsistent plan-wide verdict")
    else:
        bridge.normalize([c["id"] for c in cases], proc.returncode, doc, [])
    return doc


def evidence(doc):
    result = {"status": doc["status"]}
    v = doc.get("violation")
    if v:
        result.update(reason=v["reason_code"], step=v["step"])
        if v["episode"] is not None:
            case = doc["plan"]["document"]["cases"][v["episode"]]
            result.update(case=case["id"], requirement=case.get("requirement"),
                          actions=[s["action"] for s in case["steps"][:v["step"]]])
    return result


def difference(reference, variant):
    for i, (a, b) in enumerate(zip(reference["plan"]["results"], variant["plan"]["results"])):
        for j, (x, y) in enumerate(zip(a["observations"], b["observations"])):
            if x != y:
                fields = sorted(k for k in x["state"].keys() | y["state"].keys()
                                if x["state"].get(k) != y["state"].get(k))
                return dict(episode=i, case=a["id"], step=j, fields=fields,
                            reference=x.get("outcome"), variant=y.get("outcome"))
    return None


def verified_case(args, idx, cmd, obs, case_plan, expected, *, history_key=None):
    """A candidate must pass on the original and reproduce twice on the variant."""
    path = write(args.out / f"trial-{idx}.json", case_plan)
    if drive(args, args.cmd, path, obs)["status"] != "CONFORMS":
        return None
    first = drive(args, cmd, path, obs)
    v = first.get("violation") or {}
    if (first["status"] != "CONFORMANCE_VIOLATED" or v.get("episode") != 0
            or v["reason_code"] == "IMPLEMENTATION_ERROR"):
        return None
    again = drive(args, cmd, path, obs)
    if expected is None:
        if v["reason_code"] != "ENABLED_REJECTED" or v["step"] != len(case_plan["cases"][0]["steps"]):
            return None
    elif v["step"] != expected["violation"]["step"] or plans.failure(first) != plans.failure(expected):
        return None
    if evidence(first) != evidence(again) or plans.failure(first) != plans.failure(again):
        return None
    if history_key is not None and not (history_key(expected) == history_key(first) == history_key(again)):
        return None
    path = path.rename(args.out / f"candidate-{idx}.json")
    return dict(plan=path.name, violation=evidence(first))


def propose_enable(args, idx, cmd, obs, ref, diff):
    """Re-generate from a reviewable requirement. The witness may differ from the probe."""
    rows = ref["plan"]["results"][diff["episode"]]["observations"]
    before, after = rows[diff["step"]-1:diff["step"]+1]
    if before["candidates"] != 1 or not after["certainly_enabled"]:
        return None
    terms = []
    for key, value in before["state"].items():
        if not re.fullmatch(r"[A-Za-z_]\w*", key):
            return None
        if isinstance(value, bool):
            terms.append(key if value else "not " + key)
        elif type(value) is int or isinstance(value, str) and re.fullmatch(r"[A-Za-z_]\w*", value):
            terms.append(f"{key} == {value}")
        else:
            return None
    existing = args.req.read_text(encoding="utf-8").rstrip()
    suffix = idx
    while re.search(rf"\breview_enable_{suffix}\b", existing):
        suffix += 1
    label = f"review_enable_{suffix}"
    rule = f"must_enable {label}: {after['action']} when " + (" and ".join(terms) or "true")
    content = existing + "\n" + rule + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp) / f"review-{idx}.txt"
        req.write_text(content, encoding="utf-8")
        command = [sys.executable, "-B", plans.__file__, "generate", "--domain", args.domain,
                   "--req", req, args.spec, obs]
        if args.boundaries:
            command.extend(["--boundaries", args.boundaries])
        result = subprocess.run(command, capture_output=True)
        if result.returncode:
            return None
        plan = json.loads(result.stdout)
        plan["check_properties"] = True
        path = write(req.with_suffix(".json"), plan)
        if drive(args, args.cmd, path, obs)["status"] != "CONFORMS":
            return None
        first = drive(args, cmd, path, obs)
        outcome = evidence(first)
        if (outcome.get("requirement") != label or outcome.get("reason") != "ENABLED_REJECTED"
                or outcome["status"] != "CONFORMANCE_VIOLATED"):
            return None
        again = drive(args, cmd, path, obs)
        if evidence(again) != outcome or plans.failure(again) != plans.failure(first):
            return None
        (args.out / req.name).write_text(content, encoding="utf-8")
        write(args.out / path.name, plan)
        return dict(rule=rule, requirements=req.name, plan=path.name, violation=outcome)


def review(args, idx, cmd, ref, variant, obs, stage, stage_path):
    item = dict(stage=stage, **evidence(variant))
    v = variant.get("violation") or {}
    if variant["status"] == "CONFORMANCE_VIOLATED":
        if v.get("episode") is None or v["reason_code"] == "IMPLEMENTATION_ERROR":
            return dict(item, finding="UNRESOLVED")
        candidate = plans.extract(variant)
        finding = {"requirements": "DETECTED", "explore": "MISSING_PATH", "pbt": "MISSING_PATH",
                   "observation": "OBSERVATION_GAP", "pbt_observation": "OBSERVATION_GAP"}[stage]
        if stage == "pbt" and v["reason_code"] == "ENABLED_REJECTED":
            # Strict PBT enforces acceptance. A named capability may only promise a witness.
            diff = dict(episode=v["episode"], step=v["step"])
            rows = ref["plan"]["results"][v["episode"]]["observations"]
            if rows[v["step"]]["outcome"] == "applied":
                finding = "ACCEPTANCE_GAP"
    elif variant["status"] == "CONFORMS" or (
            variant["status"] == "INCOMPLETE" and v.get("reason_code") == "PATH_NOT_REACHED"):
        diff = difference(ref, variant)
        if not diff:
            return dict(item, finding="SURVIVED" if not v else "UNRESOLVED")
        item["difference"] = diff
        # A probe can reject a request even when the original applied it.
        # Try a stronger path as a proposal only, never score this as a prior kill.
        i, step = diff["episode"], diff["step"]
        rows = ref["plan"]["results"][i]["observations"]
        if not step or diff["variant"] != "rejected" or not all(
                r["outcome"] == "applied" for r in rows[1:step+1]):
            return dict(item, finding="ALLOWED_DIFFERENCE")
        plan = ref["plan"]["document"]
        case = plan["cases"][i]
        steps = case["steps"][:step]
        candidate = dict(plan, cases=[dict(id=case["id"], purpose="required_path", steps=steps)],
                         check_properties=True)
        finding = "ACCEPTANCE_GAP"
    else:
        return dict(item, finding="UNRESOLVED")
    expected = variant if variant["status"] == "CONFORMANCE_VIOLATED" else None
    result = verified_case(args, idx, cmd, obs, candidate, expected)
    if not result:
        if stage in ("pbt", "pbt_observation") and v.get("episode", 0) and expected:
            # A reset failure can require earlier episodes. Preserve the whole
            # sampled plan and avoid inferring a rule from an isolated reset.
            path = stage_path
            again = drive(args, cmd, path, obs)
            if evidence(again) == evidence(variant) and plans.failure(again) == plans.failure(variant):
                return dict(item, finding="FULL_PLAN_ONLY", replay=path.name)
        return dict(item, finding="UNCONFIRMED")
    if finding == "ACCEPTANCE_GAP":
        proposal = propose_enable(args, idx, cmd, obs, ref, diff)
        if proposal:
            item["proposal"] = proposal
    elif finding == "MISSING_PATH" and item.get("reason") == "GUARD_FALSE":
        item["review"] = "Keep this rejection probe. Consider --boundaries for the final action."
    item.update(finding=finding, candidate=result)
    return item


def load_pbt(path, plan):
    """Only import requests. Never trust a prior verdict or carry over its command."""
    text = plans.runner._read_input(path)
    doc = plans.cf.tr._loads_raw(text, str(path))
    if (not isinstance(doc, dict) or doc.get("schema") != plans.tp.SCHEMA
            or doc.get("domain") != plan["domain"] or doc.get("inputs") != plan["inputs"]
            or doc.get("check_properties") is not True or not isinstance(doc.get("cases"), list)
            or not doc["cases"] or any(not isinstance(c, dict) or c.get("purpose") != "strict_probe"
                                      or "requirement" in c for c in doc["cases"])):
        raise ValueError("--pbt-plan requires strict probes with matching model and observation digests")
    return doc


def diagnose(args, plan):
    added = check_projection(args.obs, args.audit_obs) if args.audit_obs else []
    sampled = load_pbt(args.pbt_plan, plan) if args.pbt_plan else None
    args.out.mkdir()
    plan["check_properties"] = True
    report = dict(schema="xiryu-diagnosis/v1", plan="plan.json", variants=[], checks={},
                  scope="Driven paths only. Review suggestions against independent requirements.")
    report["additional_observations"] = added
    stages = []

    def check(stage, doc, obs, suffix=""):
        path = write(args.out / (stage+suffix+".json" if stage != "requirements" else "plan.json"), doc)
        ref = drive(args, args.cmd, path, obs)
        record = dict(plan=path.name, cases=len(doc["cases"]), **evidence(ref))
        if suffix:
            record["projection"] = obs.name
        report["checks"][stage+suffix] = record
        if ref["status"] != "CONFORMS":
            if record.get("reason") == "GUARD_FALSE" and all(
                    op.get("outcome") == "applied" for op in ref["violation"]["log"] if op["op"] == "step"):
                record["review"] = "Check the model bound or implementation guard before accepting this path."
                record["proposed_requirement"] = "capability review_path: " + " -> ".join(record["actions"])
            return ref["exit_code"]
        stages.append((stage, path, obs, ref))
        return 0

    code = check("requirements", plan, args.obs)
    if not code and args.extend:
        cases, truncated = extensions(plan, args.extend, args.depth, args.budget)
        report["exploration"] = dict(actions=args.extend, depth=args.depth, truncated=truncated,
                                     generated=len(cases))
        if cases:
            code = check("explore", dict(plan, cases=cases), args.obs)
    if not code and sampled:
        code = check("pbt", sampled, args.obs)
    if not code and (args.audit_obs or args.suggest_obs):
        projections = suggest_projections(args.obs, args.out) if args.suggest_obs else [args.audit_obs]
        for index, obs in enumerate(projections, 1):
            suffix = ""
            if args.suggest_obs:
                fields = check_projection(args.obs, obs)
                added.extend(fields)
                suffix = f"-{index}"
                report.setdefault("observation_candidates", {})[obs.name] = fields
            # Replay exactly the same requests. Only the projection digest changes.
            digest = plans.tp.digest(plans.runner._read_input(obs))
            for stage, source in (("observation", plan), ("pbt_observation", sampled)):
                if source:
                    audit = dict(source, inputs=dict(source["inputs"], obs=digest))
                    code = check(stage, audit, obs, suffix)
                    if code:
                        return report, code
    if code:
        return report, code
    for idx, (name, cmd) in enumerate(args.variant, 1):
        record = dict(name=name, attempts=[])
        report["variants"].append(record)
        for stage, path, obs, ref in stages:
            attempt = review(args, idx, cmd, ref, drive(args, cmd, path, obs), obs, stage, path)
            if args.suggest_obs and obs != args.obs:
                attempt["projection"] = obs.name
                if attempt["finding"] == "OBSERVATION_GAP":
                    field, = report["observation_candidates"][obs.name]
                    attempt["proposal"] = dict(observation=obs.name, mapping={field: "$." + field})
            record["attempts"].append(attempt)
            if attempt["finding"] != "SURVIVED":
                break
        record["finding"] = attempt["finding"]
    report["detected"] = sum(v["finding"] == "DETECTED" for v in report["variants"])
    incomplete = (report["detected"] != len(args.variant)
                  or report.get("exploration", {}).get("truncated"))
    return report, 3 if incomplete else 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--domain", required=True)
    p.add_argument("--req", type=Path, required=True)
    p.add_argument("--cmd", required=True, help="original disposable stdio driver")
    p.add_argument("--variant", nargs=2, action="append", default=[], metavar=("NAME","COMMAND"))
    p.add_argument("--boundaries", metavar="ACTION", help="include model-derived boundaries in the initial plan")
    p.add_argument("--extend", action="append", default=[], metavar="ACTION")
    p.add_argument("--depth", type=int, default=1, help="maximum suffix length")
    p.add_argument("--budget", type=int, default=100, help="maximum extra cases")
    p.add_argument("--pbt-plan", type=Path, help="recheck a matching sampled or reduced PBT plan on survivors")
    audit = p.add_mutually_exclusive_group()
    audit.add_argument("--suggest-obs", action="store_true",
                       help="try hidden variables with matching ignored $.name paths individually")
    audit.add_argument("--audit-obs", type=Path, help="second projection for survivors")
    p.add_argument("--timeout", type=int, default=30, help="driver timeout in seconds")
    p.add_argument("--out", type=Path, required=True, help="new directory")
    p.add_argument("spec", type=Path)
    p.add_argument("obs", type=Path)
    args = p.parse_args()
    if not 1 <= args.depth <= plans.cf.MAX_DEPTH or not 1 <= args.budget <= plans.cf.MAX_EPISODES:
        p.error("depth or budget outside plan limits")
    if not 1 <= args.timeout <= 3600:
        p.error("timeout outside 1..3600 seconds")
    if len(set(args.extend)) != len(args.extend):
        p.error("duplicate extension action")
    if len({n for n, _ in args.variant}) != len(args.variant):
        p.error("duplicate variant name")
    report, code = diagnose(args, plans.generate(args))
    report["exit_code"] = code
    write(args.out/"report.json", report)
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError, plans.runner.XiryuError) as e:
        print(f"dsfl_diagnose: {e}", file=sys.stderr)
        sys.exit(2)
