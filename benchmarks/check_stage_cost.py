"""Linux CI smoke. Check semantics and accounting, never timing thresholds."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import sys
import unittest
from unittest import mock

import stage_cost as cost


def run_rows(*args):
    data = subprocess.check_output(
        [sys.executable, "-B", Path(cost.__file__), "--debug-worker", *args], text=True)
    return [json.loads(line) for line in data.splitlines()]


class StageCostTest(unittest.TestCase):
    def test_sizes_depths_and_parallel_calls(self):
        rows = run_rows("--sizes", "2", "4", "--depths", "0", "1", "2", "--jobs", "2")
        self.assertEqual(len(rows), 12)
        for row in rows:
            self.assertEqual(row["result"], "OK", row)
            stages = row["stages"]
            bad = row["case"] == "unsafe" and row["depth"] == 2
            for name in ("bmc", "explore"):
                self.assertEqual(stages[name]["status"], "VIOLATION" if bad else "VERIFIED")
                self.assertEqual(stages[name]["depth"], 2 if bad else None)
            self.assertGreater(stages["explore"]["states"], 0)
            self.assertEqual(stages["tv"]["status"], "PASS")
            self.assertTrue(stages["tv"]["obligations"])
            for name in ("tv", "bmc"):
                stage = stages[name]
                for key in ("proof_calls", "sat_calls", "cnf_bytes"):
                    self.assertGreater(stage[key], 0)
                for tool in ("sat", "proof"):
                    self.assertEqual(stage[tool + "_attempts"], stage[tool + "_calls"])
                self.assertGreaterEqual(stage["drat_bytes"], 0)
                for key in ("elapsed_ns", "proof_ns", "sat_ns"):
                    self.assertIsInstance(stage[key], int)

    def test_bad_accounting_cannot_pass_with_correct_verdicts(self):
        safe, unsafe = run_rows("--sizes", "4", "--depths", "2")
        self.assertEqual(safe["stages"]["explore"]["states"], 10)
        for row, stage, key, value in [
            (safe, "explore", "states", 1),
            (unsafe, "explore", "states", 12),
            (safe, "tv", "obligations", safe["stages"]["tv"]["obligations"][:1]),
            (unsafe, "bmc", "sat_calls", 1),
            (safe, "bmc", "proof_calls", 1),
            (safe, "bmc", "proof_attempts", 9),
        ]:
            with self.subTest(stage=stage, key=key):
                with mock.patch.dict(row["stages"][stage], {key: value}):
                    self.assertIsNotNone(cost.accounting_error(row))

    def test_inconsistent_row_fails_batch_and_keeps_next_trial(self):
        original = cost.trial

        def lose_state_count(*args):
            row = original(*args)
            if row["stages"]["bmc"]["status"] == "VERIFIED":
                row["stages"]["explore"]["states"] = 1
            return row

        stream = io.StringIO()
        with mock.patch.object(sys, "argv", [cost.__file__, "--debug-worker"]), \
                mock.patch.object(cost, "trial", lose_state_count), \
                contextlib.redirect_stdout(stream):
            self.assertEqual(cost.main(), 1)
        first, second = map(json.loads, stream.getvalue().splitlines())
        self.assertEqual(first["result"], "ERROR")
        self.assertIn("explored states", first["accounting_error"])
        self.assertEqual(first["stages"]["bmc"]["status"], "VERIFIED")
        self.assertEqual(second["result"], "OK")

    def test_state_limit_boundary(self):
        safe, unsafe = run_rows("--sizes", "2", "--depths", "2", "--max-states", "3")
        self.assertEqual((safe["result"], unsafe["result"]), ("OK", "LIMIT"))
        with mock.patch.dict(unsafe["options"], {"max_states": 4}):
            self.assertIsNotNone(cost.accounting_error(unsafe))
        with mock.patch.dict(safe["options"], {"max_states": 2}):
            self.assertIsNotNone(cost.accounting_error(safe))

    def test_repeated_grid_entries_remain_distinguishable(self):
        rows = run_rows("--sizes", "2", "2", "--depths", "0", "0")
        self.assertEqual([row["sequence"] for row in rows], list(range(1, 9)))
        self.assertEqual({row["trial"] for row in rows}, {1})
        self.assertEqual(len({row["model_sha256"] for row in rows}), 2)

    def test_interrupted_parallel_calls_preserve_completed_totals(self):
        events = [{"begin": "bmc"}, {"attempt": "sat"}, {"attempt": "sat"},
                  {"tool": "sat", "ns": 7, "bytes": 50, "exit": 20}, {"attempt": "proof"}]
        bmc = cost.summarize("\n".join(map(json.dumps, events)))["bmc"]
        self.assertEqual((bmc["sat_attempts"], bmc["sat_calls"]), (2, 1))
        self.assertEqual((bmc["sat_ns"], bmc["cnf_bytes"]), (7, 50))
        self.assertEqual((bmc["proof_attempts"], bmc["proof_calls"]), (1, 0))
        self.assertIsNone(bmc["proof_ns"])
        self.assertIsNone(bmc["drat_bytes"])

    def test_limits_and_repetition(self):
        rows = run_rows("--max-states", "1", "--trials", "2")
        self.assertEqual([r["result"] for r in rows], ["LIMIT"] * 4)
        self.assertEqual(rows[0]["model_sha256"], rows[3]["model_sha256"])
        self.assertNotEqual(rows[0]["model_sha256"], rows[1]["model_sha256"])
        for row in rows:
            self.assertIsNone(row["stages"]["explore"]["states"])

    def test_timeout_cannot_hide_completed_verdict(self):
        stages = {"tv": {"status": "PASS"}, "bmc": {"status": "VERIFIED", "depth": None},
                  "explore": {"status": "INCOMPLETE"}}
        self.assertEqual(cost.classify(stages, ("VIOLATION", 2), -9, True), "MISMATCH")
        self.assertEqual(cost.classify(stages, ("VERIFIED", None), -9, True), "TIMEOUT")
        stages["bmc"]["status"] = "REJECTED"
        self.assertEqual(cost.classify(stages, ("VERIFIED", None), -9, True), "ERROR")
        self.assertEqual(cost.classify({"tv": {"status": "FAIL"}}, ("VERIFIED", None), -9, True),
                         "ERROR")

    def test_foreign_git_metadata_is_not_attributed_to_the_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            subprocess.run(["git", "init", "-q", tmp], env=env, check=True)
            result = subprocess.run([sys.executable, "-B", cost.__file__, "--debug-worker"],
                                    env=dict(env, GIT_DIR=str(Path(tmp) / ".git")),
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("different checkout", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_json_lines_are_utf8_under_console_override(self):
        raw = subprocess.check_output([sys.executable, "-B", cost.__file__, "--debug-worker"],
                                      env=dict(os.environ, PYTHONIOENCODING="utf-16"))
        rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
        self.assertEqual([r["result"] for r in rows], ["OK", "OK"])

    def test_one_worker_launch_failure_keeps_later_trials(self):
        original = subprocess.Popen
        failed = False

        def fail_first_worker(cmd, **kwargs):
            nonlocal failed
            if kwargs.get("start_new_session") and not failed:
                failed = True
                raise OSError("cannot launch first worker")
            return original(cmd, **kwargs)

        stream = io.StringIO()
        with mock.patch.object(sys, "argv", [cost.__file__, "--debug-worker"]), \
                mock.patch.object(subprocess, "Popen", fail_first_worker), \
                contextlib.redirect_stdout(stream):
            self.assertEqual(cost.main(), 1)
        first, second = map(json.loads, stream.getvalue().splitlines())
        self.assertEqual(first["result"], "ERROR")
        self.assertIsNone(first["worker_exit"])
        self.assertIn("cannot launch", first["diagnostic"])
        self.assertEqual(second["result"], "OK")

    def test_invalid_setup_never_starts_trials(self):
        too_large = str(2 * sys.maxsize + 2)
        with tempfile.TemporaryDirectory() as tmp:
            for args, env in [(["--jobs", too_large], {}),
                              (["--max-states", too_large], {}),
                              ([], {"GIT_DIR": tmp})]:
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, "-B", cost.__file__, "--debug-worker", *args],
                                            env=dict(os.environ, **env), capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_signal_is_distinct_from_exit_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "cadical"
            stub.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo stub; exit 0; fi\nkill -TERM $$\n')
            stub.chmod(0o700)
            result = subprocess.run([sys.executable, "-B", cost.__file__, "--debug-worker"],
                                    env=dict(os.environ, XIRYU_CADICAL=str(stub)),
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        rows = list(map(json.loads, result.stdout.splitlines()))
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["result"], "ERROR")
            self.assertEqual(row["stages"]["tv"]["tool_errors"][0],
                             {"tool": "sat", "exit": -signal.SIGTERM})

    def test_failed_version_probe_is_a_setup_error(self):
        result = subprocess.run([sys.executable, "-B", cost.__file__, "--debug-worker"],
                                env=dict(os.environ, XIRYU_CADICAL="/bin/false"),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("cadical", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_success_exit_without_evidence_is_a_phase_failure(self):
        # For three bits the depth-zero safety query has four variables
        # (the state and one bad selector). Let TV and sanity run normally.
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "solver"
            stub.write_text("""#!/bin/sh
