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
# The commands that follow `include`.
READERS = ["conformance", "contracts", "distinguish", "replay_log", "check", "meta", "trace_check", "refine_trace"]
MOMENTS = ["launch", "shake", "begin", "act", "close", "write"]
CASES = dict(
    reports=[[*edit, use] for edit, use in product([[], *([e] for e in EDITS)], ["guide", "analyze", "extract", "minimize"])],
    # Every moment, and no second end.
    interrupt=[["stop"], *([*MOMENTS[:n], "stop", "stop"] for n in range(1, len(MOMENTS) + 1))],
    outputs=[*([*to, use] for to, use in product(
        [[], ["to_old"], ["to_spec"], ["to_link"], ["to_hard_link"]],
        ["conformance", "contracts", "distinguish", "replay_log", "check", "meta", "trace_check", "guard", "refine_trace", "extract", "sql_extract", "forge"])),
        *([to, use] for to, use in product(["to_included", "to_deeper", "to_broken"], READERS)),
        ["to_included", "guard"], ["to_included", "sql_extract"],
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


SPEC = "mode bmc\nsteps 1\nvar x\ninit x\nforbid not x and x\n"
CHILD, PARENT = '[domain]\nname = "child"\n"extends" = "%s"\n', '[domain]\nname = "parent"\nextends = "protocol"\n'


class OutputNames(unittest.TestCase):
    """Names that the specification of the outputs leaves out: `domain verify`, `extends`, `-` and a temporary file."""

    def run_in(self, files, args, output):
        with tempfile.TemporaryDirectory() as folder:
            for name, text in files.items():
                (Path(folder) / name).parent.mkdir(exist_ok=True)
                (Path(folder) / name).write_text(text, encoding="utf-8")
            before = (Path(folder) / output).read_bytes()
            p = run_native(args, cwd=folder)
            path = Path(folder) / output
            return p.returncode, path.exists() and path.read_bytes() == before, p.stderr

    def test_a_file_that_the_command_reads_is_kept(self):
        sql, service = "CREATE TABLE t (id INT);\n", '{"schema": "xiryu-guard/v1", "kind": "Service"}\n'
        parts = {"s.dsl": "include part.dsl\n", "part.dsl": SPEC}
        for files, args, output in (
            (parts, ["domain", "verify", "protocol", "s.dsl", "--emit-xry", "part.dsl"], "part.dsl"),
            ({"d.toml": CHILD % "base", "base": PARENT, "s.dsl": "broken\n"}, ["check", "--domain", "d.toml", "s.dsl", "--json-out", "base"], "base"),
            ({"d.toml": CHILD % "up", "up/domain.toml": PARENT, "s.dsl": SPEC},
             ["check", "--domain", "d.toml", "s.dsl", "--json-out", "up/domain.toml"], "up/domain.toml"),
            ({"-": sql}, ["domain", "sql-extract", "--dialect", "postgres", "./-", "-o", "-"], "-"),
            ({"x.tmp": "{}\n"}, ["guard", "k8s", "x.tmp", "--sarif", "x"], "x.tmp"),
            # Only a whole report counts as one.
            ({"j/a.yaml": service}, ["guard", "k8s", "j", "--json-out", "j/a.yaml"], "j/a.yaml"),
        ):
            with self.subTest(args=args):
                code, kept, err = self.run_in(files, args, output)
                self.assertEqual((code, kept), (2, True), err)
                self.assertIn("would overwrite the input", err)

    def test_a_file_named_like_a_built_in_domain_is_replaced(self):
        for domain, files in (("protocol", {}), ("d.toml", {"d.toml": CHILD % "protocol"})):
            with self.subTest(domain=domain):
                code, kept, err = self.run_in({**files, "s.dsl": SPEC, "protocol": "mine"},
                                              ["check", "--domain", domain, "s.dsl", "--json-out", "protocol"], "protocol")
                self.assertEqual((code, kept), (0, False), err)
