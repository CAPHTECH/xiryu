"""Static suggestions are review material and never execute the application."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from native_cli import native_xiryu
from helpers import REPO, requires_cadical, requires_kernel

EXAMPLE = REPO/"research/observation/outbox"


@requires_kernel
@requires_cadical
class SourceReview(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name)/"subject.py"

    def scan(self, *options, rc=3, source=None, obs="initial.toml", spec="initial.dsl"):
        p = subprocess.run([native_xiryu(), "test", "source",
                            "--domain", "protocol", "--source", source or self.source,
                            *options, EXAMPLE/spec, EXAMPLE/obs], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(p.returncode, rc, p.stdout+p.stderr)
        if rc == 2:
            self.assertFalse(p.stdout)
            self.assertNotIn("Traceback", p.stderr)
            return p.stderr
        report = json.loads(p.stdout)
        self.assertEqual(report["schema"], "xiryu-source-review/v1")
        return report["operations"]

    def test_duplicate_operations_are_ambiguous(self):
        self.source.write_text("def send(): pass\ndef send(): pass\n")
        self.assertIn("duplicate Python operation send", self.scan(rc=2))

    def test_declared_hidden_and_absent(self):
        service = EXAMPLE/"service.py"
        op, = self.scan(source=service)
        self.assertNotIn("missing_action", op)
        saved, queued, receipt = [s["candidates"][0] for s in op["signals"]]
        self.assertEqual(saved["review"], "check_semantics")
        self.assertEqual(queued["review"], "declare_state")
        self.assertEqual(queued["boolean_example"], "flags queued")
        self.assertEqual(receipt["review"], "observe_hidden")
        self.assertEqual(receipt["mapping_example"], {"receipt": "$.receipt"})
        after, = self.scan(source=service, spec="model.dsl", obs="reviewed.toml")
        self.assertTrue(all(s["candidates"][0]["review"] == "check_semantics" for s in after["signals"]))

    def test_aliases_methods_and_nested_scopes(self):
        self.source.write_text("""raise RuntimeError("must not import")
class Orders:
    async def send(self):
        def inner():
            return 123
        self.count += 1
        self.data[0] = 7
        return self.count
    def cancel(self):
        return None
""")
        send, cancel = self.scan("--operation", "Orders.send=submit", "--operation", "Orders.cancel")
        self.assertNotIn("missing_action", send)
        self.assertEqual([(s["kind"], s["lines"]) for s in send["signals"]],
                         [("write", [6]), ("write", [7]), ("return", [8])])
        self.assertEqual(send["signals"][-1]["target"], "self.count")
        self.assertEqual(send["signals"][-1]["candidates"][0]["review"], "instrument_driver")
        self.assertEqual(cancel["missing_action"]["capability_example"], "capability review_cancel: cancel")
        self.assertEqual(cancel["signals"], [])

    def test_separate_driver_and_renamed_field(self):
        self.source.write_text("def submit():\n    return 7\n")
        driver = self.source.with_name("driver.py")
        driver.write_text("""def step(action):
    result = submit()
def snapshot():
    return {"accepted": result == 7}
""")
        obs = self.source.with_suffix(".toml")
        obs.write_text((EXAMPLE/"initial.toml").read_text().replace("$.saved", "$.accepted"))
        op, = self.scan("--driver", driver, obs=obs)
        self.assertEqual(op["signals"][0]["candidates"][0],
                         dict(snapshot_key="accepted", field="saved", review="check_semantics"))

    def test_python_report_compatibility_and_explicit_language(self):
        self.source = self.source.with_suffix(".txt")
        self.source.write_bytes((EXAMPLE/"service.py").read_bytes())
        self.assertIn("unknown source extension", self.scan(rc=2))
        original = json.loads((EXAMPLE/"source-review.json").read_text())
        self.assertEqual(self.scan("--language", "python"), original["operations"])

    def test_errors_and_no_hints(self):
        self.source.write_text("def submit(): pass")
        self.assertEqual(self.scan(rc=0)[0]["signals"], [])
        self.assertIn("unknown DSFL", self.scan("--operation", "submit=typo", rc=2))
        self.assertIn("unknown Python", self.scan("--operation", "typo", rc=2))
        self.source.write_text("def broken(")
        self.scan(rc=2)
