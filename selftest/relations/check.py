"""Outer workflow checks diagnostics from the real mixed conformance Plan."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE.parent), str(ROOT / "research/auto-relations"),
                str(ROOT / "research/interactions")]
from model import replay, state
from prototype import analyze
from search import CLI, search
from replay import trial


def run(before=None):
    spec = HERE / "requirements.dsl"
    for command in (["check"], ["capability", "--capability", "old_report",
                                "--capability", "current_report", "--capability", "no_measurement",
                                "--capability", "constrained", "--capability", "no_model"]):
        subprocess.run([CLI, *command, "--domain", "workflow", spec], capture_output=True,
                       check=True, timeout=45)
    path = search()["shortest"]
    cases = [("mixed", "probe", path)]
    current = trial(ROOT, path, "reject", cases, raw=True)
    if current["plan"]["results"][0]["status"] != "CONFORMANCE_VIOLATED":
        raise ValueError("expected a case-level violation")
    if before:
        old = trial(before.resolve(), path, "reject", cases, raw=True)
    else:
        old = deepcopy(current)
        old["plan"]["results"][0].update(status="INCOMPLETE", reason="UNDRIVEN_ENV")
    partial = ROOT / "research/interactions/alternatives.dsl"
    start = state("ready", measured=False, mismatch=False, counterexample=False, implied=False)
    summary = {"old_source": "historical" if before else "controlled", "actions": path}
    with TemporaryDirectory() as tmp:
        fixed = Path(tmp) / "constrained.dsl"
        fixed.write_text(partial.read_text().replace("next.case_failure -> owed",
                                                     "next.case_failure <-> owed"))
        for action, doc, model in (("old_report", old, partial), ("current_report", current, partial),
                                   ("no_measurement", {"rows": []}, fixed),
                                   ("constrained", current, fixed), ("no_model", current, None)):
            report, = analyze(doc, model)["candidates"]
            if report["names"] != ["case_failure", "global_failure"]:
                raise ValueError(report)
            logs, formal = report["logs"], report["model"]
            if formal["status"] == "VIOLATION" and formal["path"] != [*path, "report"]:
                raise ValueError(formal)
            observed = state(report["priority"], measured=logs["checked"] == 1,
                             mismatch=logs["status"] == "CONFLICT",
                             counterexample=formal["status"] == "VIOLATION",
                             implied=formal["status"] == "VERIFIED")
            replay("relations", start, [(action, observed)])
            summary[action] = [report["priority"], logs["status"], formal["status"]]
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--before", type=Path)
    print(json.dumps(run(parser.parse_args().before)))
