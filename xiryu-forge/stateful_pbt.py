"""Replay artifacts for seeded, stateful conformance. Verdicts belong to the driver."""
import json
from pathlib import Path
import tempfile
import tomllib

import runner
import test_plan


def self_contained(schema, source, spec):
    """Skip reuse if the root files might refer to additional model inputs."""
    if schema.keywords.get("include", "include") in spec:
        return False
    try:
        return "extends" not in tomllib.loads(source).get("domain", {})
    except tomllib.TOMLDecodeError:
        return False


def share_observations(rows, pool):
    """Share identical, finished rows across episodes. Never skip an observation."""
    for i, row in enumerate(rows):
        key = (row.get("action"), row.get("outcome"), row.get("certainly_enabled"),
               row["candidates"], tuple(row["state"].items()))
        if key in pool and pool[key] == row:
            rows[i] = pool[key]
        elif len(pool) < 1024:
            pool[key] = row


def encode(doc):
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n"


def prepare(directory, json_out):
    if json_out not in (None, "-") and Path(json_out).resolve().parent == directory.resolve():
        raise runner.XiryuError("write --json-out outside the --pbt directory (report.json is provided)")
    try:
        directory.mkdir()
    except OSError as exc:
        raise runner.XiryuError(f"--pbt needs a new directory: {exc}") from exc


def _write(path, doc):
    path.write_bytes(encode(doc).encode("utf-8"))


def _write_report_file(path, report):
    # Stream the large nested plan and observations without a second full copy.
    with path.open("w", encoding="utf-8", newline="\n") as out:
        json.dump(report, out, ensure_ascii=False, separators=(",", ":"))
        out.write("\n")


def _shrink(directory, report, replay, budget, reference):
    plan = report["plan"]["document"]
    v = report["violation"]
    case = plan["cases"][v["episode"]]
    original = dict(plan, cases=[case])
    _write(directory / "failure.json", original)
    info = dict(status="disabled", runs=0, original_steps=len(case["steps"]))
    if budget == 0:
        return info
    expected = test_plan.failure_key(report)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "trial.json"

        def reproduces(steps):
            _write(path, dict(plan, cases=[dict(case, steps=steps)]))
            info["runs"] += 1
            result = replay(path)
            return (result["status"] == "CONFORMANCE_VIOLATED"
                    and result["violation"]["episode"] == 0
                    and result["violation"]["step"] == len(steps)
                    and test_plan.failure_key(result) == expected)

        try:
            steps, _, reason = test_plan.reduce_steps(case["steps"], budget, reproduces)
            if steps is not None:
                regression = dict(plan, cases=[dict(case, steps=steps)])
                if reference is not None:
                    _write(path, regression)
                    if reference(path)["status"] != "CONFORMS":
                        info.update(status="reference_failed", stop=reason)
                        return info
        except runner.XiryuError:
            # Preserve the original verdict on disk. The failed replay still exits 2.
            info["status"] = "replay_error"
            report["pbt"]["shrink"] = info
            _write_report_file(directory / "report.json", report)
            raise
    info.update(status="unconfirmed" if steps is None else "reproduced", stop=reason)
    if steps is not None:
        _write(directory / "regression.json", regression)
        info.update(steps=len(steps))
    return info


def assess_mutant(directory, report, replay, reference):
    """A detection requires a clean original and a matching full-plan rerun."""
    path = directory / "plan.json"
    baseline = reference(path)
    _write_report_file(directory / "reference.json", baseline)
    if baseline["status"] != "CONFORMS":
        raise runner.XiryuError("original failed the sampled plan; see reference.json (no mutation verdict)")
    action = report["settings"].get("mutation_action")
    attempts = report["coverage"]["actions"][action]["attempted"] if action else None
    result = dict(status="inconclusive", action=action, attempts=attempts, reference="CONFORMS")
    if report["status"] == "CONFORMS":
        result["status"] = "not_attempted" if attempts == 0 else "survived"
    elif report["status"] == "CONFORMANCE_VIOLATED":
        v = report["violation"]
        if v["episode"] is None or v["reason_code"] == "IMPLEMENTATION_ERROR":
            return result
        if attempts == 0:
            result["status"] = "not_attempted"
            return result
        second = replay(path)
        _write_report_file(directory / "confirmation.json", second)
        if (second["status"] == "CONFORMANCE_VIOLATED"
                and second["violation"]["episode"] == v["episode"]
                and second["violation"]["step"] == v["step"]
                and test_plan.failure_key(second) == test_plan.failure_key(report)):
            result["status"] = "detected"
        else:
            result["status"] = "unconfirmed"
    return result


def save(directory, spec, obs, report, replay, budget, reference=None):
    """The full plan retains the coverage gate. An isolated counterexample tests only the failure."""
    plan = report["plan"]["document"]
    suite = dict(domain=plan["domain"], spec=str(spec.absolute()), obs=str(obs.absolute()),
                 plan="plan.json", whole_plan=True, check_properties=True)
    _write(directory / "plan.json", plan)
    _write(directory / "suite.json", dict(suite, require_action_coverage=report["settings"]["require_action_coverage"]))
    info = dict(directory=str(directory), properties=report["plan"]["properties"],
                shrink_budget=budget, shrink=dict(status="not_applicable", runs=0))
    report["pbt"] = info
    if reference is not None:
        info["mutation"] = assess_mutant(directory, report, replay, reference)
    if (report["status"] == "CONFORMANCE_VIOLATED" and report["violation"]["episode"] is not None
            and (reference is None or info["mutation"]["status"] == "detected")):
        info["shrink"] = _shrink(directory, report, replay, budget, reference)
        if info["shrink"]["status"] == "reproduced":
            _write(directory / "regression-suite.json", dict(suite, plan="regression.json"))
    _write_report_file(directory / "report.json", report)
