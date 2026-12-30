"""#486. Compare structural suggestions with the complete #473 regression suite."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CASE = Path("research/composition-change")
sys.path.insert(0, str(ROOT / "tests"))
import test_composition_change as tests


def prepare(repo, name, graph):
    for file in (CASE / "editor.py", CASE / "original.json", CASE / "reopened.json",
                 CASE / "draft.dsl", CASE / "site.dsl", Path("examples/conformance/payment/stdio_driver.py"),
                 Path("tests/test_composition_change.py")):
        (repo / file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / file, repo / file)
    draft = repo / CASE
    if name == "baseline":
        return
    if graph:
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                      "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"]):
            subprocess.run(["git", *args], cwd=repo, check=True)
    if name == "guard":
        path = draft / "original.json"
        source = path.read_text(encoding="utf8")
        line = '    "draft.reopen": {"site.state": "offline"},\n'
        assert source.count(line) == 1
        path.write_text(source.replace(line, ""), encoding="utf8")
    else:
        path = draft / "editor.py"
        source = path.read_text(encoding="utf8")
        condition = 'action == "draft_approve" and not self.approved'
        before, after = (("self.approved = True", "self.approved = False") if name == "local"
                         else (condition, f"({condition})"))
        assert source.count(before) == 1
        path.write_text(source.replace(before, after), encoding="utf8")


def impact(repo):
    start = perf_counter()
    sync = subprocess.run(["codegraphen", "sync", "."], cwd=repo, capture_output=True, text=True)
    result = subprocess.run(["codegraphen", "diff-impact", "--git-diff", "HEAD", "--json"],
                            cwd=repo, capture_output=True, text=True) if not sync.returncode else sync
    elapsed = round(1000 * (perf_counter() - start), 2)
    if result.returncode:
        return dict(analysis_ms=elapsed, error=result.stderr.strip(), exit=result.returncode)
    data = json.loads(result.stdout)
    return dict(analysis_ms=elapsed, targets=[v["label"] for v in data["targets"]],
                selected=data["minimal_test_plan"]["selected_tests"],
                uncovered=data["minimal_test_plan"]["uncovered_targets"],
                warnings=[v["obstruction_type"] for v in data.get("obstructions", [])])


def verify(repo, name):
    # Redirect only the three fixture paths. Keep the checkout's test helpers,
    # binaries, expected observations, command order and rejection checks.
    draft = repo / CASE
    start = perf_counter()
    # A failed assertion alone might also mean a broken driver. Inspect the
    # actual CLI reports for the changed behavior before claiming detection.
    reports = []
    run = tests.run_xiryu

    def capture(*args):
        proc = run(*args)
        if args[0] in ("compose", "conformance") and proc.returncode == 1:
            reports.append(json.loads(proc.stdout))
        return proc

    with patch.multiple(tests, ROOT=draft, OLD=draft / "original.json",
                        NEW=draft / "reopened.json", run_xiryu=capture):
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(tests.EditorialChange)
        result = unittest.TestResult()
        suite.run(result)
    assert result.testsRun == 4 and not result.skipped and not result.errors, result
    failed = sorted({case.id().split(" ")[0].split(".")[-1] for case, _ in result.failures})
    assert result.wasSuccessful() == (name in ("baseline", "refactor")), result
    if name == "local":
        assert failed == ["test_fixed_plans"], failed
        assert any(r.get("status") == "CONFORMANCE_VIOLATED"
                   and r["violation"]["step"] == 1
                   and r["violation"]["observed"]["draft_state"] == "editing" for r in reports)
    if name == "guard":
        assert "test_connection_and_decision" in failed and len(failed) == 4, failed
        assert any(r.get("result") == "VIOLATION" and
                   [s["actions"] for s in r["model"]["violations"]["live_draft"]] ==
                   [[], ["draft.approve"], ["site.publish"], ["draft.reopen"]] for r in reports)
    return dict(full_ms=round(1000 * (perf_counter() - start), 2), failures=failed)


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run without -O (checks use assert)")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-graph", action="store_true")
    options = parser.parse_args()
    graph = not options.no_graph
    if graph:
        try:
            version = subprocess.check_output(["codegraphen", "--version"], text=True).strip()
            if version != "codegraphen 0.20.0" or not shutil.which("git"):
                raise ValueError(f"need Git and codegraphen 0.20.0, found {version}")
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(exc, file=sys.stderr)
            graph = False
    reproduced = graph or options.no_graph
    for name in ("baseline", "local", "guard", "refactor"):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            analysis = {"graph": "not run"}
            try:
                prepare(repo, name, graph)
            except subprocess.CalledProcessError as exc:
                analysis = {"error": str(exc)}
                prepare(repo, name, False)
            else:
                if graph and name != "baseline":
                    try:
                        analysis = impact(repo)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        analysis = {"error": str(exc)}
            # Check the recorded selection only after running all four tests.
            print(json.dumps(dict(case=name, **analysis, **verify(repo, name))))
            if graph and name != "baseline":
                expected = [] if name == "guard" else ["Editor::step"]
                if analysis.get("targets") != expected or analysis.get("selected") != []:
                    reproduced = False
    if not reproduced:
        sys.exit("Impact comparison not reproduced. Use --no-graph for regression tests alone.")
