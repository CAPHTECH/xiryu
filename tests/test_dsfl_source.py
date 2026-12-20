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

    def test_structure_static_keeps_driver_inert(self):
        self.source.write_text("""raise RuntimeError("no import")
class Buffer:
    def __setitem__(self, index, value):
        if isinstance(index, slice):
            return value[0]
    def submit(self): pass
""")
        self.assertEqual([op["symbol"] for op in self.scan(rc=0)], ["Buffer.submit"])
        op, submit = self.scan("--structure", "--driver", self.source)
        self.assertEqual(op["missing_action"]["name"], "__setitem__")
        self.assertIn("start > stop", op["review_inputs"])
        self.assertEqual([(s["parameter"], s["kind"]) for s in op["boundary_sites"]],
                         [("index", "slice"), ("value", "endpoint")])
        self.assertNotIn("dispatch", submit)
        self.scan("--probe-python", sys.executable, rc=2)
        self.scan("--structure", "--watch-sequence", "data", rc=2)
        self.scan("--structure", "--probe-python", sys.executable, rc=2)

    def probe(self, text, *args, code=3):
        self.source.write_text(text)
        fixture = REPO/"research/oss-blind/sorted"
        p = subprocess.run([native_xiryu(), "test", "source", "--domain", "protocol",
                            "--structure", "--source", self.source, "--driver", self.source,
                            "--probe-python", sys.executable, *args,
                            fixture/"model.dsl", fixture/"obs.toml"],
                           text=True, capture_output=True, timeout=30)
        self.assertEqual(p.returncode, code, p.stderr)
        if code == 2:
            self.assertFalse(p.stdout)
            return p.stderr
        if "--propose" in args:
            folder = args[args.index("--propose")+1]
            self.assertEqual(p.stdout, (folder/"review.md").read_text(encoding="utf-8"))
            return dict(json.loads((folder/"source.json").read_bytes()), proposals=json.loads((folder/"report.json").read_bytes()))
        return json.loads(p.stdout)

    BUFFER = """class Buffer(list):
    def extend(self, values): super().extend(values)
    def update(self, values): super().extend(values)
    def __setitem__(self, key, value): super().__setitem__(key, value)

data = Buffer()
def reset(): data.clear()
def step(action):
    if action == "fill": data[:] = [1, 2, 3]
    elif action == "extend": data.update([7])
    elif action == "clear": data.clear()
    elif action == "trim": data[1:0] = []
    elif action == "drop_first": data.pop(0)
    else: data.pop(len(data)//2)
    return "applied", None

def snapshot():
    return dict(populated=bool(data), inconsistent=False)
"""

    def test_structure_dispatch_laws_and_replay(self):
        text = self.BUFFER + f"""
import sys
sys.path.insert(0, {str(REPO/"examples/conformance/payment")!r})
from stdio_driver import serve
serve(reset, step, snapshot)
"""
        doc = self.probe(text, "--watch-sequence", "data")
        self.assertEqual(doc["structure"]["result"], "FAIL")
        self.assertEqual(doc["operations"][0]["dispatch"], "not_observed")
        probe = doc["probe"]
        self.assertEqual(probe["calls"]["extend"], ["Buffer.update"])
        self.assertEqual(probe["compared"], 12)
        self.assertFalse(probe["rejected"])
        gaps = {tuple(row["actions"]): row for row in probe["differences"]}
        self.assertIn(("drop_middle", "extend"), gaps)
        self.assertNotIn(("fill", "fill"), gaps)
        left, right = gaps["extend", "extend"]["cases"]
        self.assertEqual([probe["traces"][i][-1]["state"]["length"] for i in [left, right]], [4, 5])
        self.assertEqual(probe["traces"][left][-1]["calls"]["Buffer.update"], ["nonempty"])
        path = self.source.with_suffix(".json")
        path.write_text(json.dumps(probe["plan"]))
        import shlex
        p = REPO/"research/oss-blind/sorted"
        replay = subprocess.run([native_xiryu(), "conformance", "--domain", "protocol",
                                 p/"model.dsl", p/"obs.toml", "--plan", path, "--check-properties",
                                 "--cmd", shlex.join([sys.executable, "-B", str(self.source)])],
                                capture_output=True, timeout=30)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertIn(b"CONFORMS", replay.stdout)

    def test_structure_alias_rejection_and_limits(self):
        doc = self.probe(self.BUFFER.replace("data.update([7])", 'return "rejected", None'),
                         "--operation", "Buffer.__setitem__=trim")
        self.assertEqual(doc["operations"][0]["dispatch"], "observed")
        self.assertIn("start > stop", doc["operations"][0]["observed_inputs"])
        probe = doc["probe"]
        self.assertTrue(probe["rejected"])
        self.assertLess(probe["compared"], 12)
        self.assertFalse(probe["differences"])
        self.assertTrue(any("start > stop" in e.get("calls", {}).get("Buffer.__setitem__", [])
                            for trace in probe["traces"] for e in trace))
        self.assertIn("driver probe failed", self.probe(self.BUFFER, "--watch-sequence", "absent", code=2))
        self.assertIn("differ", self.probe(self.BUFFER.replace("bool(data)", "__import__('os').getpid()"), code=2))

    def test_propose_and_replay_against_omission(self):
        p = REPO/"research/oss-blind/sorted"
        req = p/"required.txt"
        inputs = [p/"model.dsl", p/"obs.toml", req]
        before = [path.read_bytes() for path in inputs]
        out = self.source.parent/"review"
        doc = self.probe(self.BUFFER, "--watch-sequence", "data", "--propose", out, "--req", req)
        self.assertEqual([path.read_bytes() for path in inputs], before)
        self.assertEqual(self.source.read_text(), self.BUFFER)
        report = doc["proposals"]
        self.assertEqual(report, json.loads((out/"report.json").read_bytes()))
        self.assertEqual(report["baseline"]["requirements"], "CONFORMS")
        self.assertFalse(report["truncated"])
        drafts = {r["symbol"]: r for r in report["drafts"]}
        self.assertEqual(drafts["Buffer.__setitem__"]["boundary"], "reversed_bounds")
        self.assertEqual(drafts["Buffer.extend"]["finding"], "not_observed")
        self.assertIn("empty_iterable", drafts["Buffer.extend"]["requirement"])
        rows = report["candidates"]
        self.assertTrue(all(r["status"] == "review" for r in rows), rows)
        self.assertTrue(any(r["kind"] == "sequence" for r in rows))
        first = rows[0]
        self.assertEqual(first["kind"], "parity")
        folder = out/first["directory"]
        self.assertEqual(first["probes"], "CONFORMS")
        self.assertEqual(first["structure"], "FAIL")
        self.assertIn("review_odd_length", (folder/"model.dsl").read_text())
        self.assertIn("invariant not inconsistent", (folder/"model.dsl").read_text())
        self.assertTrue((folder/"required.txt").read_text().startswith(req.read_text().rstrip()))
        self.assertIn("capability review_path_0:", (folder/"required.txt").read_text())
        self.assertEqual(json.loads((folder/"probes.json").read_bytes())["cases"], doc["probe"]["plan"]["cases"])
        self.source.write_text(self.BUFFER.replace("data.update([7])", "pass"))
        for record, spec, plan, code in ((report["baseline"], p, out, 0), (first, folder, folder, 1)):
            proc = subprocess.run([native_xiryu(), "conformance", "--domain", "protocol",
                                   spec/"model.dsl", spec/"obs.toml", "--plan", plan/"probes.json",
                                   "--cmd", record["command"], "--check-properties", "--json"],
                                  capture_output=True, timeout=30)
            self.assertEqual(proc.returncode, code, proc.stderr)
            if code:
                self.assertEqual(json.loads(proc.stdout)["violation"]["reason_code"], "EFFECT_MISMATCH")
        self.probe(self.BUFFER, "--propose", out, code=2)
        self.assertEqual(report, json.loads((out/"report.json").read_bytes()))

    def test_proposal_limits(self):
        self.scan("--propose", self.source.parent/"output", rc=2)
        self.scan("--req", EXAMPLE/"required.txt", rc=2)
        out = self.source.parent/"collision"
        req = self.source.with_suffix(".txt")
        req.write_text("capability review_path_0: fill")
        self.assertIn("generated name", self.probe(self.BUFFER, "--req", req, "--propose", out, code=2))
        self.assertFalse(out.exists())
        # Rejected required steps invalidate the baseline.
        self.probe(self.BUFFER.replace("data.update([7])", 'return "rejected", None'),
                   "--propose", out, code=2)
        self.assertFalse((out/"report.json").exists())

    def test_witness_length(self):
        out = self.source.parent/"length"
        text = self.BUFFER.replace("data.update([7])", "data.update([7, 7])")
        report = self.probe(text, "--propose", out, "--watch-sequence", "data")["proposals"]
        row, = [r for r in report["candidates"] if r.get("kind") == "length"]
        rule = json.loads((out/row["directory"]/"rule.json").read_bytes())
        self.assertEqual(rule["minimum"], 6)
        self.assertEqual(row["status"], "review")

    def test_feedback_loop(self):
        fixture = REPO/"research/structure-review"
        app = fixture/"app/buffer.py"
        out = self.source.parent/"feedback"
        candidate = self.source.parent/"count"
        candidate.mkdir()
        for name in ("model.dsl", "obs.toml", "required.txt"):
            (candidate/name).write_bytes((fixture/"count"/name).read_bytes())
        (candidate/"driver.py").write_text("raise AssertionError('do not run proposal code')")
        cmd = [native_xiryu(), "test", "source", "--domain", "protocol", "--structure",
               "--probe-python", sys.executable, "--source", app, "--driver", app,
               "--watch-sequence", "data", "--req", fixture/"required.txt",
               "--candidate", candidate, fixture/"model.dsl", fixture/"obs.toml"]

        def evaluate(folder, *extra):
            proc = subprocess.run([*cmd, "--propose", folder, *extra], timeout=60, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            self.assertEqual(proc.stdout, (folder/"review.md").read_text(encoding="utf-8"))
            self.assertLess(len(proc.stdout), 1800)
            self.assertNotIn('"traces"', proc.stdout)
            return json.loads((folder/"report.json").read_bytes())

        report = evaluate(out, "--project", app.parent, "--function", "put")
        self.assertEqual(report["candidates"][0]["status"], "unconfirmed")
        self.assertIn("fill step 4", report["candidates"][0]["reason"])
        self.assertEqual(report["alternative"]["check"], "VERIFIED")
        self.assertEqual(report["alternative"]["replay"], "CONFORMS")
        self.assertEqual(report["alternative"]["structure"], "FAIL")
        self.assertEqual(report["mutations"]["scores"], {"baseline": 0, "alternative": 1})
        self.assertEqual(report["mutations"]["added"], ["m1", "m2"])
        self.assertEqual(report["mutations"]["lost"], [])
        original = json.loads((out/"combined.json").read_bytes())
        revised = json.loads((out/"alternative/combined.json").read_bytes())
        self.assertEqual(original["cases"][-8:], revised["cases"][-8:])
        self.assertEqual(revised["cases"][0]["requirement"], "fill")
        path = candidate/"model.dsl"
        path.write_text(path.read_text().replace("size < 3", "size < 2").replace("size >= 3", "size >= 2"))
        failed = evaluate(out.parent/"wrong")
        self.assertEqual(failed["alternative"]["status"], "unconfirmed")
        self.assertIn("fill step 3", failed["alternative"]["reason"])

    def test_iteration_and_contract_review(self):
        fixture = REPO/"research/structure-review"
        app = fixture/"app/buffer.py"
        candidate = self.source.parent/"candidate"
        candidate.mkdir()
        model = candidate/"model.dsl"
        obs = candidate/"obs.toml"
        req = candidate/"required.txt"
        good = (fixture/"count/model.dsl").read_text()
        model.write_text(good)
        obs.write_bytes((fixture/"count/obs.toml").read_bytes())
        req.write_bytes((fixture/"count/required.txt").read_bytes())
        cli = [native_xiryu(), "test", "source"]

        def evaluate(name, *flags, code=3):
            out = self.source.parent/name
            proc = subprocess.run([*cli, "--domain", "protocol", "--structure", "--probe-python", sys.executable,
                                   "--source", app, "--driver", app, "--watch-sequence", "data",
                                   "--req", fixture/"required.txt", "--candidate", candidate, "--propose", out,
                                   fixture/"model.dsl", fixture/"obs.toml", *flags],
                                  capture_output=True, timeout=60, text=True)
            self.assertEqual(proc.returncode, code, proc.stderr)
            if code == 3:
                return json.loads((out/"report.json").read_bytes())
            self.assertFalse((out/"report.json").exists())

        mutations = ["--project", app.parent, "--function", "put"]
        first = evaluate("one", *mutations)
        self.assertEqual(first["alternative"]["preservation"], {"status": "preserved", "pairs": 5})
        one = self.source.parent/"one"
        previous = ["--previous", one]
        evaluate("invalid", *previous, code=2)
        req.unlink()
        model.write_bytes((fixture/"model.dsl").read_bytes())
        obs.write_bytes((fixture/"obs.toml").read_bytes())
        second = evaluate("two", *previous, *mutations)
        self.assertEqual(second["history"][0], first["history"][0])
        self.assertEqual(second["history"][1]["delta"]["lost"], ["m1", "m2"])
        self.assertEqual(second["history"][1]["removed_requirements"], ["capability refill: put -> clear -> put"])
        self.assertEqual(first, json.loads((one/"report.json").read_bytes()))
        obs.write_bytes((fixture/"count/obs.toml").read_bytes())
        model.write_text(good.replace("invariant not (present and cleared)", ""))
        weakened = evaluate("weaker")["alternative"]
        self.assertEqual(weakened["status"], "unconfirmed")
        self.assertEqual(weakened["preservation"]["properties"], ["invariant not (present and cleared)"])
        model.write_text(good.replace("action put: true", "action put: size < 3"))
        blocked = evaluate("blocked")["alternative"]
        self.assertEqual(blocked["preservation"]["path"], ["put"]*4)
        self.assertFalse(blocked["preservation"]["enabled_after"])
        model.write_text(good)
        obs.write_text((fixture/"count/obs.toml").read_text().replace("$.present", "$.different"))
        remapped = evaluate("remapped")["alternative"]
        self.assertEqual(remapped["preservation"]["observations"], ["present"])

        def read(*args, code=0):
            proc = subprocess.run([*cli, "--read-review", one, *args], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, code, proc.stderr)
            return proc.stdout

        short = read("--chars", "100")
        self.assertLessEqual(len(short), 100)
        self.assertIn("--offset 55", short)
        self.assertEqual(short[:55] + read("--offset", "55", "--chars", "5000"), (one/"review.md").read_text())
        self.assertIn("snapshot", read("--focus", "trace/0"))
        self.assertIn("EFFECT_MISMATCH", read("--focus", "mutation/m1"))
        self.assertIn("preserved", read("--focus", "history"))
        read("--focus", "trace/999", code=2)
