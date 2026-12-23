"""Reports, interrupts and output files of the real commands, against the specifications in selftest/artifacts."""
from itertools import product
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from helpers import REPO
from native_cli import run_native

HERE = REPO / "selftest/artifacts"
EDITS = ["edit_status", "edit_exit", "edit_schema", "edit_plan", "edit_repeat", "edit_state", "edit_candidates", "edit_cut",
         "edit_extra", "edit_version"]
MOMENTS = ["launch", "shake", "begin", "act", "close", "write"]
CASES = dict(
    reports=[[*edit, use] for edit, use in product([[], *([e] for e in EDITS)], ["guide", "analyze", "extract", "minimize"])],
    # Every moment, and no second end.
    interrupt=[["stop"], *([*MOMENTS[:n], "stop", "stop"] for n in range(1, len(MOMENTS) + 1))],
    outputs=[*([*to, use] for to, use in product(
        [[], ["to_old"], ["to_spec"], ["to_link"], ["to_hard_link"]],
        ["conformance", "contracts", "distinguish", "replay_log", "check", "meta", "trace_check", "guard"])),
        ["failing_run"], ["to_old", "failing_run"]],
)


@unittest.skipIf(os.name == "nt", "POSIX signals, pipes and links")
class Artifacts(unittest.TestCase):
    def replay(self, area):
        cases = [dict(id="-".join(steps), purpose="strict_probe", steps=[dict(action=a) for a in steps]) for steps in CASES[area]]
        with tempfile.TemporaryDirectory() as folder:
            plan = Path(folder) / "plan.json"
            plan.write_text(json.dumps(dict(schema="xiryu-test-plan/v1", domain="protocol", check_properties=True, cases=cases)))
            p = run_native(["conformance", "--domain", "protocol", HERE / f"{area}.dsl", HERE / f"{area}.toml", "--plan", plan,
                            "--timeout", "60", "--json", "--cmd", shlex.join([sys.executable, "-B", str(HERE / "driver.py"), area])],
                           timeout=240)
        self.assertEqual(p.returncode, 0, p.stderr or json.loads(p.stdout)["violation"])
        results = json.loads(p.stdout)["plan"]["results"]
        self.assertEqual([r["status"] for r in results], ["PASS"] * len(cases))

    def test_reports(self):
        self.replay("reports")

    def test_interrupt(self):
        self.replay("interrupt")

    def test_outputs(self):
        self.replay("outputs")
