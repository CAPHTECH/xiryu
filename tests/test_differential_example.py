"""Run the documented comparison with an existing implementation."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from helpers import REPO

HERE = REPO / "examples/conformance/differential"
CLI = REPO / "xiryu-forge-rs/target/release/xiryu"


def conformance(fixed, *args, here=HERE):
    cmd = f'"{sys.executable}" -B "{(here / "driver.py").as_posix()}"' + (" --fixed" if fixed else "")
    proc = subprocess.run([CLI, "conformance", "--domain", "workflow", HERE / "agree.dsl", HERE / "agree.toml",
                           "--cmd", cmd, *args, "--json"], capture_output=True, text=True, timeout=60)
    return proc.returncode, json.loads(proc.stdout)


class DifferentialExample(unittest.TestCase):
    def test_model_is_verified(self):
        proc = subprocess.run([CLI, "check", "--domain", "workflow", HERE / "agree.dsl", "--json"],
                              capture_output=True, text=True)
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["results"][0]["status"]), (0, "VERIFIED"))

    def test_plan_separates_the_defect_from_a_shared_error(self):
        code, report = conformance(False, "--plan", HERE / "plan.json")
        self.assertEqual((code, report["status"]), (1, "CONFORMANCE_VIOLATED"))
        self.assertEqual([c["status"] for c in report["plan"]["results"]], ["PASS", "CONFORMANCE_VIOLATED"])
        self.assertEqual((report["violation"]["reason_code"], report["violation"]["step"]), ("EFFECT_MISMATCH", 3))
        self.assertEqual({k for k, v in report["violation"]["observed"].items() if v is True}, {"text_diff"})
        code, report = conformance(True, "--plan", HERE / "plan.json")
        self.assertEqual((code, report["status"]), (0, "CONFORMS"))

    def test_missing_error_is_a_disagreement(self):
        with TemporaryDirectory() as temp:
            for name in ("differential", "payment"):
                shutil.copytree(HERE.parent / name, Path(temp, name))
            settings = Path(temp, "differential/settings.py")
            source = settings.read_text()
            self.assertEqual(source.count("del self.values[key]"), 1)
            settings.write_text(source.replace("del self.values[key]", "self.values.pop(key, None)"))
            code, report = conformance(True, "--plan", HERE / "plan.json", here=settings.parent)
        self.assertEqual((code, report["violation"]["step"]), (1, 1))
        self.assertEqual({k for k, v in report["violation"]["observed"].items() if v is True}, {"error_diff"})

    def test_generated_failure_reduces_to_one_call_and_passes_after_the_fix(self):
        with TemporaryDirectory() as temp:
            out = Path(temp, "pbt")
            code, _ = conformance(False, "--pbt", out, "--episodes", "5", "--depth", "8", "--seed", "7")
            self.assertEqual(code, 1)
            case, = json.loads((out / "regression.json").read_text())["cases"]
            self.assertEqual(case["steps"], [{"action": "put_path"}])
            self.assertEqual(conformance(True, "--plan", out / "regression.json")[0], 0)


if __name__ == "__main__":
    unittest.main()
