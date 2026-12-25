"""Smoke tests for AI agent operations DSFL & trace-map examples under examples/agent_ops/."""
import json
import os
import subprocess
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import native_xiryu

AGENT_OPS = REPO / "examples/agent_ops"
TOOL_UNSAFE = AGENT_OPS / "tool_approval_unsafe.dsl"
TOOL_SAFE = AGENT_OPS / "tool_approval_safe.dsl"
RETRY_UNSAFE = AGENT_OPS / "retry_idempotency_unsafe.dsl"
RETRY_SAFE = AGENT_OPS / "retry_idempotency_safe.dsl"
TOOL_MAP = AGENT_OPS / "tool_call_map.toml"
LOG_OK = AGENT_OPS / "tool_call_conforming.jsonl"
LOG_BYPASS = AGENT_OPS / "tool_call_bypass_violation.jsonl"
LOG_TAMPERED = AGENT_OPS / "tool_call_tampered_invalid.jsonl"


def run(*args, **kw):
    kw = {**dict(capture_output=True, text=True, encoding="utf-8", timeout=60), **kw}
    return subprocess.run([str(native_xiryu()), *map(str, args)], env=os.environ.copy(), cwd=REPO, **kw)


@requires_cadical
@requires_kernel
class AgentOpsExamplesTest(unittest.TestCase):
    def test_check_domain_verdicts_and_line_counts(self):
        cases = [
            ("workflow", TOOL_UNSAFE, "VIOLATION", 1, "bmc"),
            ("workflow", TOOL_SAFE, "VERIFIED", 0, "induction"),
            ("state_machine", RETRY_UNSAFE, "VIOLATION", 1, "bmc"),
            ("state_machine", RETRY_SAFE, "VERIFIED", 0, "induction"),
        ]
        for domain, spec, status, code, mode in cases:
            with self.subTest(spec=spec.name):
                lines = len(spec.read_text(encoding="utf-8").splitlines())
                self.assertGreaterEqual(lines, 20, f"{spec.name} too short: {lines} lines")
                self.assertLessEqual(lines, 40, f"{spec.name} too long: {lines} lines")

                proc = run("check", "--domain", domain, "--json", spec)
                self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
                doc = json.loads(proc.stdout)
                self.assertEqual(doc["schema"], "xiryu-domain-check/v1")
                self.assertEqual(doc["domain"], domain)
                res = doc["results"][0]
                self.assertEqual(res["status"], status)
                self.assertEqual(res["exit_code"], code)
                self.assertEqual(res["mode"], mode)
                self.assertEqual(res["assurance"], "declarative+tv+explore")
                if status == "VERIFIED":
                    self.assertIn("unbounded:", res["scope"])
                    self.assertIn("k-induction", res["scope"])
                else:
                    self.assertIsNotNone(res["witness"])

    def test_capability_checks(self):
        cap_tool = run(
            "capability",
            "--domain",
            "workflow",
            "--capability",
            "run_readonly by llm_agent",
            "--capability",
            "propose_destructive by llm_agent -> approve_destructive by reviewer -> execute_destructive by llm_agent",
            "--capability",
            "propose_destructive by llm_agent -> approve_destructive by reviewer -> tamper_args by llm_agent -> abort_tampered by llm_agent",
            "--json",
            TOOL_SAFE,
        )
        self.assertEqual(cap_tool.returncode, 0, cap_tool.stderr + cap_tool.stdout)
        doc_tool = json.loads(cap_tool.stdout)
        self.assertEqual(doc_tool["schema"], "xiryu-capability/v1")
        self.assertEqual(doc_tool["status"], "SATISFIED")
        self.assertEqual(len(doc_tool["checks"]), 3)
        self.assertTrue(all(c["status"] == "SATISFIED" for c in doc_tool["checks"]))

        cap_retry = run(
            "capability",
            "--domain",
            "state_machine",
            "--capability",
            "start_call -> crash_after_commit -> retry_after_timeout -> replay_dedup",
            "--json",
            RETRY_SAFE,
        )
        self.assertEqual(cap_retry.returncode, 0, cap_retry.stderr + cap_retry.stdout)
        doc_retry = json.loads(cap_retry.stdout)
        self.assertEqual(doc_retry["schema"], "xiryu-capability/v1")
        self.assertEqual(doc_retry["status"], "SATISFIED")

    def test_structure_audits(self):
        st_tool = run(
            "structure",
            "--domain",
            "workflow",
            "--checks",
            "idempotence,scc",
            "--terminal",
            "state == executed or state == rejected",
            TOOL_SAFE,
        )
        self.assertEqual(st_tool.returncode, 0, st_tool.stderr + st_tool.stdout)
        self.assertIn("ALL IDEMPOTENT", st_tool.stdout)
        self.assertIn("deadlocks=0, trap_sccs=0", st_tool.stdout)
        self.assertIn("[structure] Result: PASS", st_tool.stdout)

        st_retry = run(
            "structure",
            "--domain",
            "state_machine",
            "--checks",
            "idempotence,scc",
            "--terminal",
            "state == done or state == failed",
            "--monotone",
            "exec_count",
            "--monotone",
            "retries",
            RETRY_SAFE,
        )
        self.assertEqual(st_retry.returncode, 0, st_retry.stderr + st_retry.stdout)
        self.assertIn("MONOTONE (>=): exec_count", st_retry.stdout)
        self.assertIn("MONOTONE (>=): retries", st_retry.stdout)
        self.assertIn("deadlocks=0, trap_sccs=0", st_retry.stdout)
        self.assertIn("[structure] Result: PASS", st_retry.stdout)

    def test_trace_check_map_verdicts(self):
        # 1. Conforming tool-call log -> CONFORMS (exit 0)
        ok = run("trace", "check", "--domain", "workflow", "--map", TOOL_MAP, "--jsonl", "--json", TOOL_SAFE, LOG_OK)
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        ok_doc = json.loads(ok.stdout)
        self.assertEqual(ok_doc["schema"], "xiryu-trace-check/v1")
        self.assertEqual(ok_doc["status"], "CONFORMS")
        self.assertEqual(ok_doc["exit_code"], 0)
        self.assertEqual(ok_doc["spec_domain"], "workflow")
        self.assertIn("not a proof", ok_doc["scope"])
        self.assertEqual(list(ok_doc)[-2:], ["scope", "unmodeled"])

        # 2. Tampered args log against unsafe spec -> PROPERTY_VIOLATED (exit 1)
        viol = run(
            "trace", "check", "--domain", "workflow", "--map", TOOL_MAP, "--jsonl", "--json", TOOL_UNSAFE, LOG_TAMPERED
        )
        self.assertEqual(viol.returncode, 1, viol.stderr + viol.stdout)
        viol_doc = json.loads(viol.stdout)
        self.assertEqual(viol_doc["status"], "PROPERTY_VIOLATED")
        self.assertEqual(viol_doc["first_bad_step"], 4)
        self.assertEqual(viol_doc["violated_properties"][0]["positional_id"], "F1")

        # 3. Tampered args log against safe spec -> INVALID_TRACE (exit 5, GUARD_FALSE)
        inv_tamper = run(
            "trace", "check", "--domain", "workflow", "--map", TOOL_MAP, "--jsonl", "--json", TOOL_SAFE, LOG_TAMPERED
        )
        self.assertEqual(inv_tamper.returncode, 5, inv_tamper.stderr + inv_tamper.stdout)
        t_doc = json.loads(inv_tamper.stdout)
        self.assertEqual(t_doc["status"], "INVALID_TRACE")
        self.assertEqual(t_doc["reason_code"], "GUARD_FALSE")
        self.assertEqual(t_doc["invalid_step"], 4)

        # 4. Approval bypass log against safe spec -> INVALID_TRACE (exit 5, GUARD_FALSE)
        inv_bypass = run(
            "trace", "check", "--domain", "workflow", "--map", TOOL_MAP, "--jsonl", "--json", TOOL_SAFE, LOG_BYPASS
        )
        self.assertEqual(inv_bypass.returncode, 5, inv_bypass.stderr + inv_bypass.stdout)
        b_doc = json.loads(inv_bypass.stdout)
        self.assertEqual(b_doc["status"], "INVALID_TRACE")
        self.assertEqual(b_doc["reason_code"], "GUARD_FALSE")
        self.assertEqual(b_doc["invalid_step"], 2)


if __name__ == "__main__":
    unittest.main()
