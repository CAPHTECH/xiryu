"""`xiryu trace check --map`: declarative structured log projection (`xiryu-trace-map/v1`)."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import REPO
from native_cli import native_xiryu

APPROVAL = REPO / "examples/trace_refine/approval.dsl"
APPROVAL_MAP = REPO / "examples/trace_check/approval_map.toml"
APPROVAL_RAW = REPO / "examples/trace_check/approval_raw_events.jsonl"
APPROVAL_CASES_MAP = REPO / "examples/trace_check/approval_cases_map.toml"
APPROVAL_CASES = REPO / "examples/trace_check/approval_cases.jsonl"

ORDER_TOML = REPO / "examples/declarative/order_flow.toml"
ORDER_UNSAFE = REPO / "examples/declarative/order_unsafe.dsl"

WORKFLOW_SPEC = """mode bmc
horizon 4
states idle, sent, recorded
initial idle
flags ext_called, db_saved
transition call_ext: idle -> sent set ext_called
transition persist: sent -> recorded set db_saved
transition crash_lost: sent -> idle when ext_called and not db_saved
forbid state == idle and ext_called and not db_saved
"""

WORKFLOW_MAP = """schema = "xiryu-trace-map/v1"
action = "$.op"
init_action = "start"
ignore = ["$.req_id"]
unmapped_fields = "reject"

[actions]
call_external = "call_ext"
save_db = "persist"
crash = "crash_lost"

[map]
state = "$.phase"
ext_called = "$.side_effect.sent"
db_saved = "$.db.committed"
"""

CORE_XRY = """mode bmc
steps 3
enum st = a | b
int cnt 0..2
init st == a and cnt == 0
action step_up: st == a and cnt < 2 => next.cnt == cnt + 1 and next.st == b
forbid cnt == 2
"""

CORE_MAP = """schema = "xiryu-trace-map/v1"
records = "$.events"
action = "$.kind"
unmapped_fields = "reject"

