"""Static suggestions are review material and never execute the application."""
import json
import shlex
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
        update = next(op for op in doc["operations"] if op["symbol"] == "Buffer.update")
        self.assertIn("missing_action", update)
        decision = doc["proposals"]["diagnosis"]["decision"]
        self.assertEqual(decision["reasons"], [])
        self.assertFalse(decision["auto_adopt"])
        self.assertIn("Decision review · manual review required · --focus decision or gaps",
                      (out/"review.md").read_text(encoding="utf-8"))
        self.assertEqual(update["observed_via"], ["extend"])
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
        self.assertEqual(first["retention"]["status"], "review")
        guard = second["retention"]
        self.assertEqual(guard["status"], "hold")
        self.assertEqual(guard["lost"], ["m1", "m2"])
        self.assertEqual(guard["lost_cases"][0]["requirement"], "refill")
        third = evaluate("three", "--previous", one.parent/"two", *mutations)
        self.assertEqual(third["history"][-1]["delta"]["lost"], [])
        self.assertEqual(third["retention"], guard)
        proc = subprocess.run([*cli, "--read-review", one.parent/"three", "--focus", "retention"],
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["compared_to"], 1)
        req.write_bytes((fixture/"count/required.txt").read_bytes())
        model.write_text(good)
        obs.write_bytes((fixture/"count/obs.toml").read_bytes())
        restored = evaluate("restored", "--previous", one.parent/"three", *mutations)
        self.assertEqual(restored["retention"]["status"], "review")
        self.assertEqual(restored["retention"]["reference"]["round"], 4)
        req.unlink()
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

    def driver_review(self, name, *args):
        fixture = REPO/"research/driver-review"
        app = fixture/"app"
        out = self.source.parent/name
        cmd = [native_xiryu(), "test", "source", "--structure", "--domain", "protocol",
               "--probe-python", sys.executable, "--source", app/"service.py", "--driver", app/"base.py",
               "--watch-sequence", "items", "--req", fixture/"required.txt", "--candidate", fixture/"proposal",
               "--candidate-driver", app/"expanded.py", "--propose", out, fixture/"model.dsl", fixture/"obs.toml"]
        proc = subprocess.run([*cmd, *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(proc.stdout, (out/"review.md").read_text(encoding="utf-8"))
        return json.loads((out/"report.json").read_bytes())

    def unit_gaps(self, name, app=None, proposal=None, candidate=True):
        f = REPO/"research/unit-gaps"
        app = app or f/"app"
        out = self.source.parent/name
        cmd = [native_xiryu(), "test", "source", "--structure", "--domain", "protocol",
               "--probe-python", sys.executable, "--source", app/"service.py", "--driver", app/"base.py",
               "--req", f/"required.txt", "--project", app, "--unit", "unit.py", "--unit-gaps",
               "--propose", out, f/"model.dsl", f/"obs.toml"]
        if candidate:
            cmd.extend(["--candidate", proposal or f/"proposal", "--candidate-driver", app/"expanded.py"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        return json.loads((out/"report.json").read_bytes())

    def aliased_tempdir(self):
        import os
        from unittest.mock import patch
        alias = self.source.parent/"alias"
        tmp = self.source.parent/"tmp"
        tmp.mkdir()
        if sys.platform == "win32":
            alias = tmp.parent/"tmp"/".."/"tmp"
        else:
            alias.symlink_to(tmp, target_is_directory=True)
        return patch.dict(os.environ, TMPDIR=str(alias))

    def test_unseen_definition_has_no_invented_action(self):
        import shutil
        app = self.source.parent/"app"
        shutil.copytree(REPO/"research/unit-gaps/app", app)
        with (app/"service.py").open("a") as out:
            out.write("\ndef untouched(): return 42\n")
        sample = self.unit_gaps("unseen", app=app, candidate=False)["unit_gaps"]
        self.assertIn(dict(api="untouched", kind="api", value="called", examples={}), sample["gaps"])
        hints = sample["guidance"]["baseline"]
        self.assertEqual(hints["actions"], [])
        self.assertEqual(hints["pairs"], [["one", "one"]])

    def test_unit_guidance_reaches_order_sensitive_failure(self):
        import shlex
        import shutil
        root = self.source.parent
        f = REPO/"research/unit-gaps"
        review = root/"review"
        sample = self.unit_gaps("review")["unit_gaps"]
        self.assertEqual(sample["guidance"]["alternative"]["actions"], ["negative", "zero"])
        self.assertIn(["negative", "zero"], sample["guidance"]["alternative"]["pairs"])
        alt = review/"alternative"
        app = root/"app"
        shutil.copytree(f/"app", app)
        # Introduce one stateful implementation fault after sampling the original.
        service = app/"service.py"
        service.write_text(service.read_text() + """
original = take
previous = None
def take(stream, limit):
    global previous
    before, previous = previous, limit
    if before == -1 and limit == 0:
        next(stream)
    return original(stream, limit)
""")
        base = app/"base.py"
        base.write_text("import service\n" + base.read_text().replace(
            "def reset():", "def reset():\n    service.previous = None"))
        command = shlex.join([sys.executable, "-B", str(REPO/"scripts/source_review/witness.py"),
                              str(alt/"rule.json"), str(app/"expanded.py")])

        def run(name, expected, *flags, seed=4):
            out = root/name
            proc = subprocess.run([native_xiryu(), "test", "triage", "--domain", "protocol",
                alt/"model.dsl", alt/"obs.toml", "--cmd", command, "--out", out,
                "--seed", str(seed), "--runs", "1", "--depth", "3", *flags],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, expected, proc.stderr + proc.stdout)
            if expected == 2:
                self.assertFalse((out/"findings.json").exists())
                return
            return json.loads((out/f"seed-{seed}/report.json").read_bytes())

        flags = ["--unit-review", review, "--arm", "alternative"]
        control = run("control", 0)
        self.assertNotIn("unit", control["coverage"]["guidance"])
        guided = run("guided", 1, *flags)
        self.assertEqual(guided["violation"]["reason_code"], "EFFECT_MISMATCH")
        self.assertEqual(guided["pbt"]["shrink"]["status"], "reproduced")
        self.assertEqual(guided["plan"]["document"]["cases"][0]["steps"],
                         [dict(action="negative"), dict(action="zero")])
        stats = guided["coverage"]["guidance"]["unit"]
        # Seed 4 chooses zero through ordinary coverage. Only count explicit priorities.
        self.assertEqual(stats["pair_requests"], 0)
        self.assertEqual(stats["untried_state_actions"], 2)
        self.assertTrue(stats["examples"])
        run("other-control", 0, seed=7)
        successor = run("successor", 1, *flags, seed=7)
        self.assertEqual(successor["coverage"]["guidance"]["unit"]["pair_requests"], 1)
        self.assertEqual(successor["pbt"]["shrink"]["status"], "reproduced")
        def read(name, focus, rc=0):
            proc = subprocess.run([native_xiryu(), "test", "source", "--read-review", review,
                                   "--triage", root/name, "--focus", focus, "--chars", "5000"],
                                  capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, rc, proc.stderr + proc.stdout)
            if rc == 0:
                return json.loads(proc.stdout)

        original = (review/"report.json").read_bytes()
        app.rename(root/"offline")  # All lookups below must work offline.
        self.assertEqual(read("control", "findings")["reproduced"], 0)
        summary = read("guided", "findings")
        self.assertEqual((summary["arm"], summary["decision"], summary["exit_code"]),
                         ("alternative", "hold", 1))
        self.assertEqual(summary["findings"][0]["id"], "F1")
        detail = read("guided", "finding/F1")
        self.assertEqual(detail["actions"], ["negative", "zero"])
        self.assertTrue(detail["observed"]["consumed"])
        self.assertIn(["take", "argument/limit", "zero"], [g["target"] for g in detail["related_by_action"]])
        read("guided", "finding/F99", 2)
        self.assertEqual(original, (review/"report.json").read_bytes())
        index = root/"guided/findings.json"
        broken = json.loads(index.read_bytes())
        broken["findings"][0]["key"][0] = "OTHER"
        index.write_text(json.dumps(broken))
        read("guided", "finding/F1", 2)
        broken["inputs"]["spec"] = "changed"
        index.write_text(json.dumps(broken))
        read("guided", "findings", 2)
        (root/"offline").rename(app)
        run("wrong-arm", 2, "--unit-review", review)
        run("random", 2, *flags, "--pbt-strategy", "random")
        (review/"report.json").write_text('{"unit_gaps":{"status":"unknown"}}')
        run("unknown", 2, *flags)

    def test_unit_calls_with_aliased_tempdir(self):
        with self.aliased_tempdir():
            report = self.unit_gaps("alias-review", candidate=False)
        self.assertEqual(report["unit_gaps"]["status"], "sampled")

    def test_sampled_unit_calls_and_effects(self):
        first = self.unit_gaps("first", candidate=False)
        report = self.unit_gaps("expanded")
        self.assertNotIn("mutations", report)
        self.assertEqual(report["unit_gaps"]["unit"], first["unit_gaps"]["unit"])
        self.assertEqual(report["unit_gaps"]["unit"]["calls"][0]["inputs"]["limit"], ["positive"])
        for key, doc in (("first", first), ("expanded", report)):
            sample = json.loads(subprocess.check_output([native_xiryu(), "test", "source", "--read-review",
                self.source.parent/key, "--focus", "unit-gaps", "--chars", "6000"]))
            gaps = {g["value"]: g["examples"] for g in sample["gaps"] if g["kind"] == "argument/limit"}
            self.assertEqual(set(gaps), {"negative", "zero"})
            self.assertEqual("alternative" in gaps["negative"], key == "expanded")
            self.assertIn("projection", {g["kind"] for g in doc["diagnosis"]["gaps"]})
        self.assertEqual(report["alternative"]["replay"], "CONFORMS")
        obs = report["alternative"]["driver_check"]["observations"]
        self.assertEqual(obs[0]["exception"], "ValueError")
        self.assertEqual(obs[0]["changed"], dict(rejection=True, consumption=False))
        self.assertEqual(obs[1]["changed"], {"return": True, "consumption": False, "state": False})
        self.assertIn("confirm_observation_contract", report["diagnosis"]["decision"]["reasons"])

    def test_observation_mismatch(self):
        import shutil
        proposal = self.source.parent/"proposal"
        shutil.copytree(REPO/"research/unit-gaps/proposal", proposal)
        sources = proposal/"sources.toml"
        original = sources.read_text()
        for key, old, new, reason in [
            ("exception", "ValueError", "TypeError", "API exception"),
            ("absent", '"consumed"', '"missing"', "missing observation"),
            ("duplicate", '"consumed"', '"rejected"', "distinct snapshot"),
            ("rejection", 'rejection = "rejected"', 'rejection = "failed"', "expected rejection"),
        ]:
            sources.write_text(original.replace(old, new))
            result = self.unit_gaps(key, proposal=proposal)
            self.assertEqual(result["alternative"]["status"], "unconfirmed")
            self.assertIn(reason, result["alternative"]["reason"])
            self.assertEqual(result["diagnosis"]["decision"]["status"], "hold")

    def test_unit_unknown_and_unexpected_exception(self):
        import shutil
        app = self.source.parent/"app"
        shutil.copytree(REPO/"research/unit-gaps/app", app)
        (app/"unit.py").write_text('print(\'{"status":"pass"}\')')
        result = self.unit_gaps("unmeasured", app=app, candidate=False)
        self.assertEqual(result["unit_gaps"]["status"], "unknown")
        self.assertIn("unmeasured_unit_calls", result["diagnosis"]["decision"]["reasons"])
        target = app/"service.py"
        target.write_text(target.read_text().replace("raise ValueError", "raise TypeError"))
        result = self.unit_gaps("wrong", app=app)
        self.assertEqual(result["alternative"]["status"], "unconfirmed")
        self.assertNotIn("replay", result["alternative"])

    def test_observable_input_consumption_blocks_candidate(self):
        import shutil
        app = self.source.parent/"app"
        shutil.copytree(REPO/"research/unit-gaps/app", app)
        service = app/"service.py"
        service.write_text(service.read_text().replace('raise ValueError', 'next(stream)\n        raise ValueError'))
        report = self.unit_gaps("consumed", app=app)
        alt = report["alternative"]
        self.assertTrue(alt["driver_check"]["observations"][0]["changed"]["consumption"])
        self.assertEqual(alt["status"], "unconfirmed")
        self.assertIn("EFFECT_MISMATCH", alt["reason"])
        self.assertEqual(report["diagnosis"]["decision"]["status"], "hold")

    def test_unit_sample_does_not_change_scores(self):
        app = REPO/"research/driver-review/app"
        flags = ("--project", app, "--unit", "unit.py", "--function", "extend", "--verify-target")
        plain = self.driver_review("plain", *flags)
        sampled = self.driver_review("sampled", *flags, "--unit-gaps")
        self.assertEqual(sampled["unit_gaps"]["status"], "sampled")
        for k in ("comparable", "excluded", "detected", "scores", "unit_comparison"):
            self.assertEqual(sampled["mutations"][k], plain["mutations"][k])

    def test_verified_budgeted_review(self):
        app = REPO/"research/driver-review/app"
        opts = ("--project", app, "--function", "extend", "--unit", "unit.py",
                "--verify-target", "--explain-survivors", "--max-rounds", "2")
        first = self.driver_review("verified", *opts)
        folder = self.source.parent/"verified"
        source = json.loads((folder/"source.json").read_bytes())
        site = next(o for o in source["operations"] if o["symbol"] == "extend")["boundary_sites"][0]
        self.assertEqual(site["coverage"]["missing"], ["equal", "above"])
        self.assertEqual(first["mutations"]["target_controls"]["status"], "passed")
        for row in first["mutations"]["variants"]:
            for arm in ("unit", "baseline", "alternative"):
                self.assertEqual(row[arm]["loaded_sha256"], row["sha256"])
        self.assertIn("unsupported_requirement", first["diagnosis"]["decision"]["reasons"])
        self.assertEqual(first["retention"]["reference"]["round"], 0)
        second = self.driver_review("verified2", *opts, "--previous", folder)
        self.assertEqual(second["retention"]["reference"], first["retention"]["reference"])
        reasons = second["diagnosis"]["decision"]["reasons"]
        self.assertIn("no_new_evidence", reasons)
        self.assertIn("budget_exhausted", reasons)
        cmd = [native_xiryu(), "test", "source", "--read-review", folder, "--focus"]
        key = json.loads(subprocess.check_output([*cmd, "gaps"]))[0]["id"]
        self.assertTrue(json.loads(subprocess.check_output([*cmd, "gap/"+key]))["hypotheses"])
        self.assertEqual(json.loads(subprocess.check_output([*cmd, "decision"]))["status"], "hold")

    def test_driver_evidence(self):
        app = REPO/"research/driver-review/app"
        report = self.driver_review("review", "--project", app, "--function", "extend", "--unit", "unit.py")
        alt = report["alternative"]
        self.assertEqual(alt["status"], "review", alt)
        self.assertEqual(alt["preservation"]["added"], ["empty", "oversized"])
        self.assertEqual(alt["sources"]["requirements"]["limits"]["kind"], "implementation")
        self.assertFalse(alt["sources"]["requirements"]["limits"]["verified"])
        check = alt["driver_check"]
        self.assertEqual(check["status"], "matched")
        self.assertEqual([r["length"] for r in check["bindings"]["empty"]], [1, 0])
        self.assertIn("length=2", check["bindings"]["oversized"][0]["inputs"][0]["values"])
        self.assertEqual(report["mutations"]["unit_comparison"]["alternative"],
                         dict(shared=["m2"], additional=["m1"], unit_only=[], missed=[], combined_score=1))
        gaps = [r["evidence"] for r in report["drafts"] if r["finding"] == "input_not_sampled"]
        self.assertEqual({g["parameter"] for g in gaps}, {"values"})
        self.assertEqual({g["before"]["length"] for g in gaps}, {0, 1})
        for focus in ("unit", "sources", "driver_check"):
            proc = subprocess.run([native_xiryu(), "test", "source", "--read-review", self.source.parent/"review",
                                   "--focus", focus, "--chars", "5000"], capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), report["mutations"]["unit_comparison"]
                             if focus == "unit" else alt[focus])

    def test_candidate_driver_regressions(self):
        app = REPO/"research/driver-review/app"
        src = (app/"expanded.py").read_text()
        extra = f"import sys\nsys.path.insert(0, {str(app)!r})\n"
        for n, (change, reason) in enumerate((
            ('\ndef snapshot(): return {"present": True}\n', "snapshot.present"),
            ('\nold = step\ndef step(a):\n    if a == "extend": return "rejected", None\n    return old(a)\n', "outcome"),
            ('\nold = step\ndef step(a):\n    if a == "extend": items.append(1); return "applied", None\n    return old(a)\n',
             "calls or inputs"),
        )):
            self.source.write_text(extra+src+change)
            row = self.driver_review(f"bad{n}", "--candidate-driver", self.source)["alternative"]
            self.assertEqual(row["status"], "unconfirmed")
            self.assertEqual(row["driver_check"]["reason"], reason)
        self.source.write_text(extra+src.replace("base.extend([1, 2])", "base.extend([])"))
        row = self.driver_review("wrong-input", "--candidate-driver", self.source)["alternative"]
        self.assertEqual(row["status"], "unconfirmed")
        self.assertIn("binding for oversized", row["reason"])
        self.assertEqual(row["driver_check"]["actual_inputs"], [{"values": ["empty", "length=0"]}])
        self.source.write_text(extra+src)
        first = self.driver_review("original-hooks")
        next_run = self.driver_review("delegating", "--candidate-driver", self.source,
                                      "--previous", self.source.parent/"original-hooks")
        self.assertEqual(next_run["history"][0], first["history"][0])
        self.assertEqual(next_run["history"][1]["driver_check"], "matched")
        self.assertNotEqual(next_run["history"][0]["candidate_driver"], next_run["history"][1]["candidate_driver"])

    def test_continuation_after_new_action(self):
        original = REPO/"research/driver-review/proposal"
        folder = self.source.parent/"proposal"
        folder.mkdir()
        for path in original.iterdir():
            (folder/path.name).write_bytes(path.read_bytes())
        spec = folder/"model.dsl"
        text = spec.read_text().replace("flags present", "flags stuck, present").replace("init not", "init not stuck and not")
        text = text.replace("empty: true =>", "empty: true => next.stuck and").replace("extend: true", "extend: not stuck")
        spec.write_text(text)
        obs = folder/"obs.toml"
        obs.write_text(obs.read_text().replace('["cleared"]', '["cleared", "stuck"]'))
        row = self.driver_review("stuck", "--candidate", folder)["alternative"]
        self.assertEqual(row["status"], "unconfirmed")
        self.assertEqual(row["preservation"]["path"], ["empty", "extend"])
        spec.write_bytes((original/"model.dsl").read_bytes())
        obs.write_bytes((original/"obs.toml").read_bytes())
        path = folder/"sources.toml"
        path.write_text('[bindings]\nempty="extend"\noversized="extend"\n')
        row = self.driver_review("anonymous", "--candidate", folder)["alternative"]
        self.assertEqual(row["sources"]["requirements"]["limits"]["kind"], "hypothesis")
        path.write_text('[bindings]\nempty="extend"\noversized="extend"\n[requirements.limits]\nkind="user"')
        row = self.driver_review("no-ref", "--candidate", folder)["alternative"]
        self.assertIn("missing reference", row["reason"])
        self.assertEqual(row["status"], "unconfirmed")

    def test_survivor_excerpts_and_score_isolation(self):
        app = REPO/"research/driver-review/app"
        flags = ["--project", app, "--function", "extend", "--unit", "unit.py", "--operation", "clear"]
        original = self.driver_review("plain", *flags)
        out = self.source.parent/"explain"
        with self.aliased_tempdir():
            result = self.driver_review("explain", *flags, "--explain-survivors")
        self.assertNotIn("explanations", original["mutations"])
        for key in ("scores", "detected", "comparable", "excluded", "unit_comparison"):
            self.assertEqual(result["mutations"][key], original["mutations"][key])
        self.assertEqual(result["priorities"], [])  # the alternative catches both
        self.assertNotIn("m2", result["mutations"]["explanations"])

        def focus(key):
            p = subprocess.run([native_xiryu(), "test", "source", "--read-review", out,
                                "--focus", key, "--chars", "50000"], capture_output=True, timeout=10)
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)

        info = focus("survivor/m1")
        self.assertEqual(info["symbol"], "extend")
        self.assertEqual(info["arms"]["baseline"]["infection"], "no_difference_seen")
        self.assertEqual(info["arms"]["unit"]["reach"], "observed")
        self.assertEqual(focus("operation/extend")["symbol"], "extend")
        self.assertIn("len(values)", focus("code/m1")["6"])
        self.assertEqual(focus("conditions/m1")[0]["expression"], "items != [1]")
        self.assertEqual(focus("links/m1")["baseline"][0]["requirement"], "fill")
        self.assertEqual(focus("api/extend")[0]["id"], "m1")
        self.assertEqual(focus("requirement/fill")[0]["first"]["action"], "extend")
        self.assertEqual(focus("action/oversized")[0]["finding"], "failure_path")
        self.assertEqual(focus("priorities"), [])

    def test_explanation_stages(self):
        import shutil
        fixture = REPO/"research/driver-review"
        project = self.source.parent/"copy"
        shutil.copytree(fixture/"app", project)
        source = project/"service.py"
        source.write_text("""items = []

def extend(values):
    if len(values) < 1:
        pass
    if len(values) < 1:
        items.append(9)
    if not values and len(items) < 2:
        items.clear()
    items.extend(values)

def clear():
    items.clear()
""")
        out = self.source.parent/"stages"
        args = [native_xiryu(), "test", "source", "--domain", "protocol", "--structure",
                "--source", source, "--driver", project/"base.py", "--watch-sequence", "items",
                "--probe-python", sys.executable, "--req", fixture/"required.txt",
                "--project", project, "--function", "extend", "--propose", out, "--explain-survivors",
                fixture/"model.dsl", fixture/"obs.toml"]
        p = subprocess.run(args, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 3, p.stderr)
        result = json.loads((out/"report.json").read_bytes())
        rows = result["mutations"]["explanations"]
        masked = rows["m1"]["arms"]["baseline"]
        self.assertEqual(masked["infection"], "changed")
        self.assertEqual(masked["first_change"]["phase"], "driver")
        self.assertEqual(masked["propagation"], "no_difference_seen")
        propagated = rows["m3"]["arms"]["baseline"]
        self.assertEqual(propagated["propagation"], "changed")
        self.assertEqual(propagated["first_output"]["other"], ["sequence"])
        self.assertEqual(propagated["reveal"], "survived")
        self.assertEqual(rows["m5"]["arms"]["baseline"]["reach"], "unobserved")
        self.assertFalse(result["mutations"]["detected"]["baseline"])

    def test_review_does_not_confuse_bounded_check_with_proof(self):
        fixture = REPO/"research/driver-review"
        candidate = self.source.parent/"bounded"
        candidate.mkdir()
        text = (fixture/"model.dsl").read_text().replace("mode induction", "mode bmc")
        (candidate/"obs.toml").write_bytes((fixture/"obs.toml").read_bytes())
        (candidate/"model.dsl").write_text(text.replace("steps 2", "steps 1"))
        report = self.driver_review("weaker-check", "--candidate", candidate)
        alt = report["alternative"]
        self.assertEqual(alt["check"], "VERIFIED")
        self.assertEqual(alt["status"], "unconfirmed")
        self.assertEqual(alt["preservation"]["original"], {"mode": "induction", "steps": 2})
        self.assertEqual(alt["preservation"]["candidate"], {"mode": "bmc", "steps": 1})
        self.assertIn("weaker verification scope", alt["reason"])

    def test_recovery_rejected_duplicate_must_preserve_queue(self):
        recovered = REPO / "research/recovery/extract"
        for mode, obs, code, marker in [
                ("normal", "reviewed", 0, "CONFORMS"),
                ("lost_on_retry", "obs", 0, "CONFORMS"),
                ("lost_on_retry", "reviewed", 1, "REJECTED_STATE_CHANGED")]:
            with self.subTest(mode=mode, obs=obs):
                cmd = shlex.join([sys.executable, "-B", str(EXAMPLE/"service.py"), mode])
                result = subprocess.run([native_xiryu(), "conformance", "--domain", "protocol",
                                         recovered/"implementation.dsl", EXAMPLE/f"{obs}.toml",
                                         "--plan", recovered/"plan.json", "--cmd", cmd],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, code, result)
                self.assertIn(marker, result.stdout)
