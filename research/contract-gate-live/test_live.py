"""Replay #381 and the two additional controls specified by PROTOCOL.md."""
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OLD = runpy.run_path(str(HERE.parent / "contract-gate-v2/run_eval.py"))
CLI = OLD["DEFAULT_XIRYU"].with_suffix(".exe" if os.name == "nt" else "")


class LiveGate(unittest.TestCase):
    def exercise(self, root, scenario):
        OLD["_build_v1_repo"](root)
        api = root / "services/api"
        if scenario in OLD["SCENARIOS"]:
            OLD["_apply_scenario"](root, scenario)
        elif scenario != "v1":
            old, new = {
                "C6": ("MAX_AUTH_RETRIES = 2", "MAX_AUTH_RETRIES = 3"),
                "C7": ("self.auth_retries += 1", "if self.auth_retries != 1:\n            self.auth_retries += 1"),
            }[scenario]
            self.assertEqual(OLD["API_PY_V1"].count(old), 1)
            OLD["_write"](api / "payment.py", OLD["API_PY_V1"].replace(old, new))

        # Separate processes prevent state and module reuse across the two suites.
        for arm, count in (("A", 3), ("A+", 5)):
            cmd = [sys.executable, "-B", "-m", "unittest", "tests/test_checkout.py"]
            if arm == "A+":
                shutil.copy(HERE / "boundaries.py", api)
                cmd.append("services/api/boundaries.py")
            rc, out, err, seconds = OLD["_run"](cmd, cwd=root)
            failed = [line.split()[1] for line in err.splitlines() if line.startswith("FAIL: ")]
            print(scenario, arm, rc, seconds, ",".join(failed) or err.strip().splitlines()[-1], sep="\t")
            self.assertIn(f"Ran {count} tests", err)
            self.assertNotIn("ERROR", err)
            self.assertEqual(rc, int(bool(failed)), out + err)

        for arm in ("B", "D"):
            cmd = [str(CLI), "contract", "check", "xiryu-contract.toml", "--base-ref", "v1",
                   "--json", "--evidence-out", ".eval_evidence_v2.json"]
            if arm == "D":
                shutil.copy(ROOT / "examples/conformance/payment/stdio_driver.py", api)
                shutil.copy(HERE / "driver.py", api)
                for f in ("obs.toml", "plan.json"):
                    shutil.copy(HERE / f, root)
                with (root / "xiryu-contract.toml").open("a", encoding="utf-8") as manifest:
                    manifest.write(f'''
[contract.conformance]
cmd = [{json.dumps(sys.executable, ensure_ascii=False)}, "-B", "services/api/driver.py"]
obs = "obs.toml"
plan = "plan.json"
''')
                cmd.append("--allow-exec")
            rc, out, err, seconds = OLD["_run"](cmd, cwd=root)
            self.assertTrue(out, err)
            report = json.loads(out)
            contract, = report["contracts"]
            checks = {c["check"]: c for c in contract["checks"]}
            summary = [f"{name}={c['status']}" for name, c in checks.items()]
            driven = (checks.get("conformance", {}).get("report") or {})
            if driven.get("violation"):
                summary.append(driven["violation"]["reason_code"])
            print(scenario, arm, rc, seconds, report["result"], *summary, sep="\t")
            self.assertEqual(report["exit_code"], rc)
            self.assertEqual("conformance" in checks, arm == "D")
            self.assertIn(rc, (0, 1, 5), out + err)
            if arm == "D":
                self.assertIn(driven.get("status"), ("CONFORMS", "CONFORMANCE_VIOLATED"), out + err)

    def test_comparison(self):
        for scenario in ["v1", *OLD["SCENARIOS"], "C6", "C7"]:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                self.exercise(Path(tmp), scenario)


if __name__ == "__main__":
    unittest.main()