[map]
st = "$.status"
cnt = "$.count"
"""


def run(*args, env=None, **kw):
    kw = {**dict(capture_output=True, text=True, encoding="utf-8", timeout=60), **kw}
    return subprocess.run([str(native_xiryu()), *map(str, args)], env={**os.environ, **(env or {})}, cwd=REPO, **kw)


class TraceCheckMapTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def write(self, name: str, text: str) -> Path:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_shipped_approval_examples_conform(self):
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, APPROVAL_RAW)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-trace-check/v1")
        self.assertEqual(doc["status"], "CONFORMS")
        self.assertEqual(doc["exit_code"], 0)
        self.assertEqual(doc["spec_domain"], "state_machine")
        self.assertEqual(list(doc)[-2:], ["scope", "unmodeled"])
        self.assertIn("not a proof", doc["scope"])

        batch = run(
            "trace", "check", "--domain", "state_machine", "--map", APPROVAL_CASES_MAP, "--jsonl", "--json", APPROVAL, APPROVAL_CASES
        )
        self.assertEqual(batch.returncode, 0, batch.stderr + batch.stdout)
        bdoc = json.loads(batch.stdout)
        self.assertEqual(bdoc["status"], "CONFORMS")
        self.assertEqual(bdoc["partition_count"], 2)
        self.assertIsNone(bdoc["failed_partition"])
        self.assertEqual([p["id"] for p in bdoc["partitions"]], ["happy_paid", "reject_retry"])
        self.assertEqual(list(bdoc)[-2:], ["scope", "unmodeled"])

        human = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_CASES_MAP, "--jsonl", APPROVAL, APPROVAL_CASES)
        self.assertEqual(human.returncode, 0, human.stderr + human.stdout)
        self.assertIn("[trace] Partitions: 2/2 conformed", human.stdout)

    def test_property_violation_and_expect_violation_on_crash_between_log(self):
        spec = self.write("wf.dsl", WORKFLOW_SPEC)
        mp = self.write("wf_map.toml", WORKFLOW_MAP)
        log = self.write(
            "crash.jsonl",
            "\n".join(
                json.dumps(r)
                for r in [
                    {"req_id": "r1", "op": "start", "phase": "idle", "side_effect": {"sent": False}, "db": {"committed": False}},
                    {"req_id": "r2", "op": "call_external", "phase": "sent", "side_effect": {"sent": True}, "db": {"committed": False}},
                    {"req_id": "r3", "op": "crash", "phase": "idle", "side_effect": {"sent": True}, "db": {"committed": False}},
                ]
            )
            + "\n",
        )
        proc = run("trace", "check", "--domain", "workflow", "--map", mp, "--jsonl", "--json", spec, log)
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "PROPERTY_VIOLATED")
        self.assertEqual(doc["first_bad_step"], 2)
        self.assertEqual(list(doc)[-2:], ["scope", "unmodeled"])

        flipped = run(
            "trace", "check", "--domain", "workflow", "--map", mp, "--jsonl", "--expect-violation", "--json", spec, log
        )
        self.assertEqual(flipped.returncode, 0, flipped.stderr + flipped.stdout)
        self.assertEqual(json.loads(flipped.stdout)["status"], "PROPERTY_VIOLATED")

    def test_core_xry_with_records_wrapper_path(self):
        spec = self.write("core.xry", CORE_XRY)
        mp = self.write("core_map.toml", CORE_MAP)
        trace = self.write(
            "wrapped.json",
            json.dumps(
                {
                    "meta": {"source": "unit"},
                    "events": [
                        {"status": "a", "count": 0},
                        {"kind": "step_up", "status": "b", "count": 1},
                    ],
                }
            ),
        )
        proc = run("trace", "check", "--map", mp, "--json", spec, trace)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "CONFORMS")
        self.assertEqual(list(doc)[-2:], ["scope", "unmodeled"])

    def test_fail_closed_runtime_errors(self):
        # 1. Unmapped sibling field rejected under default unmapped_fields = "reject" (exit 5)
        extra_field = self.write(
            "extra.jsonl",
            json.dumps({"ts": 1, "event": "init", "status": "draft", "sod_verified": False, "audit_done": False, "secret": 42})
            + "\n",
        )
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, extra_field)
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "INVALID_TRACE")
        self.assertEqual(doc["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(list(doc)[-2:], ["scope", "unmodeled"])

        # 2. Out-of-domain enum value -> INVALID_TRACE MAP_NOT_TOTAL (exit 5)
        bad_enum = self.write(
            "bad_enum.jsonl",
            json.dumps({"ts": 1, "event": "init", "status": "bogus", "sod_verified": False, "audit_done": False}) + "\n",
        )
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, bad_enum)
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["reason_code"], "MAP_NOT_TOTAL")

        # 3. Unmapped raw action -> INVALID_TRACE UNMAPPED_ACTION (exit 5)
        bad_act = self.write(
            "bad_act.jsonl",
            "\n".join(
                json.dumps(r)
                for r in [
                    {"ts": 1, "event": "init", "status": "draft", "sod_verified": False, "audit_done": False},
                    {"ts": 2, "event": "unknown_op", "status": "submitted", "sod_verified": False, "audit_done": False},
                ]
            )
            + "\n",
        )
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, bad_act)
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["reason_code"], "UNMAPPED_ACTION")

        # 4. Unexpected non-init action at step 0 -> INVALID_TRACE UNEXPECTED_INIT_ACTION (exit 5)
        bad_init_act = self.write(
            "bad_init_act.jsonl",
            json.dumps({"ts": 1, "event": "req_submit", "status": "draft", "sod_verified": False, "audit_done": False}) + "\n",
        )
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, bad_init_act)
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["reason_code"], "UNEXPECTED_INIT_ACTION")

        # 5. Missing required field (undefined JSON path) -> exit 2
        missing = self.write(
            "missing.jsonl",
            json.dumps({"ts": 1, "event": "init", "status": "draft", "sod_verified": False}) + "\n",
        )
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, missing)
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("ERROR", proc.stderr)

        # 6. Type mismatch -> exit 2
        bad_type = self.write(
            "bad_type.jsonl",
            json.dumps({"ts": 1, "event": "init", "status": "draft", "sod_verified": "yes", "audit_done": False}) + "\n",
        )
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--jsonl", "--json", APPROVAL, bad_type)
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("type error", proc.stderr)

        # 7. Out-of-range int -> INVALID_TRACE MAP_NOT_TOTAL (exit 5)
        spec = self.write("core.xry", CORE_XRY)
        mp = self.write("core_map.toml", CORE_MAP)
        bad_int = self.write("bad_int.json", json.dumps({"events": [{"status": "a", "count": 9}]}))
        proc = run("trace", "check", "--map", mp, "--json", spec, bad_int)
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["reason_code"], "MAP_NOT_TOTAL")

    def test_fail_closed_static_errors(self):
        cases = [
            ("wrong schema", 'schema = "xiryu-obs/v1"\n[map]\nstate = "$.s"\nsod_ok = "$.a"\naudited = "$.b"\n'),
            ("unknown key", 'schema = "xiryu-trace-map/v1"\nbogus = 1\n[map]\nstate = "$.s"\nsod_ok = "$.a"\naudited = "$.b"\n'),
            ("hidden rejected", 'schema = "xiryu-trace-map/v1"\nhidden = ["audited"]\n[map]\nstate = "$.s"\nsod_ok = "$.a"\n'),
            ("missing var", 'schema = "xiryu-trace-map/v1"\n[map]\nstate = "$.s"\nsod_ok = "$.a"\n'),
            (
                "undeclared var",
                'schema = "xiryu-trace-map/v1"\n[map]\nstate = "$.s"\nsod_ok = "$.a"\naudited = "$.b"\nnope = "$.c"\n',
            ),
            (
                "undeclared action target",
                'schema = "xiryu-trace-map/v1"\naction = "$.e"\n[actions]\nx = "no_such"\n[map]\nstate = "$.s"\nsod_ok = "$.a"\naudited = "$.b"\n',
            ),
        ]
        for label, text in cases:
            with self.subTest(label=label):
                mp = self.write(f"{label.replace(' ', '_')}.toml", text)
                proc = run("trace", "check", "--domain", "state_machine", "--map", mp, "--jsonl", APPROVAL, APPROVAL_RAW)
                self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
                self.assertEqual(proc.stdout, "")

        # --map with --from-cex is rejected (exit 2)
        proc = run("trace", "check", "--domain", "state_machine", "--map", APPROVAL_MAP, "--from-cex", APPROVAL, APPROVAL_RAW)
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)

        # --json-out refusing to overwrite --map (exit 2)
        mp = self.write("keep.toml", APPROVAL_MAP.read_text(encoding="utf-8"))
        before = mp.read_text(encoding="utf-8")
        proc = run(
            "trace", "check", "--domain", "state_machine", "--map", mp, "--jsonl", "--json-out", mp, APPROVAL, APPROVAL_RAW
        )
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        self.assertEqual(mp.read_text(encoding="utf-8"), before)

    def test_partition_reports_first_invalid_and_never_flips_exit_5(self):
        # Missing partition_by key -> exit 5
        no_key = self.write(
            "no_key.jsonl",
            json.dumps({"ts": 1, "event": "init", "status": "draft", "sod_verified": False, "audit_done": False}) + "\n",
        )
        proc = run(
            "trace", "check", "--domain", "state_machine", "--map", APPROVAL_CASES_MAP, "--jsonl", "--json", APPROVAL, no_key
        )
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["reason_code"], "MAP_NOT_TOTAL")

        # Valid case + invalid case (paid without audit) -> exit 5 even with --expect-violation
        mixed = self.write(
            "mixed.jsonl",
            APPROVAL_CASES.read_text(encoding="utf-8")
            + "\n".join(
                json.dumps(r)
                for r in [
                    {"case_id": "bad_pay", "ts": 1, "event": "init", "status": "draft", "sod_verified": False, "audit_done": False},
                    {"case_id": "bad_pay", "ts": 2, "event": "req_submit", "status": "submitted", "sod_verified": False, "audit_done": False},
                    {"case_id": "bad_pay", "ts": 3, "event": "mgr_approve", "status": "approved", "sod_verified": True, "audit_done": False},
                    {"case_id": "bad_pay", "ts": 4, "event": "disburse", "status": "paid", "sod_verified": True, "audit_done": False},
                ]
            )
            + "\n",
        )
        proc = run(
            "trace", "check", "--domain", "state_machine", "--map", APPROVAL_CASES_MAP, "--jsonl", "--expect-violation", "--json", APPROVAL, mixed
        )
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "INVALID_TRACE")
        self.assertEqual(doc["failed_partition"], "bad_pay")
        self.assertEqual(doc["partition_count"], 3)
        self.assertEqual(doc["reason_code"], "GUARD_FALSE")

    def test_table_driven_capability_to_trace_map_workflow(self):
        cap = run(
            "capability",
            "--domain",
            "state_machine",
            "--capability",
            "submit -> approve -> audit -> pay",
            "--test-paths",
            "--json",
            APPROVAL,
        )
        self.assertEqual(cap.returncode, 0, cap.stderr + cap.stdout)
        cap_doc = json.loads(cap.stdout)
        self.assertEqual(cap_doc["status"], "SATISFIED")

        # Emit structured log from the witnessed execution using external event names
        raw_name = {"submit": "req_submit", "approve": "mgr_approve", "audit": "sec_audit", "pay": "disburse"}
        records = []
        for idx, step in enumerate(cap_doc["checks"][0]["witness"]):
            st = step["state"]
            records.append(
                {
                    "case_id": "cap_C1",
                    "ts": idx + 1,
                    "event": "init" if idx == 0 else raw_name[step["action"]],
                    "status": st["state"],
                    "sod_verified": st["sod_ok"],
                    "audit_done": st["audited"],
                }
            )
        log = self.write("cap_log.jsonl", "\n".join(json.dumps(r) for r in records) + "\n")
        checked = run(
            "trace", "check", "--domain", "state_machine", "--map", APPROVAL_CASES_MAP, "--jsonl", "--json", APPROVAL, log
        )
        self.assertEqual(checked.returncode, 0, checked.stderr + checked.stdout)
        cdoc = json.loads(checked.stdout)
        self.assertEqual(cdoc["status"], "CONFORMS")
        self.assertEqual(cdoc["partition_count"], 1)


if __name__ == "__main__":
    unittest.main()
