"""Append brief comparisons only for runs with matching baseline inputs."""
from collections import Counter
import json

from implementation_mutations import sha


def identity(args):
    basis = dict(inputs={k: sha(getattr(args, k).read_bytes()) for k in ("source", "driver", "spec", "obs", "req")},
                 function=args.function, watch=args.watch_sequence, python=args.probe_python,
                 plan=sha((args.propose/"combined.json").read_bytes()))

    if getattr(args, "unit_gaps", False):
        basis["unit_gaps"] = True
    if getattr(args, "verify_target", False):
        basis["verify_target"] = True
    if getattr(args, "max_rounds", None):
        basis["max_rounds"] = args.max_rounds
    if args.unit:
        basis["unit"] = sha((args.project/args.unit).read_bytes())
    return basis


def record(args, result):
    result["basis"] = identity(args)
    history = []
    prior = {}
    if args.previous:
        prior = json.loads((args.previous/"report.json").read_bytes())
        if not isinstance(prior, dict) or prior.get("basis") != result["basis"] or not prior.get("history"):
            raise ValueError("previous review missing or different baseline inputs")
        history = prior["history"]
        if not isinstance(history, list) or any(not isinstance(r, dict) or r.get("round") != i
                                                for i, r in enumerate(history, 1)):
            raise ValueError("invalid previous history")
    alt = result["alternative"]
    row = dict(round=len(history)+1, status=alt["status"], structure=alt.get("structure"),
               preservation=alt["preservation"]["status"], reason=alt.get("reason"),
               candidate={p.name: sha(p.read_bytes()) for p in (args.propose/"alternative").iterdir()
                          if p.name in ("model.dsl", "obs.toml", "required.txt")})
    if args.candidate_driver and args.candidate_driver.is_file():
        row["candidate_driver"] = sha(args.candidate_driver.read_bytes())
    if "driver_check" in alt:
        row["driver_check"] = alt["driver_check"]["status"]
    if "sources" in alt:
        row["sources_sha256"] = sha(json.dumps(alt["sources"], sort_keys=True).encode())
    req = args.propose/"alternative/required.txt"
    if req.exists():
        row["requirements"] = sorted({line.strip() for line in req.read_text(encoding="utf-8").splitlines()
                                      if line.strip() and not line.lstrip().startswith("#")})
        last = next((r for r in reversed(history) if r.get("status") == "review"), None)
        if last:
            row["removed_requirements"] = sorted(set(last["requirements"])-set(row["requirements"]))
    if "priorities" in result:
        row["unresolved"] = result["priorities"]
        if history and "unresolved" in history[-1]:
            previous = {e["id"] for e in history[-1]["unresolved"]}
            row["recurring"] = sorted(previous & {e["id"] for e in row["unresolved"]})
    mutations = result.get("mutations", {})
    if "alternative" in mutations.get("detected", {}):
        row.update(detected=mutations["detected"]["alternative"], comparable=mutations["comparable"],
                   excluded=mutations["excluded"], edits={r["id"]: r["sha256"] for r in mutations["variants"]})
        previous = next((r for r in reversed(history) if "detected" in r), None)
        if previous:
            if previous["edits"] != row["edits"]:
                raise ValueError("previous review used different mutations")
            shared = set(previous["comparable"]) & set(row["comparable"])
            before, after = set(previous["detected"]), set(row["detected"])
            row["delta"] = dict(previous=previous["round"], comparable=sorted(shared),
                                added=sorted((after-before) & shared), lost=sorted((before-after) & shared),
                                unresolved=sorted(row["edits"].keys()-shared))
    if args.max_rounds and len(history) >= args.max_rounds:
        raise ValueError("review budget already exhausted")
    previous_reference = retention(args, result, prior, row)
    result["history"] = history + [row]
    return previous_reference


def missing_cases(before, after):
    """An ID is only a label. How often a case occurs, its reset, order and obligations count."""
    def key(case):
        return json.dumps({k: v for k, v in case.items() if k != "id"}, sort_keys=True)

    remaining = Counter(map(key, after))
    missing = []
    for case in before:
        if remaining[key(case)]:
            remaining[key(case)] -= 1
        else:
            missing.append(case)
    return missing


def retention(args, result, prior, row):
    """Keep the last non-regressing reference across held or unscored attempts."""
    baseline = json.loads((args.propose/"plan.json").read_bytes())["cases"]
    reference = prior.get("retention", {}).get("reference")
    if reference is None:
        # Older reports did not persist a reference. Only the last plan is available.
        last = prior.get("history", [{}])[-1]
        if last.get("status") == "review":
            cases = json.loads((args.previous/"alternative/plan.json").read_bytes())["cases"]
            reference = dict(round=last["round"], cases=cases, requirements=last["requirements"],
                             detected=last.get("detected", []))
        else:
            reference = dict(round=0, cases=baseline, requirements=[], detected=[])
    ready = row["status"] == "review"
    cases = json.loads((args.propose/"alternative/plan.json").read_bytes())["cases"] if ready else []
    required = reference["cases"] + missing_cases(baseline, reference["cases"])
    lost_cases = missing_cases(required, cases) if ready else []
    removed = sorted(set(reference["requirements"]) - set(row.get("requirements", []))) if ready else []
    # A previous kill that is now excluded is not a survival or a successful retention.
    mutations = result.get("mutations", {})
    expected = set(reference["detected"])
    expected.update(r["id"] for r in mutations.get("variants", [])
                    if r.get("baseline", {}).get("outcome") == "killed")
    reference = dict(reference, detected=sorted(expected))
    shared = set(row.get("comparable", []))
    lost = sorted((expected & shared) - set(row.get("detected", [])))
    unchecked = sorted(expected - shared)
    hold = not ready or lost_cases or removed or lost or unchecked
    status = "hold" if hold else "review"
    row["retention"] = status
    result["retention"] = dict(status=status, compared_to=reference["round"], evaluated=ready,
                               lost_cases=lost_cases, removed_requirements=removed,
                               lost=lost, unchecked=unchecked, reference=reference)
    if not hold:
        result["retention"]["reference"] = dict(round=row["round"], cases=cases,
                                                 requirements=row["requirements"], detected=row.get("detected", []))
    return reference
