"""#476. Reuse a real decision test, then replay fixed and freshly computed evidence."""
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "tests"))
import test_adapter_audit
from native_cli import run_native


class Adoption(unittest.TestCase):
    def reuse(self, implementation):
        # Keep the existing inputs and independent oracle. Swap only the function
        # under test, and retain its real trace for the baseline replay.
        decide = runpy.run_path(str(implementation))["decide"]
        rows = []

        def observe(*args):
            self.decision_args = args
            row = decide(*args)
            rows.append(row)
            return row

        case = test_adapter_audit.AdapterAudit("test_planned_case_that_never_ran_is_skipped")
        with patch.object(test_adapter_audit, "decide", observe):
            result = case.run()
        self.assertFalse(result.skipped or result.errors, (result.skipped, result.errors))
        row, = rows
        return result.wasSuccessful(), row

    def freeze(self, row):
        # decide() reports labels and final status. All intermediate states and
        # flags below are fixture annotations, not sampled implementation internals.
        flags = dict.fromkeys("included bound planned attempted conflict complete_match "
                              "left_only right_only missing differs".split(), False)
        records = [{"state": dict(flags, state="review")}]
        for event, state, flag in zip(row["trace"], ["mapping", "planning", "execution", row["status"]],
                                      ["included", "bound", "planned", None], strict=True):
            if flag:
                flags[flag] = True
            records.append({"action": event, "state": dict(flags, state=state)})
        (self.bundle / "fixed.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def gate(self, expected, *, live=True, cwd=None, command="driver.py", measure=False):
        mode = f'''
[contract.conformance]
cmd = [{json.dumps(sys.executable, ensure_ascii=False)}, "-B", {json.dumps(str(command), ensure_ascii=False)}]
obs = "obs.toml"
plan = "plan.json"
''' if live else '''
[contract.trace_check]
log = "fixed.jsonl"
jsonl = true
'''
        (self.bundle / "xiryu-contract.toml").write_text(self.contract + mode, encoding="utf-8")
        args = ["contract", "check", self.bundle, "--json"]
        marker = self.cwd / "started"
        marker.unlink(missing_ok=True)
        if live:
            denied = run_native(args, cwd=cwd or self.cwd)
            self.assertEqual(denied.returncode, 2)
            self.assertIn("--allow-exec", denied.stderr)
            self.assertFalse(marker.exists())
            args.append("--allow-exec")
        start = time.perf_counter()
        proc = run_native(args, cwd=cwd or self.cwd)
        elapsed = time.perf_counter() - start
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertEqual(marker.exists(), live and expected != 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["result"], {0: "PASS", 1: "FAIL", 2: "ERROR"}[expected])
        contract, = report["contracts"]
        checks = {c["check"]: c for c in contract["checks"]}
        self.assertEqual(checks["check"]["status"], "VERIFIED")
        kind = "conformance" if live else "trace_check"
        if measure:
            print(f"{kind} gate: {elapsed:.3f}s")
        self.assertEqual(checks[kind]["exit_code"], expected)
        self.assertEqual(contract["grounding"]["runtime_grounding"], kind if expected == 0 else "none")
        if expected == 2:
            self.assertIn("driver.py", checks[kind]["detail"])
        if expected == 1:
            violation = checks[kind]["report"]["violation"]
            self.assertEqual((violation["step"], violation["observed"]["state"]), (4, "unknown"))

    def test_skipped_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.bundle = Path(tmp) / "manifest"
            self.cwd = Path(tmp) / "caller"
            self.bundle.mkdir()
            self.cwd.mkdir()
            # Keep the first root contract including structure and meta, with
            # its spec at the same relative path inside the disposable bundle.
            root = (REPO / "xiryu-contract.toml").read_text(encoding="utf-8")
            self.contract = "[[contract]]".join(root.split("[[contract]]")[:2])
            self.assertIn('name = "api_audit_evidence"', self.contract)
            api = Path("scripts/api_audit")
            (self.bundle / api).mkdir(parents=True)
            shutil.copy(REPO / api / "evidence.dsl", self.bundle / api)
            for name in ["obs.toml", "plan.json"]:
                shutil.copy(HERE / name, self.bundle)
            driver = self.cwd / "driver.py"
            code = (HERE / "driver.py").read_text(encoding="utf-8")
            driver.write_text('from pathlib import Path\nPath(__file__).with_name("started").touch()\n'
                              + code, encoding="utf-8")
            shutil.copy(REPO / "examples/conformance/payment/stdio_driver.py", self.cwd)
            impl = self.cwd / "evidence.py"
            source = (REPO / api / "evidence.py").read_bytes()
            digest = hashlib.sha256(source).hexdigest()
            print("evidence.py SHA-256:", digest)
            if digest not in (HERE / "README.md").read_text(encoding="utf-8"):
                print("Source differs from the recorded run", file=sys.stderr)
            original = source.decode("utf-8")
            impl.write_text(original, encoding="utf-8")
            start = time.perf_counter()
            success, baseline = self.reuse(impl)
            print(f"existing test: {time.perf_counter() - start:.3f}s")
            self.assertTrue(success)
            # Check both fixtures invoke decide with identical inputs, separately
            # from timing. The actual gates below still use the real dependencies.
            audit = Mock()
            with patch.dict(sys.modules, {"evidence": audit, "stdio_driver": Mock()}):
                runpy.run_path(str(HERE / "driver.py"))["Decision"]().reset()
            audit.decide.assert_called_once_with(*self.decision_args)
            self.freeze(baseline)
            self.gate(0, live=False, measure=True)
            self.gate(0, measure=True)
            # Only the caller has driver.py. Changing cwd breaks the relative
            # argument, and an absolute argument repairs it without moving data.
            self.gate(2, cwd=self.bundle)
            self.gate(0, cwd=self.bundle, command=driver)

            target = 'finish("all_unrun", "skipped")'
            self.assertEqual(original.count(target), 1)
            impl.write_text(original.replace(target, 'finish("all_unrun", "unknown")'), encoding="utf-8")
            success, changed = self.reuse(impl)
            self.assertFalse(success)
            self.assertEqual(changed["trace"], baseline["trace"])
            self.assertEqual(changed["status"], "unknown")
            self.gate(0, live=False)
            self.gate(1)

            impl.write_text(original, encoding="utf-8")
            self.assertEqual(self.reuse(impl), (True, baseline))
            self.gate(0)


if __name__ == "__main__":
    unittest.main()
