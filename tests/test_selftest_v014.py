"""Dogfooding self-verification tests using all xiryu v0.14.0 features (#421-#426)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from helpers import REPO
from native_cli import run_native

V014 = REPO / "selftest/v014"
PLUGIN_DIR = V014 / "plugin"


def _first_result(stdout: str) -> dict:
    return json.loads(stdout)["results"][0]


class SelftestV014(unittest.TestCase):
    def test_pipeline_sequence_and_step_macros(self) -> None:
        schema = V014 / "pipeline_sequence.toml"
        spec = V014 / "pipeline_sequence.dsl"

        chk = run_native(["check", "--domain", schema, "--json", spec])
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        doc = _first_result(chk.stdout)
        self.assertEqual(doc["status"], "VERIFIED")

        # Full 6-step path including synthetic audit markers is realizable.
        full_seq = (
            "verify.pipe_parse -> verify.pipe_first_accept -> verify.pipe_first_audit "
            "-> verify.pipe_second_accept -> verify.pipe_second_audit -> verify.pipe_finish"
        )
        cap = run_native(["capability", "--domain", schema, "--capability", full_seq, "--depth", "6", "--json", spec])
        self.assertEqual(cap.returncode, 0, cap.stdout + cap.stderr)
        self.assertEqual(json.loads(cap.stdout)["status"], "SATISFIED")

        # Skipping synthetic audit steps must be proved UNSAT.
        short_seq = "verify.pipe_parse -> verify.pipe_first_accept -> verify.pipe_second_accept -> verify.pipe_finish"
        bad_cap = run_native(["capability", "--domain", schema, "--capability", short_seq, "--depth", "6", "--json", spec])
        self.assertEqual(bad_cap.returncode, 1, bad_cap.stdout + bad_cap.stderr)
        self.assertEqual(json.loads(bad_cap.stdout)["status"], "UNSATISFIED")

        # Meta excludes the 2 synthetic audit targets by default and groups expanded macro steps.
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "meta.json"
            run_native(["meta", "--domain", schema, "--json-out", out_json, spec])
            meta = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(meta["base_status"], "VERIFIED")
            self.assertEqual(meta["excluded_synthetic_count"], 2)
            groups = meta.get("meta_groups") or meta.get("groups") or []
            if groups:
                self.assertTrue(any("step_macro:verify:pipe" in str(g) for g in groups), groups)

        # Negative control: bypassing the forbid condition in a mutated copy yields VIOLATION.
        with tempfile.TemporaryDirectory() as td:
            mutated = Path(td) / "broken.dsl"
            mutated.write_text(
                spec.read_text(encoding="utf-8").replace(
                    "forbid verified and not (first and second)",
                    "forbid verified",
                ),
                encoding="utf-8",
            )
            bad = run_native(["check", "--domain", schema, mutated])
            self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
            self.assertIn("[xiryu] Result: VIOLATION", bad.stdout)

    def test_generated_annotations_and_meta_synthetic_filtering(self) -> None:
        spec = V014 / "generated_verdict_contract.dsl"
        chk = run_native(["check", "--domain", "workflow", "--json", "--evidence", spec])
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        doc = _first_result(chk.stdout)
        self.assertEqual(doc["status"], "VERIFIED")
        ef = doc["evidence"]["external_frontend"]
        self.assertFalse(ef["translation_validated"])
        self.assertIn("selftest-v014/0.14", ef["origins"])

        with tempfile.TemporaryDirectory() as td:
            default_json = Path(td) / "meta_default.json"
            inc_json = Path(td) / "meta_inc.json"
            p_def = run_native(["meta", "--domain", "workflow", "--json-out", default_json, spec])
            p_inc = run_native(["meta", "--domain", "workflow", "--include-synthetic", "--json-out", inc_json, spec])
            self.assertIn(p_def.returncode, (0, 1), p_def.stdout + p_def.stderr)
            self.assertIn(p_inc.returncode, (0, 1), p_inc.stdout + p_inc.stderr)
            m_def = json.loads(default_json.read_text(encoding="utf-8"))
            m_inc = json.loads(inc_json.read_text(encoding="utf-8"))
            self.assertEqual(m_def["base_status"], "VERIFIED")
            self.assertEqual(m_def["frontend_origins"], ["selftest-v014/0.14"])
            self.assertGreaterEqual(m_def["excluded_synthetic_count"], 1)
            self.assertEqual(m_inc["excluded_synthetic_count"], 0)
            self.assertGreater(
                len(m_inc.get("weakening_mutants", [])),
                len(m_def.get("weakening_mutants", [])),
            )

    def test_tier2_native_sql_migration_and_contract_trace(self) -> None:
        # 1. Native Tier 2 sql_migration check (safe -> 0, unsafe -> 1, truncated --emit-xry -> 3, prove -> 2).
        safe_sqlm = REPO / "examples/db/expand_contract_safe.sqlm"
        unsafe_sqlm = REPO / "examples/db/postgres_lock_unsafe.sqlm"
        ok = run_native(["check", "--domain", "sql_migration", "--json", "--evidence", safe_sqlm])
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        ok_doc = _first_result(ok.stdout)
        self.assertEqual(ok_doc["status"], "VERIFIED")
        self.assertEqual(ok_doc["evidence"]["surface"], "native_verified_domain")
        self.assertTrue(ok_doc["evidence"]["kernel_certified"])

        vio = run_native(["check", "--domain", "sql_migration", "--json", unsafe_sqlm])
        self.assertEqual(vio.returncode, 1, vio.stdout + vio.stderr)
        self.assertEqual(_first_result(vio.stdout)["status"], "VIOLATION")

        with tempfile.TemporaryDirectory() as td:
            emit_path = Path(td) / "should_not_exist.xry"
            trunc = run_native([
                "check", "--domain", "sql_migration",
                "--reference-timeout", "0", "--require-reference",
                "--emit-xry", emit_path, "--json", safe_sqlm,
            ])
            self.assertEqual(trunc.returncode, 3, trunc.stdout + trunc.stderr)
            self.assertEqual(_first_result(trunc.stdout)["status"], "INCONCLUSIVE")
            self.assertFalse(emit_path.exists())

            # Replay the observed verdict transitions against tier2_plugin_contract.dsl via trace check.
            base = {
                "kind": "native_tier2",
                "phase": "idle",
                "verdict": "none",
                "exit_code": 0,
                "tv_ok": False,
                "proof_ok": False,
                "budget_ok": False,
                "emitted_xry": False,
                "start.pc": "at_load_ok",
            }
            running = {**base, "phase": "running", "start.pc": "done"}
            cases = [
                ("finish_verified", {
                    **running, "phase": "answered", "verdict": "verified", "exit_code": 0,
                    "tv_ok": True, "proof_ok": True, "budget_ok": True, "emitted_xry": True,
                }),
                ("finish_violation", {
                    **running, "phase": "answered", "verdict": "violation", "exit_code": 1,
                    "tv_ok": True, "proof_ok": True, "emitted_xry": True,
                }),
                ("finish_inconclusive", {
                    **running, "phase": "answered", "verdict": "inconclusive", "exit_code": 3,
                    "tv_ok": True, "budget_ok": False, "emitted_xry": False,
                }),
            ]
            for idx, (act, final_state) in enumerate(cases):
                log_path = Path(td) / f"trace_{idx}.jsonl"
                lines = [
                    json.dumps({"state": base}),
                    json.dumps({"state": running, "action": "start.load_ok"}),
                    json.dumps({"state": final_state, "action": act}),
                ]
                log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                tc = run_native([
                    "trace", "check", "--domain", V014 / "tier2_plugin_contract.toml",
                    "--jsonl", V014 / "tier2_plugin_contract.dsl", log_path,
                ])
                self.assertEqual(tc.returncode, 0, f"{act}: {tc.stdout}{tc.stderr}")

        prv = run_native(["prove", "--domain", "sql_migration", "--equiv", "true", "true"])
        self.assertEqual(prv.returncode, 2, prv.stdout + prv.stderr)

    def test_frontend_plugin_tier1_and_tier2_self_audit(self) -> None:
        vspec = PLUGIN_DIR / "verdict_matrix.vspec"
        tier1 = PLUGIN_DIR / "tier1.toml"
        tier2 = PLUGIN_DIR / "tier2.toml"

        t1 = run_native(["check", "--frontend-plugin", tier1, "--json", "--evidence", vspec])
        self.assertEqual(t1.returncode, 0, t1.stdout + t1.stderr)
        t1_doc = _first_result(t1.stdout)
        self.assertEqual(t1_doc["status"], "VERIFIED")
        self.assertIn("selftest-vspec/0.14", t1_doc["evidence"]["external_frontend"]["origins"])
        self.assertFalse(t1_doc["evidence"]["external_frontend"]["translation_validated"])

        t2 = run_native(["check", "--frontend-plugin", tier2, "--json", "--evidence", vspec])
        self.assertEqual(t2.returncode, 0, t2.stdout + t2.stderr)
        t2_doc = _first_result(t2.stdout)
        self.assertEqual(t2_doc["status"], "VERIFIED")
        self.assertEqual(t2_doc["evidence"]["surface"], "native_verified_domain")
        self.assertTrue(t2_doc["evidence"]["kernel_certified"])
        self.assertEqual(t2_doc["evidence"]["stages"]["dsfl_translation"]["status"], "checked")
        self.assertEqual(t2_doc["evidence"]["stages"]["dsfl_translation"]["tv_status"], "PASS")

        # Tampered matrix violating the --emit-xry suppression contract must return VIOLATION (exit 1).
        with tempfile.TemporaryDirectory() as td:
            bad_spec = Path(td) / "bad_matrix.vspec"
            bad_spec.write_text(
                vspec.read_text(encoding="utf-8").replace(
                    "case truncated: ready -> inconclusive",
                    "case truncated: ready -> inconclusive set emitted",
                ),
                encoding="utf-8",
            )
            vio = run_native(["check", "--frontend-plugin", tier2, "--json", bad_spec])
            self.assertEqual(vio.returncode, 1, vio.stdout + vio.stderr)
            self.assertEqual(_first_result(vio.stdout)["status"], "VIOLATION")

            # Fault-injected Path B mismatch must fail closed with DOMAIN MISMATCH (exit 2).
            fault_dir = Path(td) / "fault_plugin"
            shutil.copytree(PLUGIN_DIR, fault_dir)
            ref_py = fault_dir / "reference.py"
            ref_py.write_text(
                ref_py.read_text(encoding="utf-8").replace(
                    'if set_flag:\n            clauses.append(["next", f"flg_{set_flag}", True])',
                    'if False:\n            clauses.append(["next", f"flg_{set_flag}", True])',
                ),
                encoding="utf-8",
            )
            mm = run_native(["check", "--frontend-plugin", fault_dir / "tier2.toml", vspec])
            self.assertEqual(mm.returncode, 2, mm.stdout + mm.stderr)
            self.assertIn("DOMAIN MISMATCH", mm.stderr)

        prv = run_native(["prove", "--frontend-plugin", tier2, "--equiv", "true", "true"])
        self.assertEqual(prv.returncode, 2, prv.stdout + prv.stderr)

    def test_repo_xiryu_contract_toml_passes(self) -> None:
        res = run_native(["contract", "check", "--json", REPO / "xiryu-contract.toml"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["result"], "PASS")
        names = {c["name"] for c in doc["contracts"]}
        self.assertEqual(
            names,
            {
                "api_audit_evidence",
                "api_audit_arguments",
                "selftest_v014_pipeline_sequence",
                "selftest_v014_tier2_plugin_contract",
                "selftest_v014_sql_migration_safe",
                "selftest_v014_vspec_plugin_tier2",
            },
        )
        by_name = {c["name"]: c for c in doc["contracts"]}
        for n in ("selftest_v014_sql_migration_safe", "selftest_v014_vspec_plugin_tier2"):
            self.assertEqual(by_name[n]["evidence"]["surface"], "native_verified_domain")
            self.assertTrue(by_name[n]["evidence"]["kernel_certified"])
        import tomllib

        manifest_data = tomllib.loads((REPO / "xiryu-contract.toml").read_text(encoding="utf-8"))
        meta_tables = {
            c["name"]: c["meta"]
            for c in manifest_data["contract"]
            if "meta" in c
        }
        self.assertEqual(
            meta_tables,
            {
                "api_audit_evidence": {},
                "selftest_v014_sql_migration_safe": {},
            },
        )
        for n in ("api_audit_evidence", "selftest_v014_sql_migration_safe"):
            self.assertTrue(by_name[n]["grounding"]["model_mutation_audited"], n)
            checks_by_kind = {ck["check"]: ck for ck in by_name[n]["checks"]}
            self.assertEqual(checks_by_kind["meta"]["status"], "PASS", n)
            self.assertEqual(checks_by_kind["meta"]["exit_code"], 0, n)
        for n in (
            "api_audit_arguments",
            "selftest_v014_pipeline_sequence",
            "selftest_v014_tier2_plugin_contract",
            "selftest_v014_vspec_plugin_tier2",
        ):
            self.assertFalse(by_name[n]["grounding"]["model_mutation_audited"], n)
        self.assertIn("tier2.toml", by_name["selftest_v014_vspec_plugin_tier2"]["frontend_plugin"])
        self.assertFalse((PLUGIN_DIR / "__pycache__").exists())

    def test_reports_enum_value_step_macro_dogfooding(self) -> None:
        schema = V014 / "reports_macros.toml"
        spec = V014 / "reports_macros.dsl"

        gate = run_native(["domain", "check", schema])
        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
        self.assertIn("Declarative gate PASSED", gate.stdout)

        chk = run_native(["check", "--domain", schema, "--json", spec])
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertEqual(_first_result(chk.stdout)["status"], "VERIFIED")

        # Negative control: swapping accepted/refused in a copy must yield VIOLATION.
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad_reports.dsl"
            bad.write_text(
                spec.read_text(encoding="utf-8").replace(
                    "forbid answer == accepted and is_hard_tamper(report)",
                    "forbid answer == refused and is_hard_tamper(report)",
                ),
                encoding="utf-8",
            )
            vio = run_native(["check", "--domain", schema, "--json", bad])
            self.assertEqual(vio.returncode, 1, vio.stdout + vio.stderr)
            self.assertEqual(_first_result(vio.stdout)["status"], "VIOLATION")


if __name__ == "__main__":
    unittest.main()