if [ "$1" = --no-binary ] && grep -q '^p cnf 4 ' "$2"; then
    exit "$FAKE_EXIT"
fi
exec "$REAL_CADICAL" "$@"
""")
            stub.chmod(0o700)
            real = shutil.which(os.environ.get("XIRYU_CADICAL") or "cadical")
            for code in ("10", "20"):
                with self.subTest(code=code):
                    result = subprocess.run(
                        [sys.executable, "-B", cost.__file__, "--debug-worker", "--depths", "0"],
                        env=dict(os.environ, XIRYU_CADICAL=str(stub), REAL_CADICAL=real, FAKE_EXIT=code),
                        capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1)
                    rows = list(map(json.loads, result.stdout.splitlines()))
                    self.assertEqual(len(rows), 2)
                    for row in rows:
                        self.assertEqual(row["result"], "ERROR")
                        self.assertEqual(row["stages"]["bmc"]["status"], "ERROR")
                        self.assertIsInstance(row["stages"]["bmc"]["elapsed_ns"], int)
                        self.assertEqual(row["stages"]["bmc"]["phase_errors"],
                                         [{"failed_depth": 0, "kind": "solver"}])

    def test_failed_deeper_query_keeps_earlier_verdict(self):
        events = [{"begin": "tv"}, {"status": "PASS"}, {"begin": "bmc"},
                  {"failed_depth": 4, "kind": "solver"}, {"failed_depth": 3, "kind": "rejected"},
                  {"status": "VIOLATION", "depth": 2},
                  {"begin": "explore"}, {"status": "VIOLATION", "depth": 2}]
        stages = cost.summarize("\n".join(map(json.dumps, events)))
        self.assertEqual(cost.classify(stages, ("VIOLATION", 2), 0, False), "ERROR")
        self.assertEqual(stages["bmc"]["depth"], 2)
        self.assertEqual(stages["bmc"]["phase_errors"], events[3:5])

    def test_parallel_failure_survives_earlier_witness(self):
        events = [
            {"begin": "tv"}, {"status": "PASS"}, {"begin": "bmc"},
            {"tool": "sat", "ns": 7, "bytes": 50, "exit": 20},
            {"tool": "sat", "ns": 3, "bytes": 60, "exit": 10},
            {"tool": "proof", "ns": 5, "bytes": 12, "exit": 0},
            {"status": "VIOLATION", "depth": 2},
            {"begin": "explore"}, {"status": "VIOLATION", "depth": 2},
        ]
        for tool, code in [("sat", 42), ("proof", 1)]:
            failed = {"tool": tool, "ns": 2, "bytes": 4, "exit": code}
            records = events[:6] + [failed] + events[6:]
            stages = cost.summarize("\n".join(map(json.dumps, records)))
            self.assertEqual(cost.classify(stages, ("VIOLATION", 2), 0, False), "ERROR")
            bmc = stages["bmc"]
            self.assertEqual(bmc["tool_errors"], [{"tool": tool, "exit": code}])
            self.assertEqual(bmc["sat_ns"] + bmc["proof_ns"], 17)
            self.assertEqual(bmc["cnf_bytes"] + bmc["drat_bytes"], 126)
            self.assertEqual(bmc["sat_calls"] + bmc["proof_calls"], 4)

    def test_partial_and_mismatched_results(self):
        stages = cost.summarize('{"begin":"tv"}\n{"tool":"sat","ns":5,"bytes":10,"exit":20}')
        self.assertEqual(stages["tv"]["cnf_bytes"], 10)
        self.assertIsNone(stages["tv"]["sat_attempts"])
        self.assertIsNone(stages["tv"]["elapsed_ns"])
        self.assertEqual(stages["tv"]["proof_calls"], 0)
        self.assertIsNone(stages["tv"]["proof_ns"])
        self.assertIsNone(stages["tv"]["drat_bytes"])
        expected = ("VIOLATION", 2)
        self.assertEqual(cost.classify(stages, expected, -9, True), "TIMEOUT")
        self.assertEqual(cost.classify(stages, expected, 1, False), "ERROR")
        stages = {"tv": {"status": "PASS"}, "bmc": {"status": "VIOLATION", "depth": 1},
                  "explore": {"status": "LIMIT"}}
        self.assertEqual(cost.classify(stages, expected, 0, False), "MISMATCH")


if __name__ == "__main__":
    unittest.main()
