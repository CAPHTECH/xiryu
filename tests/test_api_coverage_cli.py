"""Public API review at the delegated test source boundary (#527)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

EXAMPLE = REPO / "examples/api/coverage"


@requires_kernel
@requires_cadical
class ApiCoverageCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.model = EXAMPLE / "model.dsl"
        self.source = Path(tmp.name) / "client.py"

    def scan(self, *args, code=3, source=None, result=None):
        proc = run_xiryu("test", "source", "--api-coverage", "--domain", "protocol",
                         "--source", str(source or self.source), *args,
                         str(self.model), str(EXAMPLE / "obs.toml"))
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        if code == 2:
            self.assertFalse(proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)
            return
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-api-coverage/v1")
        self.assertEqual(doc["result"], result or ("COVERAGE_INSUFFICIENT" if code else "CALLS_OBSERVED"))
        return {op["symbol"]: op for op in doc["operations"]}

    def test_static_never_imports_and_keeps_alias_siblings(self):
        self.source.write_text("""raise RuntimeError("not executable")
class ValuesView:
    if True:
        def count(self, n): ...
    else:
        def count(self, n): ...
class Dict:
    def __ior__(self, other): ...
""")
        rows = self.scan("--operation", "ValuesView.count=submit")
        self.assertEqual(rows["ValuesView.count"]["status"], "NOT_MEASURED")
        self.assertEqual(rows["Dict.__ior__"]["status"], "UNMODELED")

    def test_guide(self):
        path = EXAMPLE / "queue.py"
        rows = self.scan("--structure", "--probe-python", sys.executable, "--driver", str(path),
                         "--operation", "Queue.enqueue=submit", source=path)
        self.assertEqual({k: v["status"] for k, v in rows.items()},
                         {"Queue.enqueue": "OBSERVED", "Queue.count": "UNMODELED",
                          "Queue.__ior__": "UNMODELED"})

    def test_conditional_calls(self):
        self.model = self.source.with_suffix(".dsl")
        self.model.write_text("mode induction\nsteps 2\nflags saved\ninit not saved\n"
                              "action submit: true => not next.saved\ninvariant true\n")
        for call, outcome, status in (("submit()", "applied", "OBSERVED"),
                                      ("submit()", "rejected", "REJECTED_ONLY"),
                                      ("pass", "applied", "UNEXERCISED")):
            with self.subTest(status=status):
                self.source.write_text(f"""if False:
    def submit(): raise ValueError
else:
    def submit(): pass
def reset(): pass
def step(action):
    {call}
    return "{outcome}", None
def snapshot(): return {{"saved": False}}
""")
                rows = self.scan("--structure", "--probe-python", sys.executable,
                                 "--driver", str(self.source), code=0 if status == "OBSERVED" else 3)
                self.assertEqual(rows["submit"]["status"], status)

    def test_all_called_does_not_clear_structural_failure(self):
        # One-way submit leaves no next action. Preserve strict audit feedback.
        self.source.write_text("""def submit(): pass
def reset(): pass
def step(action):
    submit()
    return "applied", None
def snapshot(): return {"saved": True}
""")
        rows = self.scan("--structure", "--probe-python", sys.executable,
                         "--driver", str(self.source), result="REVIEW_REQUIRED")
        self.assertEqual(rows["submit"]["status"], "OBSERVED")

    def test_errors_before_driver_start(self):
        marker = self.source.with_suffix(".started")
        self.source.write_text(f"open({str(marker)!r}, 'w').close()\ndef submit(): pass\n")
        for invalid in (("--operation", "submit=missing"), ("--language", "rust"),
                        ("--propose", str(marker))):
            self.scan("--structure", "--probe-python", sys.executable,
                      "--driver", str(self.source), *invalid, code=2)
            self.assertFalse(marker.exists())

    def test_getter_and_setter_are_separate(self):
        for write in (False, True):
            self.source.write_text(f"""class State:
    @property
    def saved(self): return False
    @saved.setter
    def saved(self, flag): pass
def reset(): pass
def step(action):
    obj = State()
    current = obj.saved
    {"obj.saved = True" if write else "pass"}
    return "applied", None
def snapshot(): return {{"saved": False}}
""")
            rows = self.scan("--structure", "--driver", str(self.source),
                             "--probe-python", sys.executable,
                             "--operation", "State.saved=submit",
                             "--operation", "State.saved[setter]=submit",
                             result="REVIEW_REQUIRED" if write else "COVERAGE_INSUFFICIENT")
            self.assertEqual(rows["State.saved"]["status"], "OBSERVED")
            self.assertEqual(rows["State.saved[setter]"]["status"],
                             "OBSERVED" if write else "UNEXERCISED")

    def test_separate_driver_and_probe_opt_in(self):
        self.source.write_text("def reset(): pass\n")
        driver = self.source.with_name("driver.py")
        driver.write_text("raise AssertionError('must not run')\n")
        self.assertIn("reset", self.scan("--driver", str(driver)))
        self.scan("--probe-python", sys.executable, "--driver", str(driver), code=2)

    def test_driver_imports_source(self):
        self.source.write_text("def reset(): pass\n")
        driver = self.source.with_name("driver.py")
        driver.write_text("""import client
def reset(): pass
def snapshot(): return {"saved": False}
def step(action):
    client.reset()
    return "applied", None
""")
        rows = self.scan("--driver", str(driver), "--structure", "--probe-python", sys.executable,
                         "--operation", "reset=submit", result="REVIEW_REQUIRED")
        self.assertEqual(rows["reset"]["status"], "OBSERVED")

    def test_inherited_call_does_not_identify_receiver(self):
        self.source.write_text("""class Parent:
    def submit(self): pass
class Child(Parent): pass
def reset(): pass
def snapshot(): return {"saved": True}
def step(action):
    Child().submit()
    return "applied", None
""")
        flags = ("--driver", str(self.source), "--structure", "--probe-python", sys.executable)
        plain = self.scan(*flags, result="REVIEW_REQUIRED")
        self.assertEqual(list(plain), ["Parent.submit"])
        rows = self.scan(*flags, "--include-inherited")
        self.assertEqual(rows["Parent.submit"]["status"], "OBSERVED")
        self.assertEqual(rows["Child.submit"]["origin"], "inherited_candidate")
        self.assertEqual(rows["Child.submit"]["status"], "NOT_MEASURED")
        self.assertEqual(rows["Child.submit"]["observed_via"], [])
