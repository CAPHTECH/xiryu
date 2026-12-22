"""Command-specific exit codes and evidence from real tool invocations."""
import json
from pathlib import Path
import re
import shlex
import sys
import tempfile
import unittest

from helpers import REPO, KERNEL_BIN, cadical_path, make_python_exe
from native_cli import run_native

sys.path.insert(0, str(REPO / "selftest"))
from model import ROOT, replay, state
sys.path.insert(0, str(REPO / "sdk"))
import verify as sdk_verify

PIPE = ROOT / "pipeline"
CODES = ("one", "two", "three", "four", "five")


def verdict(status, code):
    return state(status.lower().replace(" ", "_"),
                 **{"exit_" + name: code == i for i, name in enumerate(CODES, 1)})


def wrappers(tmp, mode):
    body = (PIPE / "record.py").read_text()
    (tmp / "empty.drat").write_bytes(b"")
    return dict(XIRYU_KERNEL=str(make_python_exe(tmp, "kernel", body)),
                XIRYU_CADICAL=str(make_python_exe(tmp, "solver", body)),
                SELF_MODE=mode, SELF_KERNEL=str(KERNEL_BIN), SELF_SOLVER=cadical_path(),
                SELF_EMPTY=str(tmp / "empty.drat"), SELF_LOG=str(tmp / "events"))


def json_result(proc, command):
    data = json.loads(proc.stdout)
    if data["schema"] != f"xiryu-{command}/v1" or data["exit_code"] != proc.returncode:
        raise AssertionError("schema or process exit mismatch")
    if command == "check":
        data, = data["results"]
        if data["exit_code"] != proc.returncode:
            raise AssertionError("result exit mismatch")
    return data["status"]


