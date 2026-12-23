"""Compare isolated source mutations and recheck temporary requirement candidates."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib

import implementation_mutations as mutations
import native


def options(args, **changes):
    return argparse.Namespace(**{**vars(args), **changes})


def history(doc):
    """What a failing case showed: requests, answers, observed values and the reason. Hidden values come from the model."""
    violation = doc["violation"]
    hidden = set(doc["plan"]["hidden"])
    rows = doc["plan"]["results"][violation["episode"]]["observations"]
    # A refused transition can stop before its observation is added to the rows.
    events = []
    for i, request in enumerate(violation["log"]):
        state = rows[i]["state"] if i < len(rows) else violation["observed"]
        visible = {k: v for k, v in state.items() if k not in hidden} if state is not None else None
        events.append((request["op"], request.get("action"), request.get("outcome"), visible))
    return native.digest(json.dumps([events, violation["reason_code"]], sort_keys=True, separators=(",", ":")))


def diagnose(args, out, variants, probes, suggest):
    """The report of `test diagnose` on the surviving edits."""
    more = ["--boundaries", args.boundaries] if args.boundaries else []
    for name, cmd in variants:
        more.extend(["--variant", name, cmd])
    proc = subprocess.run([native.CLI, "test", "diagnose", "--domain", args.domain, "--req", args.req, "--cmd", args.cmd,
                           "--pbt-plan", probes, "--timeout", str(args.timeout), "--out", out, *more,
                           *(["--suggest-obs"] if suggest else []), args.spec, args.obs], capture_output=True)
    if proc.returncode not in (0, 3):
        raise ValueError(proc.stderr.decode(errors="replace").strip() or "original failed diagnostic probes")
    report = json.loads(proc.stdout)
    if not report["variants"]:
        # The original did not finish the probes, so no edit was compared with it.
        raise ValueError("original failed diagnostic probes")
    return report


def elapsed(start):
    return round(1000 * (time.monotonic() - start), 2)


def unit(args, root, edit=None):
    script = mutations.local_path(root, args.unit)
    argv = mutations.instrument([sys.executable, "-B", str(script)], root, args, edit)
    return mutations.checked(argv, lambda: unit_result(args, root, argv))


def unit_result(args, root, argv):
    """An ordinary process error is never evidence of an assertion failure."""
    proc = subprocess.run(argv, cwd=root, capture_output=True, timeout=args.timeout)
    data = json.loads(proc.stdout)
    if proc.returncode == 0 and data == {"status": "pass"}:
        return dict(outcome="survived")
    if (proc.returncode == 1 and isinstance(data, dict) and data.get("status") == "failed"
            and isinstance(data.get("test"), str) and data["test"].strip()):
        return dict(outcome="killed", test=data["test"])
    raise ValueError("unit command must report pass/0 or a named failed assertion/1")


def probe(args, cmd, path):
    if not getattr(args, "verify_target", False):
        return probe_result(args, cmd, path)
    if getattr(args, "bin", None):
        digest, exe, src, expected = args.executables[cmd]
        def check():
            if mutations.sha(exe.read_bytes()) != digest or mutations.sha(src.read_bytes()) != expected:
                raise ValueError("changed binary or source")
        check()
        result = probe_result(args, cmd, path)
        check()
        return dict(result, executed_binary_sha256=digest)
    return mutations.checked(shlex.split(cmd), lambda: probe_result(args, cmd, path))


def probe_result(args, cmd, path):
    doc = native.drive(args, cmd, path, args.obs)
    if doc["status"] == "CONFORMS":
        return dict(outcome="survived")
    violation = doc.get("violation") or {}
    if (doc["status"] != "CONFORMANCE_VIOLATED" or violation.get("episode") is None
            or violation["reason_code"] == "IMPLEMENTATION_ERROR"):
        return dict(outcome="unresolved", **native.evidence(doc))
    key = json.dumps(native.failure(doc), sort_keys=True).encode()
    return dict(outcome="killed", history=history(doc), failure=mutations.sha(key),
                **native.evidence(doc))


def measure(call):
    start = time.monotonic()
    try:
        row = call()
        repeat = row["outcome"] == "killed" or "loaded_sha256" in row or "executed_binary_sha256" in row
        if repeat and call() != row:
            row = dict(outcome="unconfirmed")
    except subprocess.TimeoutExpired:
        row = dict(outcome="timeout")
    except (ValueError, OSError) as exc:
        row = dict(outcome="error", detail=str(exc))
    return dict(row, elapsed_ms=elapsed(start))


def score(rows, methods):
    valid = {r["id"] for r in rows if all(r.get(m, {}).get("outcome") in ("killed", "survived")
                                          for m in methods)}
    kills = {m: {r["id"] for r in rows if r["id"] in valid and r[m]["outcome"] == "killed"}
             for m in methods}
    combined = set.union(*(ids for method, ids in kills.items() if method != "selected"))
    kills["combined"] = combined
    kills["fixed_pbt"] = kills["fixed"] | kills["pbt"]
    if "unit" in kills:
        kills["unit_fixed"] = kills["unit"] | kills["fixed"]
        kills["unit_pbt"] = kills["unit"] | kills["pbt"]
    return dict(comparable=sorted(valid), excluded=sorted({r["id"] for r in rows} - valid),
                detected={k: sorted(v) for k, v in kills.items()},
                scores={k: len(v)/len(valid) if valid else None for k, v in kills.items()},
                gain_over_unit=len(combined-kills["unit"])/len(valid) if valid and "unit" in kills else None,
                gain_over_fixed=len(kills["pbt"]-kills["fixed"])/len(valid) if valid else None,
                additional_to_unit=sorted(combined-kills["unit"]) if "unit" in kills else None,
                additional_to_fixed=sorted(kills["pbt"]-kills["fixed"]))


def generate_sample(args):
    dest = args.out/"sample"
    proc = subprocess.run([native.CLI, "conformance", "--domain", args.domain, args.spec, args.obs,
                           "--cmd", args.cmd, "--pbt", dest, "--pbt-strategy", "coverage",
                           "--episodes", str(args.episodes), "--depth", str(args.depth),
                           "--seed", str(args.seed), "--timeout", str(args.timeout), "--json"],
                          capture_output=True)
    if proc.returncode or json.loads(proc.stdout)["status"] != "CONFORMS":
        raise ValueError("original failed PBT generation; check inputs and sample/report.json")
    return dest/"plan.json"


def checked_plan(args):
    plan = native.generate(args)
    plan["check_properties"] = True
    path = native.write(args.out/"plan.json", plan)
    if native.drive(args, args.cmd, path, args.obs)["status"] != "CONFORMS":
        raise ValueError("original failed fixed plan")
    return path


def proposals(folder, report):
    for variant in report["variants"]:
        attempt = variant["attempts"][-1]
        proposal = attempt.get("proposal", {})
        if "requirements" in proposal:
            yield variant["name"], dict(req=folder/proposal["requirements"])
        elif "observation" in proposal:
            yield variant["name"], dict(obs=folder/proposal["observation"])
        elif variant["finding"] == "MISSING_PATH" and attempt.get("reason") == "GUARD_FALSE":
            yield variant["name"], dict(boundaries=attempt["actions"][-1])


def assess(known, results):
    after = {n for n, result in results.items() if result["outcome"] == "killed"}
    unresolved = [n for n, r in results.items() if r["outcome"] not in ("killed", "survived")]
    lost = known - after - set(unresolved)
    status = "unresolved" if unresolved else "improved" if after > known else "no_gain"
    return dict(results=results, added=sorted(after-known), lost=sorted(lost),
                unresolved=unresolved, status=status)


def reevaluate(args, commands, sample, scores):
    """Only strictly increasing detection sets can seed the next review round."""
    valid = scores["comparable"]
    known = set(scores["detected"]["fixed"])
    current = args
    rounds = []
    for i in range(1, args.rounds+1):
        survivors = [(name, commands[name]) for name in valid if name not in known]
        if not survivors:
            break
        start = time.monotonic()
        folder = args.out/f"round-{i}"
        folder.mkdir()
        # Replay identical actions with the current trial projection.
        rebound = dict(sample, inputs=dict(sample["inputs"], obs=native.digest(native.read(current.obs))))
        probes = native.write(folder/"probes.json", rebound)
        suggest = args.suggest_obs
        if suggest:
            obs = tomllib.loads(current.obs.read_text(encoding="utf-8-sig"))
            suggest = any("$."+k in obs.get("ignore", []) for k in obs.get("hidden", []))
        row = dict(directory=folder.name, candidates=[], before=sorted(known))
        rounds.append(row)
        try:
            report = diagnose(current, folder/"diagnosis", survivors, probes, suggest)
            row["findings"] = {v["name"]: v["finding"] for v in report["variants"]}
            seen = set()
            for name, change in proposals(folder/"diagnosis", report):
                key, value = next(iter(change.items()))
                identity = key, value.read_bytes() if isinstance(value, Path) else value
                if identity in seen:
                    continue
                seen.add(identity)
                trial = folder/f"candidate-{len(seen)}"
                trial.mkdir()
                candidate = options(current, out=trial, **change)
                entry = dict(from_variant=name, directory=trial.name, change=key,
                             value=str(value.relative_to(args.out)) if isinstance(value, Path) else value)
                row["candidates"].append(entry)
                try:
                    path = checked_plan(candidate)
                except (SystemExit, ValueError):
                    entry["status"] = "invalid"
                    continue
                results = {n: measure(lambda: probe(candidate, commands[n], path)) for n in valid}
                entry.update(assess(known, results))
                if entry["status"] == "improved":
                    after = known.union(entry["added"])
                    known, current = after, candidate
                    break
        except ValueError as exc:
            row["error"] = str(exc)
        row.update(after=sorted(known), elapsed_ms=elapsed(start))
        if row["after"] == row["before"]:
            break

    def artifact(path):
        return str(path.relative_to(args.out)) if path.is_relative_to(args.out) else None

    selection = dict(plan=artifact(current.out/"plan.json"), requirements=artifact(current.req),
                     observation=artifact(current.obs), boundaries=current.boundaries)
    return dict(rounds=rounds, selection=selection, detected=sorted(known),
                added=sorted(known-set(scores["detected"]["fixed"])),
                score=len(known)/len(valid) if valid else None)


def execute(args, tmp, rows, checks):
    commands = {}
    for row in rows:
        root = tmp/row["id"]
        build = time.monotonic()
        try:
            argv = mutations.prepare(args, root, row)
            cmd = shlex.join(mutations.instrument(argv, root, args, row))
        except (SyntaxError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            row["build"] = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "invalid"
            continue
        finally:
            row["prepare_ms"] = elapsed(build)
        commands[row["id"]] = cmd
        row["build"] = "ok"
        if args.bin:
            row["binary_sha256"] = mutations.sha(Path(argv[0]).read_bytes())
        if args.unit:
            row["unit"] = measure(lambda: unit(args, root, row))
        for kind, (context, path) in checks.items():
            row[kind] = measure(lambda: probe(context, cmd, path))
    return commands


def partition(rows, lines):
    if not lines:
        return rows, []
    held = [r for r in rows if r["line"] in lines]
    train = [r for r in rows if r["line"] not in lines]
    if not train or {r["line"] for r in held} != set(lines):
        raise ValueError("reserve supported lines within --limit and leave at least one development edit")
    if {r["sha256"] for r in train} & {r["sha256"] for r in held}:
        raise ValueError("same mutated source in both groups")
    return train, held


def paired(rows, with_unit):
    methods = ["fixed", "pbt", "selected"] + (["unit"] if with_unit else [])
    result = score(rows, methods)
    detected = result["detected"]
    before, after = set(detected["fixed"]), set(detected["selected"])
    n = len(result["comparable"])
    result.update(added=sorted(after-before), lost=sorted(before-after),
                  net_gain=(len(after)-len(before))/n if n else None)
    if with_unit:
        unit_ids = set(detected["unit"])
        detected["unit_selected"] = sorted(unit_ids | after)
        result["scores"]["unit_selected"] = len(unit_ids | after)/n if n else None
        result["selected_additional_to_unit"] = sorted(after-unit_ids)
        result["net_gain_with_unit"] = (len(after-unit_ids)-len(before-unit_ids))/n if n else None
    return result


def evaluate_holdout(args, tmp, held, checks, selection):
    plan = args.out/selection["plan"]
    obs = args.out/selection["observation"] if selection["observation"] else args.obs
    context = options(args, obs=obs)
    if native.drive(context, args.cmd, plan, obs)["status"] != "CONFORMS":
        raise ValueError("original failed selected plan replay")
    # Persist the decision before preparing any held-out copy. No feedback to reevaluate.
    files = dict(original_plan=checks["fixed"][1], pbt=checks["pbt"][1], selected_plan=plan,
                 original_obs=args.obs, selected_obs=obs, spec=args.spec, original_req=args.req,
                 selected_req=args.out/selection["requirements"] if selection["requirements"] else args.req)
    frozen = {key: mutations.sha(path.read_bytes()) for key, path in files.items()}
    decision = dict(selection=selection, sha256=frozen, lines=sorted(set(args.holdout_lines)),
                    edits={r["id"]: r["sha256"] for r in held})
    native.write(args.out/"selection.json", decision)
    execute(args, tmp, held, dict(checks, selected=(context, plan)))
    if any(mutations.sha(path.read_bytes()) != frozen[key] for key, path in files.items()):
        raise ValueError("evaluation inputs changed during holdout")
    return dict(frozen=decision, variants=held, **paired(held, bool(args.unit)))


def run(args, tmp):
    start = time.monotonic()
    source = mutations.local_path(args.project, args.source)
    args.original = mutations.sha(source.read_bytes())
    rows, truncated = mutations.manifest(source, args.function, args.limit)
    rows, held = partition(rows, args.holdout_lines)
    args.out.mkdir()
    original = tmp/"original"
    base = mutations.prepare(args, original)
    args.executables = {}
    args.cmd = shlex.join(mutations.instrument(base, original, args, None))
    base_binary = mutations.sha(Path(base[0]).read_bytes()) if args.bin else None
    if args.unit and unit(args, original)["outcome"] != "survived":
        raise ValueError("original failed unit tests")
    try:
        fixed = checked_plan(args)
    except SystemExit as exc:
        raise ValueError("cannot generate the initial requirement plan") from exc
    pbt = generate_sample(args)
    sample = json.loads(pbt.read_bytes())
    if native.drive(args, args.cmd, pbt, args.obs)["status"] != "CONFORMS":
        raise ValueError("original failed PBT replay")
    checks = {"fixed": (args, fixed), "pbt": (args, pbt)}
    def control(root, cmd):
        for _, path in checks.values():
            if probe(args, cmd, path)["outcome"] != "survived":
                raise ValueError("control failed replay")
        if args.unit and unit(args, root)["outcome"] != "survived":
            raise ValueError("control failed unit tests")

    if args.verify_target:
        control(original, args.cmd)
    commands = execute(args, tmp, rows, checks)
    scores = score(rows, ["fixed", "pbt"] + (["unit"] if args.unit else []))
    review = reevaluate(args, commands, sample, scores)
    extra = {}
    complete = True
    if held:
        evaluation = evaluate_holdout(args, tmp, held, checks, review["selection"])
        extra["holdout"] = evaluation
        complete = not evaluation["excluded"] and evaluation["detected"]["fixed"] == evaluation["comparable"]
    if args.verify_target:
        restored = tmp/"restored"
        argv = mutations.prepare(args, restored)
        control(restored, shlex.join(mutations.instrument(argv, restored, args, None)))
        extra["target_controls"] = dict(before=args.original, restored=args.original, status="passed")
    if mutations.sha(source.read_bytes()) != args.original:
        raise ValueError("source changed during run")
    return dict(schema="xiryu-mutation/v1", original_binary=base_binary,
                limits=dict(mutations=args.limit, rounds=args.rounds, timeout=args.timeout,
                            build_timeout=args.build_timeout), source=str(args.source), original=args.original,
                function=args.function, truncated=truncated, seed=args.seed, episodes=args.episodes,
                depth=args.depth, variants=rows, baseline=scores, review=review,
                **extra, elapsed_ms=elapsed(start), exit_code=0 if complete and not truncated and not scores["excluded"]
                and scores["detected"]["fixed"] == scores["comparable"] else 3)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--function", required=True)
    p.add_argument("--driver", type=Path, help="project-relative Python driver (default source)")
    p.add_argument("--verify-target", action="store_true")
    p.add_argument("--bin", help="Cargo binary name")
    p.add_argument("--unit", type=Path, help="project-relative Python test adapter")
    p.add_argument("--domain", required=True)
    p.add_argument("--req", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--holdout-lines", type=lambda value: [int(n) for n in value.split(",")],
                   help="comma-separated source lines reserved for evaluation after selection")
    p.add_argument("--suggest-obs", action="store_true")
    for name, default in (("seed", 7), ("episodes", 8), ("depth", 12), ("limit", 8),
                          ("rounds", 3), ("timeout", 30), ("build-timeout", 180)):
        p.add_argument("--"+name, type=int, default=default)
    p.add_argument("spec", type=Path)
    p.add_argument("obs", type=Path)
    args = p.parse_args()
    args.boundaries = None
    if (args.source.suffix not in (".py", ".rs") or bool(args.bin) != (args.source.suffix == ".rs")
            or (args.bin and args.driver) or args.source == args.unit):
        p.error("choose a .py source or .rs with --bin, and a separate unit adapter")
    if args.out.resolve().is_relative_to(args.project.resolve()):
        p.error("output must be outside the project")
    if args.verify_target and args.bin and args.unit:
        p.error("a separate unit adapter cannot establish the identity of a Cargo binary")
    if args.bin and (Path(args.bin).name != args.bin or args.bin in (".", "..")):
        p.error("--bin must be a Cargo binary name")
    if not (1 <= args.limit <= 100 and 0 <= args.rounds <= 10 and 1 <= args.episodes <= native.MAX_CASES
            and 1 <= args.depth <= native.MAX_DEPTH and 1 <= args.timeout <= 3600
            and 1 <= args.build_timeout <= 3600):
        p.error("invalid mutation, round, generation or time budget")
    try:
        with tempfile.TemporaryDirectory() as td:
            if Path(td).resolve().is_relative_to(args.project.resolve()):
                raise ValueError("project must not contain the temporary directory")
            report = run(args, Path(td))
        native.write(args.out/"report.json", report)
        print(json.dumps(report, indent=2))
        return report["exit_code"]
    except (ValueError, OSError, SyntaxError, subprocess.SubprocessError) as e:
        print(f"dsfl_mutate: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
