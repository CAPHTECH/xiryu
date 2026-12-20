"""Append brief comparisons only for runs with matching baseline inputs."""
import json

from implementation_mutations import sha


def identity(args):
    basis = dict(inputs={k: sha(getattr(args, k).read_bytes()) for k in ("source", "driver", "spec", "obs", "req")},
                 function=args.function, watch=args.watch_sequence, python=args.probe_python,
                 plan=sha((args.propose/"combined.json").read_bytes()))

    if args.unit:
        basis["unit"] = sha((args.project/args.unit).read_bytes())
    return basis


def record(args, result):
    result["basis"] = identity(args)
    history = []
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
    result["history"] = history + [row]
