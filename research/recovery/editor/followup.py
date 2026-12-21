"""Post-evaluation review. Never feed these selected probes back into the blind score."""
from collections import Counter
import json
from pathlib import Path
import tempfile

from experiment import EDITS, revision
from replay import DRIVER, HERE, check, variant_command

DOMAIN = ("--domain", "protocol")
OBS = "fixture/obs.toml"
BASE = "requirement.dsl"
NEW = "strengthened.dsl"


def weaken(model, report):
    check(1, "[meta] Summary:", "meta", *DOMAIN, "--strict", "--verify-mutants-tv",
          "--obs", OBS, "--json-out", report, model)
    data = json.loads(report.read_text())
    counts = Counter(row["status"] for row in data["weakening_mutants"])
    paths = [m["input_sequence"] for m in data["survivor_observations"]["mutants"]
             if m["status"] == "DISTINGUISHED"]
    print(model, counts, paths)
    return counts, paths


def analyze(plan, spec, folder):
    report = check(0, "CONFORMS", "conformance", *DOMAIN, spec, OBS, "--plan", plan,
                   "--cmd", DRIVER, "--check-properties", "--json")
    folder.mkdir()
    run = folder/"run.json"
    run.write_text(report)
    check(0, "xiryu-plan-guidance/v1", "test", "plan", "guide", *DOMAIN, "--max-steps", "64",
          "--report", run, "--analysis-out", folder/"analysis", plan, spec, OBS)
    analysis = json.loads((folder/"analysis/analysis.json").read_text())
    print(plan.name, analysis["metrics"], "rejections", len(analysis["rejected_pairs"]))
    return analysis


def review(tmp):
    bindings = ["Editor.start=job_start", "Editor.cancel=job_cancel", "Editor.update=dict_update",
                "Editor.finish=job_finish_and_ui_show"]
    source = check(3, "xiryu-source-review/v1", "test", "source", *DOMAIN, "--structure",
                   "--source", "editor.py", "--driver", "driver.py",
                   *(a for b in bindings for a in ("--operation", b)), BASE, OBS)
    finish = next(op for op in json.loads(source)["operations"] if op["symbol"] == "Editor.finish")
    assert json.loads(source)["structure"]["result"] == "FAIL"
    assert any(signal["kind"] == "call" and 31 in signal["lines"] for signal in finish["signals"])
    base = HERE/"pair.json"
    first = analyze(base, BASE, tmp/"first")
    assert first["metrics"] == dict(states=[4, 6], transitions=[3, 5], ordered_pairs=[2, 4])
    assert any(g["target"].get("name") == "job_cancel" for g in first["gaps"])

    old, witnesses = weaken(BASE, tmp/"before.json")
    new, remaining = weaken(NEW, tmp/"after.json")
    assert old == {"CAUGHT": 3, "SURVIVED": 3, "INCONCLUSIVE": 2}
    assert new == {"CAUGHT": 6, "SURVIVED": 1, "INCONCLUSIVE": 1}
    assert remaining == [["job_start", "dict_update", "dict_update"]]
    check(0, "VERIFIED", "check", *DOMAIN, NEW)
    check(0, "MATCH", "diff", *DOMAIN, BASE, NEW)
    check(0, "SATISFIED", "capability", *DOMAIN, NEW, "--capability",
          "job_start -> job_finish_and_ui_show")

    # Keep both original cases. Add distinct model paths, including rejected actions.
    plan = json.loads(base.read_text())
    paths = {tuple(step["action"] for step in c["steps"]) for c in plan["cases"]}
    for path in [g["path_hint"] for g in first["gaps"]] + witnesses:
        if tuple(path) not in paths:
            paths.add(tuple(path))
            plan["cases"].append(dict(id=f"extra{len(paths)}", purpose="strict_probe",
                                      steps=[dict(action=a) for a in path]))
    extended = tmp/"extended.json"
    extended.write_text(json.dumps(plan))
    assert plan == json.loads((HERE/"extended.json").read_text())
    final = analyze(extended, NEW, tmp/"final")
    full = analyze(HERE/"fixture/plan.json", "fixture/model.dsl", tmp/"full")
    assert [len(a["rejected_pairs"]) for a in (first, final, full)] == [1, 3, 19]
    assert final["metrics"] == full["metrics"] == dict(states=[6, 6], transitions=[5, 5], ordered_pairs=[4, 4])
    # Match a known surviving implementation edit, without changing the D1 cohort.
    (tmp/"editor.py").write_text(revision(EDITS["M8"]))
    for plan_path, spec, code, reason in [(base, BASE, 0, "CONFORMS"),
                                          (base, NEW, 0, "CONFORMS"),
                                          (extended, BASE, 1, "GUARD_FALSE"),
                                          (extended, NEW, 1, "GUARD_FALSE"),
                                          (HERE/"fixture/plan.json", "fixture/model.dsl", 1, "GUARD_FALSE")]:
        out = check(code, reason, "conformance", *DOMAIN, spec, OBS, "--plan", plan_path,
                    "--cmd", variant_command(tmp))
        if code:
            assert "step 3 (`dict_update` applied)" in out
    check(0, "CONFORMS", "conformance", *DOMAIN, NEW, OBS, "--plan", extended, "--cmd", DRIVER)
    print("M8 implementation: pair missed, extended and composed plans detected, restored CONFORMS")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("evidence checks require Python assertions; disable -O")
    with tempfile.TemporaryDirectory() as directory:
        review(Path(directory))
