"""Tests for real-runtime `xiryu-trace-map/v1` recipes and the polyglot contract demo (Issue #374)."""
import json
import os
import subprocess
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import native_xiryu

APPROVAL_DSL = REPO / "examples/trace_refine/approval.dsl"
ORDER_TOML = REPO / "examples/declarative/order_flow.toml"
ORDER_UNSAFE = REPO / "examples/declarative/order_unsafe.dsl"
RECIPES = REPO / "examples/trace_check/recipes"
POLYGLOT = REPO / "examples/trace_check/polyglot"


def run_xiryu(*args):
    return subprocess.run(
        [str(native_xiryu()), *map(str, args)],
        env=os.environ.copy(),
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


@requires_cadical
@requires_kernel
class TraceRecipesTest(unittest.TestCase):
    def test_otel_otlp_conforms_require_action_and_bypass(self):
        mp = RECIPES / "otel_otlp_map.toml"
        good = RECIPES / "otel_otlp_conforms.json"
        bypass = RECIPES / "otel_otlp_invalid_bypass.json"

        proc = run_xiryu("trace", "check", "--domain", "state_machine", "--map", mp, "--json", APPROVAL_DSL, good)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-trace-check/v1")
        self.assertEqual(doc["status"], "CONFORMS")
        self.assertEqual(doc["projection"]["input_records"], 5)
        self.assertEqual(doc["projection"]["matched_action_records"], 4)
        self.assertEqual(doc["projection"]["unmatched_action_records"], 0)
        self.assertEqual(doc["coverage"]["unobserved_actions"], ["reject"])
        self.assertEqual(doc["coverage"]["inferred_action_steps"], 0)
        self.assertIn("unobserved action(s): reject", doc["unmodeled"])

        miss = run_xiryu(
            "trace", "check", "--domain", "state_machine", "--map", mp, "--require-action", "reject", "--json", APPROVAL_DSL, good
        )
        self.assertEqual(miss.returncode, 5, miss.stderr + miss.stdout)
        mdoc = json.loads(miss.stdout)
        self.assertEqual(mdoc["status"], "INVALID_TRACE")
        self.assertEqual(mdoc["reason_code"], "MISSING_REQUIRED_ACTION")
        self.assertEqual(mdoc["coverage"]["missing_required_actions"], ["reject"])

        bad = run_xiryu("trace", "check", "--domain", "state_machine", "--map", mp, "--json", APPROVAL_DSL, bypass)
        self.assertEqual(bad.returncode, 5, bad.stderr + bad.stdout)
        bdoc = json.loads(bad.stdout)
        self.assertEqual(bdoc["status"], "INVALID_TRACE")
        self.assertEqual(bdoc["reason_code"], "GUARD_FALSE")
        self.assertEqual(bdoc["invalid_step"], 3)

    def test_pino_conforms_and_schema_drift(self):
        strict_mp = RECIPES / "pino_map.toml"
        allow_mp = RECIPES / "pino_allow_extra_map.toml"
        good = RECIPES / "pino_conforms.jsonl"
        drifted = RECIPES / "pino_drifted.jsonl"

        proc = run_xiryu("trace", "check", "--domain", "state_machine", "--map", strict_mp, "--jsonl", "--json", APPROVAL_DSL, good)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "CONFORMS")
        self.assertEqual(doc["projection"]["matched_action_records"], 4)
        self.assertEqual(doc["coverage"]["unobserved_actions"], ["reject"])

        # Strict mode rejects the renamed field before inference.
        unmapped = run_xiryu(
            "trace", "check", "--domain", "state_machine", "--map", strict_mp, "--jsonl", "--json", APPROVAL_DSL, drifted
        )
        self.assertEqual(unmapped.returncode, 5, unmapped.stderr + unmapped.stdout)
        udoc = json.loads(unmapped.stdout)
        self.assertEqual(udoc["status"], "INVALID_TRACE")
        self.assertEqual(udoc["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(udoc["projection"]["skipped_records"], 3)

        # Even with unmapped_fields = "allow", #376 fails closed on 0 matched action events.
        drift = run_xiryu(
            "trace", "check", "--domain", "state_machine", "--map", allow_mp, "--jsonl", "--json", APPROVAL_DSL, drifted
        )
        self.assertEqual(drift.returncode, 5, drift.stderr + drift.stdout)
        ddoc = json.loads(drift.stdout)
        self.assertEqual(ddoc["status"], "INVALID_TRACE")
        self.assertEqual(ddoc["reason_code"], "NO_MATCHED_EVENTS")
        self.assertEqual(ddoc["projection"]["transition_records"], 2)
        self.assertEqual(ddoc["projection"]["matched_action_records"], 0)
        self.assertEqual(ddoc["projection"]["unmatched_action_records"], 2)
        self.assertEqual(ddoc["coverage"]["inferred_action_steps"], 2)

    def test_slog_property_violation(self):
        proc = run_xiryu(
            "trace",
            "check",
            "--domain",
            ORDER_TOML,
            "--map",
            RECIPES / "slog_order_map.toml",
            "--jsonl",
            "--json",
            ORDER_UNSAFE,
            RECIPES / "slog_order_violation.jsonl",
        )
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "PROPERTY_VIOLATED")
        self.assertEqual(doc["first_bad_step"], 1)
        self.assertEqual(doc["violated_properties"][0]["positional_id"], "F1")
        self.assertEqual(doc["coverage"]["observed_actions"], ["skip_reserve"])
        self.assertEqual(doc["coverage"]["unobserved_states"], ["reserved"])

    def test_structlog_partitioned_require_actions(self):
        mp = RECIPES / "structlog_map.toml"
        cases = RECIPES / "structlog_cases.jsonl"
        missing = RECIPES / "structlog_missing_audit.jsonl"

        ok = run_xiryu("trace", "check", "--domain", "state_machine", "--map", mp, "--jsonl", "--json", APPROVAL_DSL, cases)
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        odoc = json.loads(ok.stdout)
        self.assertEqual(odoc["status"], "CONFORMS")
        self.assertEqual(odoc["partition_count"], 2)
        self.assertEqual(odoc["projection"]["matched_action_records"], 6)
        self.assertEqual(odoc["coverage"]["unobserved_actions"], [])
        self.assertEqual(odoc["coverage"]["missing_required_actions"], [])

        bad = run_xiryu("trace", "check", "--domain", "state_machine", "--map", mp, "--jsonl", "--json", APPROVAL_DSL, missing)
        self.assertEqual(bad.returncode, 5, bad.stderr + bad.stdout)
        bdoc = json.loads(bad.stdout)
        self.assertEqual(bdoc["status"], "INVALID_TRACE")
        self.assertEqual(bdoc["reason_code"], "MISSING_REQUIRED_ACTION")
        self.assertEqual(bdoc["coverage"]["missing_required_actions"], ["audit", "pay"])


@requires_cadical
@requires_kernel
class PolyglotContractDemoTest(unittest.TestCase):
    def test_polyglot_check_logs_diff_code_refs_and_v2_drift(self):
        v1 = POLYGLOT / "checkout_v1.dsl"
        v2 = POLYGLOT / "checkout_v2.dsl"
        bff_map = POLYGLOT / "bff_pino_map.toml"
        bff_log = POLYGLOT / "bff_pino.jsonl"
        api_map = POLYGLOT / "api_slog_map.toml"
        api_log = POLYGLOT / "api_slog.jsonl"

        for spec in (v1, v2):
            chk = run_xiryu("check", "--domain", "workflow", spec)
            self.assertEqual(chk.returncode, 0, chk.stderr + chk.stdout)
            self.assertIn("[xiryu] Result: VERIFIED", chk.stdout)

        # Both runtimes conform to the same checkout_v1.dsl contract.
        bff = run_xiryu("trace", "check", "--domain", "workflow", "--map", bff_map, "--jsonl", "--json", v1, bff_log)
        self.assertEqual(bff.returncode, 0, bff.stderr + bff.stdout)
        bff_doc = json.loads(bff.stdout)
        self.assertEqual(bff_doc["status"], "CONFORMS")
        self.assertEqual(bff_doc["coverage"]["unobserved_actions"], ["retry_auth"])
        self.assertIn("unobserved action(s): retry_auth", bff_doc["unmodeled"])

        api = run_xiryu("trace", "check", "--domain", "workflow", "--map", api_map, "--jsonl", "--json", v1, api_log)
        self.assertEqual(api.returncode, 0, api.stderr + api.stdout)
        api_doc = json.loads(api.stdout)
        self.assertEqual(api_doc["status"], "CONFORMS")
        self.assertEqual(api_doc["coverage"]["unobserved_actions"], [])

        # `diff --json` surfaces affected elements and `code_refs` across both runtimes.
        diff = run_xiryu("diff", "--domain", "workflow", "--json", v1, v2)
        self.assertEqual(diff.returncode, 1, diff.stderr + diff.stdout)
        ddoc = json.loads(diff.stdout)
        self.assertEqual(ddoc["schema"], "xiryu-diff/v1")
        self.assertEqual(ddoc["status"], "REMOVED")
        self.assertEqual(ddoc["affected_actions"], ["retry_auth"])
        self.assertEqual(ddoc["affected_properties"], ["retry_limit"])
        self.assertIn("auth_retries", ddoc["affected_vars"])
        ref_paths = {r["path"] for r in ddoc["code_refs"]}
        self.assertEqual(
            ref_paths,
            {"services/bff/src/checkout.ts", "services/api/payment/handler.go"},
        )

        # Go API log with 2 retries fails closed against tightened checkout_v2.dsl.
        api_v2 = run_xiryu("trace", "check", "--domain", "workflow", "--map", api_map, "--jsonl", "--json", v2, api_log)
        self.assertEqual(api_v2.returncode, 5, api_v2.stderr + api_v2.stdout)
        v2_doc = json.loads(api_v2.stdout)
        self.assertEqual(v2_doc["status"], "INVALID_TRACE")
        self.assertEqual(v2_doc["reason_code"], "GUARD_FALSE")
        self.assertEqual(v2_doc["invalid_step"], 4)


if __name__ == "__main__":
    unittest.main()