class Verdict(unittest.TestCase):
    def compare(self, name, args, status, code, env=None):
        p = run_native(args, env_extra=env)
        match = re.search(r"^\[.+?\] Result: (.+)$", p.stdout, re.M)
        if match:
            actual = match[1].strip()
        else:
            actual = re.search(r"\[xiryu\] (ERROR|SPEC ERROR):", p.stderr)
            self.assertIsNotNone(actual, (args, p.stdout, p.stderr))
            actual = actual[1]
        self.assertEqual((actual, p.returncode), (status, code), (args, p.stdout, p.stderr))
        replay("verdict", verdict("ready", 0), [(name, verdict(actual, p.returncode))])
        if args[0] != "prove":
            j = run_native([*args, "--json"], env_extra=env)
            self.assertEqual(j.returncode, code, (args, j.stdout, j.stderr))
            if name == "unavailable":
                self.assertEqual(j.stdout, "")
                self.assertIn("cannot start --cmd", j.stderr)
            else:
                self.assertEqual(json_result(j, args[0]), actual, args)

    def test_commands(self):
        with tempfile.TemporaryDirectory() as d:
            self.compare("bad_proof", ["check", PIPE / "ok.xry"], "REJECTED", 4, wrappers(Path(d), "reject"))
        self.compare("safe", ["check", PIPE / "ok.xry"], "VERIFIED", 0)
        self.compare("unsafe", ["check", PIPE / "unsafe.xry"], "VIOLATION", 1)
        self.compare("bad_input", ["check", PIPE / "bad.xry"], "SPEC ERROR", 2)
        self.compare("empty", ["check", ROOT / "verdict/empty.xry"], "VACUOUS", 3)
        self.compare("cti", ["check", ROOT / "verdict/cti.xry"], "INCONCLUSIVE", 3)
        self.compare("true_theorem", ["prove", "--equiv", "a", "a"], "VERIFIED", 0)
        self.compare("false_theorem", ["prove", "--equiv", "a", "b"], "REJECTED", 1)
        self.compare("missing", ["prove", ROOT / "verdict/missing.xrytt"], "ERROR", 2)

    def test_conformance(self):
        for name in ("normal", "one_retry", "env", "coverage", "projection", "unavailable"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as d:
                env = sdk_verify.scenario(Path(d), name)
                cfg = json.loads(Path(env["XIRYU_SUITE"]).read_bytes())
                cmd = shlex.join([sys.executable, "-B", "examples/conformance/payment/payment.py",
                                  env["PAYMENT_LIMIT"]])
                if name == "unavailable":
                    cmd = "missing-selftest-driver"
                args = ["conformance", "--domain", "workflow", cfg["spec"], cfg["obs"], "--plan",
                        cfg["plan"], "--check-properties", "--cmd", cmd]
                if cfg.get("require_action_coverage"):
                    args.append("--require-action-coverage")
                row = sdk_verify.CASES.get(name, {"status": "ERROR", "exit": 2})
                self.compare(name, args, row["status"], row["exit"])

    def test_bad_reports(self):
        from subprocess import CompletedProcess
        for text, error in [("{", json.JSONDecodeError), ("{}", KeyError),
                            ('{"schema":"xiryu-check/v1","exit_code":4}', AssertionError)]:
            with self.assertRaises(error):
                json_result(CompletedProcess([], 1, text), "check")
        for op, code in [("bad_proof", 1), ("false_theorem", 4)]:
            with self.assertRaisesRegex(AssertionError, op):
                replay("verdict", verdict("ready", 0), [(op, verdict("REJECTED", code))])


def stage(name, first=False, second=False):
    return state(name, first=first, second=second)


class Pipeline(unittest.TestCase):
    def test_evidence(self):
        for mode, spec, expected, code in [
            ("ok", "ok", "VERIFIED", 0), ("reject", "ok", "REJECTED", 4),
            ("stale", "ok", "ERROR", 2), ("bad", "bad", "SPEC ERROR", 2),
            ("unsafe", "unsafe", "VIOLATION", 1),
        ]:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                log = tmp / "events"
                log.touch()
                p = run_native(["check", PIPE / (spec + ".xry"), "--json", "--evidence"],
                               env_extra=wrappers(tmp, mode))
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                self.assertEqual(json_result(p, "check"), expected)
                solver = json.loads(p.stdout)["results"][0]["evidence"]["stages"]["solver"]
                records = [line.split() for line in log.read_text().splitlines()]
                self.validate(mode, records, solver)
                if mode == "ok":
                    records.remove(next(row for row in records if row[0] == "accept"))
                    with self.assertRaisesRegex(AssertionError, "missing acceptance"):
                        self.validate(mode, records, solver)

    def validate(self, mode, records, solver):
        events = [event for event, pid in records]
        trace = [("parse", stage("parsed"))]
        if mode == "bad":
            self.assertNotIn("solve", events)
            self.assertEqual(solver["status"], "not_run")
            trace = [("bad_input", stage("invalid"))]
        elif mode == "stale":
            self.assertIn("protocol", events)
            self.assertNotIn("begin", events)
            trace.append(("bad_protocol", stage("incompatible")))
        else:
            self.assertLess(events.index("protocol"), events.index("begin"))
            self.assertLess(events.index("solve"), events.index("begin"))
            trace.append(("solve", stage("solving")))
            for i, (event, pid) in enumerate(records):
                if event in ("accept", "reject"):
                    self.assertIn(["begin", pid], records[:i])
            if mode == "ok":
                self.assertEqual(events.count("accept"), 2, "missing acceptance")
                self.assertEqual(events.count("begin"), 2)
                self.assertEqual((solver["status"], solver["drat_checked_obligations"]), ("checked", 2))
                trace.extend([("accept_first", stage("partial", True)),
                              ("accept_second", stage("certified", True, True)),
                              ("finish", stage("verified", True, True))])
            elif mode == "reject":
                self.assertIn("reject", events)
                self.assertNotIn("accept", events)
                self.assertEqual(solver["status"], "failed")
                trace.append(("reject_first", stage("rejected")))
            else:
                self.assertEqual(solver["evidence_kind"], "sat_witness_cnf_checked")
                self.assertGreater(solver["sat_witnesses_checked"], 0)
                trace.append(("witness", stage("violation")))
        replay("pipeline", stage("input"), trace)


if __name__ == "__main__":
    unittest.main()
