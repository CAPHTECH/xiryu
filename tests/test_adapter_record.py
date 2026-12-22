"""External project fixture. Only the two checkout commands know about xiryu."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel

DRIVER = """
import json, os, sys

mode = sys.argv[1]
run = os.environ["XIRYU_AUDIT_RUN_ID"]
with open(os.environ["XIRYU_AUDIT_EVENTS"], "x", encoding="utf8") as out:
    def event(**values):
        print(json.dumps(values), file=out)

    event(run_id="other" if mode == "foreign" else run)
    for line in sys.stdin:
        request = json.loads(line)
        if request["op"] == "handshake":
            reply = dict(protocol="xiryu-stdio/v1", env=[], parallel=False)
        elif request["op"] == "reset":
            if mode != "no_reset":
                event(op="reset")
            reply = dict(state=dict(state="idle", sent=False))
            if mode == "invalid":
                reply["state"]["unmapped"] = True
        else:
            action = request["action"]
            calls = []
            if action == "publish":
                calls = [dict(api="post", facts=dict(channel=value)) for value in ("mail", "web")]
            if mode != "missing" or not calls:
                event(op="step", action="wrong" if mode == "wrong" else action, calls=calls)
            state = "done" if calls else "draft"
            reply = dict(outcome="applied", state=dict(state=state, sent=bool(calls)))
        print(json.dumps(reply), flush=True)
    if mode == "extra":
        event(op="reset")
"""


@requires_kernel
@requires_cadical
class ExternalProject(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="adapter study ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "service.py").write_text(DRIVER)
        (self.root / "post.dsl").write_text("""mode induction
horizon 2
states idle, draft, done
initial idle
roles user
flags sent
transition prepare: idle -> draft by user
transition publish: draft -> done by user set sent
forbid_state done when not sent
""")
        (self.root / "obs.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nstate = "$.state"\nsent = "$.sent"\n')
        cases = [dict(id=name, purpose="required_path", steps=[dict(action="prepare"), dict(action="publish")])
                 for name in ("first", "again")]
        (self.root / "plan.json").write_text(json.dumps(
            dict(schema="xiryu-test-plan/v1", domain="workflow", cases=cases)))
        modes = [dict(id=name, actions=[action], when=dict(channel="web"))
                 for action, name in (("prepare", "early"), ("publish", "send"))]
        (self.root / "api.json").write_text(json.dumps(dict(
            schema="xiryu-api-inventory/draft-2", target="blog",
            scope=dict(include=["post"], exclude=[], unresolved=[]),
            apis=[dict(id="post", origin="service.py", review="included", modes=modes)])))

    def invoke(self, script, mode, *args):
        return subprocess.run([sys.executable, "-B", REPO / "scripts" / script, "api.json", "--domain",
                               "workflow", "post.dsl", "obs.toml", "--plan", "plan.json", "--run", mode, *args],
                              cwd=self.root, capture_output=True, text=True, timeout=45)

    def record(self, mode, *args):
        cmd = shlex.join([sys.executable, "-B", "service.py", mode])
        return self.invoke("dsfl_record.py", mode, "--cmd", cmd, *args)

    def test_calls_across_reset(self):
        proc = self.record("trial")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        path = self.root / "trial/calls.json"
        calls = json.loads(path.read_bytes())["calls"]
        self.assertEqual([(c["case"], c["step"], c["facts"]["channel"]) for c in calls],
                         [(case, 2, channel) for case in ("first", "again") for channel in ("mail", "web")])
        self.assertEqual(self.record("trial").returncode, 2)
        proc = self.invoke("dsfl_audit.py", "trial", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual([r["status"] for r in result["results"]], ["unknown", "reached"])
        self.assertEqual(result["totals"]["reached"], 1)

    def test_options_reach_conformance(self):
        for name, args, expected in (("plain", (), (10.0, False)),
                                     ("options", ("--timeout", "7.5", "--check-properties"), (7.5, True))):
            proc = self.record(name, *args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            settings = json.loads((self.root / name / "report.json").read_bytes())["settings"]
            self.assertEqual((settings["timeout_s"], bool(settings.get("check_properties"))), expected)

    def test_invalid_trace_keeps_exit(self):
        p = self.record("invalid")
        self.assertEqual(p.returncode, 5, p.stderr)
        self.assertFalse((self.root / "invalid/calls.json").exists())
        result = self.invoke("dsfl_audit.py", "invalid", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        audit = json.loads(result.stdout)
        self.assertEqual(audit["hold"], "invalid trace")
        self.assertEqual(audit["totals"]["reached"], 0)

    def test_invalid_events_do_not_publish_calls(self):
        for mode in ("foreign", "no_reset", "missing", "wrong", "extra"):
            with self.subTest(mode=mode):
                p = self.record(mode)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertNotIn("Traceback", p.stderr)
                self.assertFalse((self.root / mode / "calls.json").exists())
                report = json.loads((self.root / mode / "report.json").read_bytes())
                self.assertEqual(report["status"], "CONFORMS")
