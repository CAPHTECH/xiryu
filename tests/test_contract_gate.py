"""Integration tests for `xiryu contract check` and `action/contract-action.sh` (Issue #377)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, REPO, cadical_path, requires_cadical, requires_kernel, run_xiryu

CONTRACT_EXAMPLE = EXAMPLES / "contract_gate"
ACTION_SCRIPT = REPO / "action" / "contract-action.sh"


def _find_native_xiryu() -> Path:
    exe = ".exe" if os.name == "nt" else ""
    for prof in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / prof / f"xiryu{exe}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built")


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "xiryu-test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "xiryu-test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.invalid")
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_fixture_repo(tmp: Path) -> Path:
    dest = tmp / "repo"
    shutil.copytree(CONTRACT_EXAMPLE, dest)
    _git(dest, "init", "-b", "main")
    _git(dest, "add", ".")
    _git(dest, "commit", "-m", "baseline contract")
    return dest


@requires_cadical
@requires_kernel
class ContractGateTest(unittest.TestCase):
    def test_clean_passing_contract_all_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            json_out = out_dir / "report.json"
            ev_out = out_dir / "evidence.json"
            sarif_out = out_dir / "report.sarif"
            md_out = out_dir / "summary.md"

            res = run_xiryu(
                "contract",
                "check",
                "--json-out",
                str(json_out),
                "--evidence-out",
                str(ev_out),
                "--sarif-out",
                str(sarif_out),
                "--markdown-out",
                str(md_out),
                str(CONTRACT_EXAMPLE / "xiryu-contract.toml"),
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[contract] Result: PASS", res.stdout)
            self.assertIn("[xiryu] Scope:", res.stdout)
            self.assertIn("unmodeled:", res.stdout)
            self.assertIn("--base-ref omitted", res.stdout)

            rep = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(rep["schema"], "xiryu-contract-report/v1")
            self.assertEqual(rep["result"], "PASS")
            self.assertEqual(rep["exit_code"], 0)
            self.assertEqual(rep["summary"]["contracts_total"], 1)
            self.assertEqual(rep["summary"]["checks_total"], 5)
            self.assertEqual(rep["summary"]["passed"], 5)
            self.assertIn("--base-ref omitted", rep["unmodeled"])

            contract = rep["contracts"][0]
            self.assertEqual(contract["name"], "payment_auth")
            self.assertIn("src/payments.rs#approve", contract["code_refs"])
            self.assertIn("src/payments.rs#retry", contract["code_refs"])
            self.assertEqual(contract["evidence"]["schema"], "xiryu-evidence/v1")

            checks_by_kind = {c["check"]: c for c in contract["checks"]}
            self.assertEqual(set(checks_by_kind), {"check", "capability", "structure", "judgment", "trace_check"})
            self.assertIsNotNone(checks_by_kind["check"]["assurance"])
            self.assertTrue(checks_by_kind["check"]["scope"])
            self.assertTrue(checks_by_kind["check"]["unmodeled"])
            # Unobserved actions from trace_check are surfaced explicitly.
            trace_cov = checks_by_kind["trace_check"]["report"]["coverage"]
            self.assertIn("retry", trace_cov["unobserved_actions"])
            self.assertIn("fail", trace_cov["unobserved_actions"])
            self.assertIn("retry", checks_by_kind["trace_check"]["detail"])

            import hashlib

            ev = json.loads(ev_out.read_text(encoding="utf-8"))
            self.assertEqual(ev["schema"], "xiryu-contract-evidence/v1")
            self.assertIsNone(ev["base_ref"])
            self.assertEqual(len(ev["records"]), 1)
            ev_rec = ev["records"][0]
            self.assertEqual(ev_rec["status"], "PASS")
            self.assertEqual(ev_rec["exit_code"], 0)
            self.assertIsNone(ev_rec["diff_status"])
            self.assertEqual(ev_rec["judgment_status"], "SATISFIED")
            self.assertEqual(ev_rec["trace_check_status"], "CONFORMS")
            self.assertIsNone(ev_rec["meta_status"])
            self.assertIsNone(ev_rec["conformance_status"])
            self.assertIsNone(ev_rec["extracted_source_status"])
            self.assertEqual(
                ev_rec["grounding"],
                {
                    "model_mutation_audited": False,
                    "runtime_grounding": "trace_check",
                    "extraction_verified": None,
                },
            )
            nested_ev = ev_rec["evidence"]
            self.assertEqual(nested_ev, contract["evidence"])
            self.assertEqual(nested_ev["schema"], "xiryu-evidence/v1")
            self.assertEqual(
                nested_ev["spec_sha256"],
                hashlib.sha256((CONTRACT_EXAMPLE / "payment.dsl").read_bytes()).hexdigest(),
            )
            self.assertEqual(nested_ev["scope_kind"], "unbounded_proof")
            self.assertEqual(nested_ev["bound_steps"], 6)
            self.assertIs(nested_ev["kernel_certified"], True)
            self.assertEqual(
                nested_ev["code_refs"],
                [
                    {"path": "src/payments.rs", "symbol": "approve", "line": None, "role": "action", "decl": "approve", "id": None},
                    {"path": "src/payments.rs", "symbol": "charge", "line": None, "role": "action", "decl": "charge", "id": None},
                    {"path": "src/payments.rs", "symbol": "charge", "line": None, "role": "invariant", "decl": None, "id": "no_charge_without_approval"},
                    {"path": "src/payments.rs", "symbol": "fail", "line": None, "role": "action", "decl": "fail", "id": None},
                    {"path": "src/payments.rs", "symbol": "retry", "line": None, "role": "action", "decl": "retry", "id": None},
                    {"path": "src/payments.rs", "symbol": "retry", "line": None, "role": "invariant", "decl": None, "id": "retry_budget"},
                    {"path": "src/payments.rs", "symbol": "start_auth", "line": None, "role": "action", "decl": "start_auth", "id": None},
                ],
            )

            sarif = json.loads(sarif_out.read_text(encoding="utf-8"))
            self.assertEqual(sarif["version"], "2.1.0")
            self.assertEqual(sarif["runs"][0]["results"], [])

            md = md_out.read_text(encoding="utf-8")
            self.assertIn("### payment-boundary-demo", md)
            self.assertIn("**Scope**", md)
            self.assertIn("**Unmodeled**", md)

    def test_base_ref_clean_and_unauthorized_judgment_relaxation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_fixture_repo(Path(td))
            manifest = repo / "xiryu-contract.toml"

            clean = run_xiryu("contract", "check", "--base-ref", "main", "--json", str(manifest))
            self.assertEqual(clean.returncode, 0, msg=clean.stdout + clean.stderr)
            clean_doc = json.loads(clean.stdout)
            self.assertEqual(clean_doc["result"], "PASS")
            clean_checks = {c["check"]: c for c in clean_doc["contracts"][0]["checks"]}
            self.assertEqual(clean_checks["diff"]["status"], "MATCH")
            self.assertEqual(clean_checks["judgment"]["status"], "SATISFIED")

            # Simultaneously shrink retry limit in spec and delete J2 from judgment store.
            spec_path = repo / "payment.dsl"
            spec_path.write_text(
                spec_path.read_text(encoding="utf-8")
                .replace("retries < 2", "retries < 1")
                .replace("retries == 2", "retries == 1")
                .replace("forbid retries > 2", "forbid retries > 1"),
                encoding="utf-8",
            )
            store_path = repo / "payment.judgments.json"
            store = json.loads(store_path.read_text(encoding="utf-8"))
            store["entries"] = [e for e in store["entries"] if e["id"] != "J2"]
            store_path.write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")

            sarif_out = Path(td) / "drift.sarif"
            drifted = run_xiryu(
                "contract",
                "check",
                "--base-ref",
                "main",
                "--json",
                "--sarif-out",
                str(sarif_out),
                str(manifest),
            )
            self.assertEqual(drifted.returncode, 1, msg=drifted.stdout + drifted.stderr)
            doc = json.loads(drifted.stdout)
            self.assertEqual(doc["result"], "FAIL")
            checks = {c["check"]: c for c in doc["contracts"][0]["checks"]}
            self.assertIn(checks["diff"]["status"], {"REMOVED", "CHANGED", "ADDED"})
            self.assertIn("src/payments.rs#retry", checks["diff"]["code_refs"])
            self.assertEqual(checks["judgment"]["status"], "TAMPERED")
            self.assertEqual(checks["judgment"]["exit_code"], 1)
            self.assertIn("src/payments.rs#retry", checks["judgment"]["code_refs"])

            sarif = json.loads(sarif_out.read_text(encoding="utf-8"))
            rule_ids = {r["ruleId"] for r in sarif["runs"][0]["results"]}
            self.assertIn("xiryu-contract/diff", rule_ids)
            self.assertIn("xiryu-contract/judgment", rule_ids)
            for r in sarif["runs"][0]["results"]:
                self.assertTrue(r["properties"]["codeRefs"])

    def test_trace_missing_required_action_and_zero_matched_drift(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "fx"
            shutil.copytree(CONTRACT_EXAMPLE, dest)

            # Log missing required `charge` action -> INVALID_TRACE (exit 5).
            bad_log = dest / "payment_ok.jsonl"
            lines = bad_log.read_text(encoding="utf-8").splitlines()
            bad_log.write_text("\n".join(lines[:3]) + "\n", encoding="utf-8")

            res = run_xiryu("contract", "check", "--json", str(dest / "xiryu-contract.toml"))
            self.assertEqual(res.returncode, 5, msg=res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["result"], "INVALID_TRACE")
            tc = next(c for c in doc["contracts"][0]["checks"] if c["check"] == "trace_check")
            self.assertEqual(tc["status"], "INVALID_TRACE")
            self.assertEqual(tc["exit_code"], 5)
            self.assertIn("charge", tc["detail"])

            # Log schema drift (renamed `event` field, 0 matched transition records) -> INVALID_TRACE (exit 5).
            bad_log.write_text(
                '{"ts":"2026-01-01T00:00:00Z","event":"received","phase":"received","attempt":0,"approved":false,"charged":false}\n',
                encoding="utf-8",
            )
            res2 = run_xiryu("contract", "check", "--json", str(dest / "xiryu-contract.toml"))
            self.assertEqual(res2.returncode, 5, msg=res2.stdout + res2.stderr)
            doc2 = json.loads(res2.stdout)
            self.assertEqual(doc2["result"], "INVALID_TRACE")

    def test_trace_property_violated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "allow_bad.dsl"
            spec.write_text(
                "\n".join([
                    "mode bmc",
                    "horizon 3",
                    "states idle, bad",
                    "initial idle",
                    "roles u",
                    "transition trigger: idle -> bad by u",
                    "forbid_state bad",
                ]) + "\n",
                encoding="utf-8",
            )
            log = root / "bad.jsonl"
            log.write_text(
                "\n".join([
                    json.dumps({"state": {"state": "idle"}}),
                    json.dumps({"action": "trigger", "state": {"state": "bad"}}),
                ]) + "\n",
                encoding="utf-8",
            )
            manifest = root / "xiryu-contract.toml"
            manifest.write_text(
                "\n".join([
                    'schema = "xiryu-contract/v1"',
                    '[[contract]]',
                    'name = "bad_trace_demo"',
                    'spec = "allow_bad.dsl"',
                    'domain = "workflow"',
                    'code_refs = ["src/demo.rs#trigger"]',
                    '[contract.trace_check]',
                    'log = "bad.jsonl"',
                    'jsonl = true',
                ]) + "\n",
                encoding="utf-8",
            )
            res = run_xiryu("contract", "check", "--json", str(manifest))
            self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["result"], "FAIL")
            checks = {c["check"]: c for c in doc["contracts"][0]["checks"]}
            self.assertEqual(checks["check"]["status"], "VIOLATION")
            self.assertEqual(checks["trace_check"]["status"], "PROPERTY_VIOLATED")
            self.assertEqual(checks["trace_check"]["exit_code"], 1)
            self.assertIn("src/demo.rs#trigger", checks["trace_check"]["code_refs"])

    def test_fail_closed_invalid_manifest_and_missing_base_ref(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "s.xry"
            spec.write_text("mode bmc\nsteps 1\nvar x\ninit not x\nforbid x\n", encoding="utf-8")

            # Unknown key
            m_bad = root / "bad.toml"
            m_bad.write_text(
                'schema = "xiryu-contract/v1"\nunknown = true\n[[contract]]\nname = "a"\nspec = "s.xry"\n',
                encoding="utf-8",
            )
            res = run_xiryu("contract", "check", str(m_bad))
            self.assertEqual(res.returncode, 2)
            self.assertIn("ERROR", res.stderr)

            # Missing base ref
            m_ok = root / "ok.toml"
            m_ok.write_text(
                'schema = "xiryu-contract/v1"\n[[contract]]\nname = "a"\nspec = "s.xry"\n',
                encoding="utf-8",
            )
            res_ref = run_xiryu("contract", "check", "--base-ref", "no-such-ref", str(m_ok))
            self.assertEqual(res_ref.returncode, 2)
            self.assertIn("ERROR", res_ref.stderr)

            # Leading-dash base ref rejected (prevents git option injection)
            for bad_ref in ("--all", "-n"):
                res_dash = run_xiryu("contract", "check", f"--base-ref={bad_ref}", str(m_ok))
                self.assertEqual(res_dash.returncode, 2)
                self.assertIn("must not start with '-'", res_dash.stderr)

            # Output collision refused
            res_col = run_xiryu("contract", "check", "--json-out", str(m_ok), str(m_ok))
            self.assertEqual(res_col.returncode, 2)
            self.assertIn("ERROR", res_col.stderr)

            # Python DSFL rejected
            m_py = root / "py.toml"
            m_py.write_text(
                'schema = "xiryu-contract/v1"\n[[contract]]\nname = "a"\nspec = "s.xry"\ndomain = "approval_flow"\n',
                encoding="utf-8",
            )
            res_py = run_xiryu("contract", "check", str(m_py))
            self.assertEqual(res_py.returncode, 2)
            self.assertIn("Python DSFL", res_py.stderr)

            # Mutually exclusive domain + frontend_plugin rejected
            (root / "p.toml").write_text("", encoding="utf-8")
            (root / "j.json").write_text("{}", encoding="utf-8")
            (root / "t.jsonl").write_text("", encoding="utf-8")
            m_both = root / "both.toml"
            m_both.write_text(
                'schema = "xiryu-contract/v1"\n[[contract]]\nname = "a"\nspec = "s.xry"\ndomain = "workflow"\nfrontend_plugin = "p.toml"\n',
                encoding="utf-8",
            )
            res_both = run_xiryu("contract", "check", str(m_both))
            self.assertEqual(res_both.returncode, 2)
            self.assertIn("mutually exclusive", res_both.stderr)

            # judgment / trace_check rejected on native Tier 2 sql_migration and frontend_plugin
            for label, field_line in [
                ("sql_migration", 'domain = "sql_migration"'),
                ("plugin", 'frontend_plugin = "p.toml"'),
            ]:
                m_j = root / f"j_{label}.toml"
                m_j.write_text(
                    f'schema = "xiryu-contract/v1"\n[[contract]]\nname = "a"\nspec = "s.xry"\n{field_line}\n[contract.judgment]\nstore = "j.json"\n',
                    encoding="utf-8",
                )
                res_j = run_xiryu("contract", "check", str(m_j))
                self.assertEqual(res_j.returncode, 2, msg=res_j.stderr)
                self.assertIn("judgment checks require a declarative", res_j.stderr)

                m_t = root / f"t_{label}.toml"
                m_t.write_text(
                    f'schema = "xiryu-contract/v1"\n[[contract]]\nname = "a"\nspec = "s.xry"\n{field_line}\n[contract.trace_check]\nlog = "t.jsonl"\n',
                    encoding="utf-8",
                )
                res_t = run_xiryu("contract", "check", str(m_t))
                self.assertEqual(res_t.returncode, 2, msg=res_t.stderr)
                self.assertIn("trace_check is supported on core .xry and declarative domains only", res_t.stderr)

    def test_native_tier2_sql_migration_and_frontend_plugin_contracts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            safe_sqlm = REPO / "examples/db/expand_contract_safe.sqlm"
            shutil.copy2(safe_sqlm, root / "expand_contract_safe.sqlm")
            plugin_src = REPO / "selftest/v014/plugin"
            shutil.copytree(plugin_src, root / "plugin")

            manifest = root / "xiryu-contract.toml"
            manifest.write_text(
                "\n".join([
                    'schema = "xiryu-contract/v1"',
                    'name = "tier2-and-plugin-demo"',
                    '[[contract]]',
                    'name = "sql_safe"',
                    'spec = "expand_contract_safe.sqlm"',
                    'domain = "sql_migration"',
                    '[contract.structure]',
                    'checks = ["coverage", "determinism"]',
                    '[[contract]]',
                    'name = "vspec_t1"',
                    'spec = "plugin/verdict_matrix.vspec"',
                    'frontend_plugin = "plugin/tier1.toml"',
                    '[contract.structure]',
                    'checks = ["coverage", "determinism"]',
                    '[[contract]]',
                    'name = "vspec_t2"',
                    'spec = "plugin/verdict_matrix.vspec"',
                    'frontend_plugin = "plugin/tier2.toml"',
                    '[contract.structure]',
                    'checks = ["coverage", "determinism"]',
                ]) + "\n",
                encoding="utf-8",
            )
            _git(root, "init", "-b", "main")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "baseline")

            ev_out = Path(td) / "evidence.json"
            res = run_xiryu(
                "contract", "check",
                "--base-ref", "main",
                "--evidence-out", str(ev_out),
                "--json",
                str(manifest),
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            # P1: unsandboxed external stdio plugin warnings are forwarded to stderr while stdout stays clean JSON.
            self.assertIn("[xiryu] WARNING: unsandboxed external stdio plugin execution", res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["result"], "PASS")
            by_name = {c["name"]: c for c in doc["contracts"]}
            self.assertEqual(set(by_name), {"sql_safe", "vspec_t1", "vspec_t2"})

            # sql_migration has native_verified_domain evidence and no frontend_plugin key.
            self.assertNotIn("frontend_plugin", by_name["sql_safe"])
            self.assertEqual(by_name["sql_safe"]["evidence"]["surface"], "native_verified_domain")
            self.assertTrue(by_name["sql_safe"]["evidence"]["kernel_certified"])
            sql_checks = {c["check"]: c for c in by_name["sql_safe"]["checks"]}
            self.assertEqual(sql_checks["diff"]["status"], "MATCH")
            self.assertIn("correlated-misreading", sql_checks["diff"]["unmodeled"])

            # Tier 1 plugin records frontend_plugin and non-native evidence.
            self.assertIn("tier1.toml", by_name["vspec_t1"]["frontend_plugin"])
            self.assertFalse(by_name["vspec_t1"]["evidence"]["external_frontend"]["translation_validated"])
            t1_checks = {c["check"]: c for c in by_name["vspec_t1"]["checks"]}
            self.assertEqual(t1_checks["diff"]["status"], "MATCH")

            # Tier 2 plugin records frontend_plugin and kernel_certified native_verified_domain evidence.
            self.assertIn("tier2.toml", by_name["vspec_t2"]["frontend_plugin"])
            self.assertEqual(by_name["vspec_t2"]["evidence"]["surface"], "native_verified_domain")
            self.assertTrue(by_name["vspec_t2"]["evidence"]["kernel_certified"])
            t2_checks = {c["check"]: c for c in by_name["vspec_t2"]["checks"]}
            self.assertEqual(t2_checks["diff"]["status"], "MATCH")
            self.assertIn("correlated-misreading", t2_checks["diff"]["unmodeled"])
            self.assertIn("correlated-misreading", doc["unmodeled"])

            ev = json.loads(ev_out.read_text(encoding="utf-8"))
            ev_by_name = {r["contract"]: r for r in ev["records"]}
            self.assertNotIn("frontend_plugin", ev_by_name["sql_safe"])
            self.assertIn("tier1.toml", ev_by_name["vspec_t1"]["frontend_plugin"])
            self.assertIn("tier2.toml", ev_by_name["vspec_t2"]["frontend_plugin"])

            # P2: switching vspec_t1 from tier1.toml to existing tier2.toml without editing either
            # file must disclose the selection change in diff unmodeled.
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace(
                    'frontend_plugin = "plugin/tier1.toml"',
                    'frontend_plugin = "plugin/tier2.toml"',
                ),
                encoding="utf-8",
            )
            switched = run_xiryu("contract", "check", "--base-ref", "main", "--json", str(manifest))
            self.assertEqual(switched.returncode, 0, msg=switched.stdout + switched.stderr)
            sw_doc = json.loads(switched.stdout)
            sw_by_name = {c["name"]: c for c in sw_doc["contracts"]}
            sw_t1_diff = {c["check"]: c for c in sw_by_name["vspec_t1"]["checks"]}["diff"]
            self.assertIn("frontend_plugin selection changed since main", sw_t1_diff["unmodeled"])

            # P2: malformed baseline manifest must NOT claim the contract was absent at base_ref.
            mal_repo = Path(td) / "mal_repo"
            mal_repo.mkdir()
            shutil.copy2(safe_sqlm, mal_repo / "s.sqlm")
            mal_manifest = mal_repo / "xiryu-contract.toml"
            mal_manifest.write_text(
                'schema = "xiryu-contract/v1"\n[[contract]]\nname = "sql"\nspec = "s.sqlm"\ndomain = "sql_migration"\ninvalid = [\n',
                encoding="utf-8",
            )
            _git(mal_repo, "init", "-b", "main")
            _git(mal_repo, "add", ".")
            _git(mal_repo, "commit", "-m", "malformed baseline")
            mal_manifest.write_text(
                'schema = "xiryu-contract/v1"\n[[contract]]\nname = "sql"\nspec = "s.sqlm"\ndomain = "sql_migration"\n',
                encoding="utf-8",
            )
            mal_res = run_xiryu("contract", "check", "--base-ref", "main", "--json", str(mal_manifest))
            self.assertEqual(mal_res.returncode, 0, msg=mal_res.stdout + mal_res.stderr)
            mal_diff = {c["check"]: c for c in json.loads(mal_res.stdout)["contracts"][0]["checks"]}["diff"]
            self.assertIn("could not be read or parsed", mal_diff["unmodeled"])
            self.assertNotIn("did not define contract", mal_diff["unmodeled"])

            # P2: tracked manifest whose git blob object is missing must report unreadable, not absent.
            blob_sha = _git(mal_repo, "rev-parse", "main:xiryu-contract.toml")
            blob_path = mal_repo / ".git" / "objects" / blob_sha[:2] / blob_sha[2:]
            blob_path.unlink()
            miss_res = run_xiryu("contract", "check", "--base-ref", "main", "--json", str(mal_manifest))
            self.assertEqual(miss_res.returncode, 0, msg=miss_res.stdout + miss_res.stderr)
            miss_diff = {c["check"]: c for c in json.loads(miss_res.stdout)["contracts"][0]["checks"]}["diff"]
            self.assertIn("could not be read or parsed", miss_diff["unmodeled"])
            self.assertNotIn("did not exist", miss_diff["unmodeled"])

            # P3: manifest filename starting with pathspec magic (':') must be treated literally.
            if os.name != "nt":
                lit_repo = Path(td) / "lit_repo"
                lit_repo.mkdir()
                shutil.copy2(safe_sqlm, lit_repo / "s.sqlm")
                lit_manifest = lit_repo / ":manifest.toml"
                lit_manifest.write_text(
                    'schema = "xiryu-contract/v1"\n[[contract]]\nname = "sql"\nspec = "s.sqlm"\ndomain = "sql_migration"\n',
                    encoding="utf-8",
                )
                _git(lit_repo, "init", "-b", "main")
                _git(lit_repo, "--literal-pathspecs", "add", "--", "s.sqlm", ":manifest.toml")
                _git(lit_repo, "commit", "-m", "literal pathspec manifest")
                lit_res = run_xiryu("contract", "check", "--base-ref", "main", "--json", str(lit_manifest))
                self.assertEqual(lit_res.returncode, 0, msg=lit_res.stdout + lit_res.stderr)
                lit_diff = {c["check"]: c for c in json.loads(lit_res.stdout)["contracts"][0]["checks"]}["diff"]
                self.assertNotIn("did not exist", lit_diff["unmodeled"])
                self.assertNotIn("could not be read or parsed", lit_diff["unmodeled"])

    def test_contract_action_script_outputs_and_summary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gh_out = root / "github_output.txt"
            gh_summary = root / "summary.md"
            env = os.environ.copy()
            env["INPUT_XIRYU_PATH"] = str(_find_native_xiryu())
            env["INPUT_MANIFEST"] = str(CONTRACT_EXAMPLE / "xiryu-contract.toml")
            env["INPUT_BASE_REF"] = ""
            env["PR_BASE_SHA"] = ""
            env["INPUT_JSON_FILE"] = str(root / "c.json")
            env["INPUT_EVIDENCE_FILE"] = str(root / "c.ev.json")
            env["INPUT_SARIF_FILE"] = str(root / "c.sarif")
            env["INPUT_MARKDOWN_FILE"] = str(root / "c.md")
            env["GITHUB_OUTPUT"] = str(gh_out)
            env["GITHUB_STEP_SUMMARY"] = str(gh_summary)
            cad = cadical_path()
            if cad:
                env["XIRYU_CADICAL"] = str(cad)

            proc = subprocess.run(
                ["bash", str(ACTION_SCRIPT), "run"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            out_kv = dict(
                line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line
            )
            self.assertEqual(out_kv["exit-code"], "0")
            self.assertTrue(Path(out_kv["json-file"]).is_file())
            self.assertTrue(Path(out_kv["evidence-file"]).is_file())
            self.assertTrue(Path(out_kv["sarif-file"]).is_file())
            self.assertTrue(Path(out_kv["markdown-file"]).is_file())
            self.assertIn("payment-boundary-demo", gh_summary.read_text(encoding="utf-8"))

            # Reject leading-dash base-ref in action script before calling git.
            env_dash = env.copy()
            env_dash["INPUT_BASE_REF"] = "--all"
            proc_dash = subprocess.run(
                ["bash", str(ACTION_SCRIPT), "run"],
                env=env_dash,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_dash.returncode, 2)
            self.assertIn("must not start with '-'", proc_dash.stderr)


@requires_cadical
@requires_kernel
class ContractGroundingGateTest(unittest.TestCase):
    def _write_obs_and_driver(self, root: Path, *, drifted: bool, dir_with_spaces: bool = False) -> tuple[Path, Path]:
        obs = root / "obs.toml"
        obs.write_text(
            'schema = "xiryu-obs/v1"\n'
            '[map]\n'
            'paid = "$.paid"\n',
            encoding="utf-8",
        )
        driver_dir = root / ("driver dir with spaces" if dir_with_spaces else "driver")
        driver_dir.mkdir(parents=True, exist_ok=True)
        driver = driver_dir / "impl.py"
        # Simple xiryu-stdio/v1 driver matching/drifting from a 1-var boolean spec.
        if drifted:
            body = (
                "import json, sys\n"
                "paid = False\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    op = msg['op']\n"
                "    if op == 'handshake':\n"
                "        print(json.dumps({'protocol': 'xiryu-stdio/v1', 'env': [], 'parallel': False}), flush=True)\n"
                "    elif op == 'reset':\n"
                "        paid = False\n"
                "        print(json.dumps({'state': {'paid': paid}}), flush=True)\n"
                "    elif op == 'step':\n"
                "        paid = True\n"
                "        print(json.dumps({'outcome': 'applied', 'state': {'paid': False}}), flush=True)\n"
            )
        else:
            body = (
                "import json, sys\n"
                "paid = False\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    op = msg['op']\n"
                "    if op == 'handshake':\n"
                "        print(json.dumps({'protocol': 'xiryu-stdio/v1', 'env': [], 'parallel': False}), flush=True)\n"
                "    elif op == 'reset':\n"
                "        paid = False\n"
                "        print(json.dumps({'state': {'paid': paid}}), flush=True)\n"
                "    elif op == 'step':\n"
                "        if msg['action'] == 'pay' and not paid:\n"
                "            paid = True\n"
                "            print(json.dumps({'outcome': 'applied', 'state': {'paid': paid}}), flush=True)\n"
                "        else:\n"
                "            print(json.dumps({'outcome': 'rejected', 'state': {'paid': paid}}), flush=True)\n"
            )
        driver.write_text(body, encoding="utf-8")
        return obs, driver

    def test_meta_gate_fail_on_survived_and_pass_with_allow_survived(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_dsl = root / "redundant.dsl"
            spec_dsl.write_text(
                "mode induction\n"
                "horizon 4\n"
                "states s0, s1\n"
                "initial s0\n"
                "roles worker\n"
                "flags approved\n"
                "transition go: s0 -> s1 by worker set approved\n"
                "transition stay: s0 -> s0 by worker when not approved\n"
                "forbid_state s1 when not approved\n",
                encoding="utf-8",
            )
            # First run xiryu meta directly to obtain an exact surviving mutant label.
            meta_json = root / "meta.json"
            meta_res = run_xiryu(
                "meta",
                "--domain",
                "workflow",
                "--json-out",
                str(meta_json),
                str(spec_dsl),
            )
            self.assertEqual(meta_res.returncode, 1, msg=meta_res.stdout + meta_res.stderr)
            meta_doc = json.loads(meta_json.read_text(encoding="utf-8"))
            survived = [m["label"] for m in meta_doc["weakening_mutants"] if m["status"] == "SURVIVED"]
            self.assertTrue(survived, msg=f"expected surviving mutant in {meta_doc}")

            # 1) Without allow_survived -> FAIL exit 1, model_mutation_audited=False, runtime_grounding=none.
            manifest = root / "xiryu-contract.toml"
            md_out = root / "summary.md"
            sarif_out = root / "out.sarif"
            ev_out = root / "ev.json"
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "redundant_model"\n'
                'spec = "redundant.dsl"\n'
                'domain = "workflow"\n'
                '[contract.meta]\n'
                'strict = false\n',
                encoding="utf-8",
            )
            res = run_xiryu(
                "contract",
                "check",
                "--json",
                "--markdown-out",
                str(md_out),
                "--sarif-out",
                str(sarif_out),
                "--evidence-out",
                str(ev_out),
                str(manifest),
            )
            self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            c = doc["contracts"][0]
            self.assertEqual(c["grounding"]["model_mutation_audited"], False)
            self.assertEqual(c["grounding"]["runtime_grounding"], "none")
            self.assertIsNone(c["grounding"]["extraction_verified"])
            checks = {ck["check"]: ck for ck in c["checks"]}
            self.assertEqual(checks["meta"]["exit_code"], 1)

            md = md_out.read_text(encoding="utf-8")
            self.assertIn("model-only; unmodeled: whether the implementation can take this run", md)

            sarif = json.loads(sarif_out.read_text(encoding="utf-8"))
            rule_ids = {r["ruleId"] for r in sarif["runs"][0]["results"]}
            self.assertIn("xiryu-contract/meta", rule_ids)

            ev = json.loads(ev_out.read_text(encoding="utf-8"))
            self.assertEqual(ev["records"][0]["grounding"]["model_mutation_audited"], False)
            self.assertEqual(ev["records"][0]["grounding"]["runtime_grounding"], "none")

            # 2) With exact surviving mutant labels in allow_survived -> PASS exit 0, model_mutation_audited=True.
            allow_toml = ", ".join(json.dumps(lbl) for lbl in survived)
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "redundant_model"\n'
                'spec = "redundant.dsl"\n'
                'domain = "workflow"\n'
                '[contract.meta]\n'
                f'allow_survived = [{allow_toml}]\n',
                encoding="utf-8",
            )
            res_ok = run_xiryu("contract", "check", "--json", str(manifest))
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)
            doc_ok = json.loads(res_ok.stdout)
            self.assertEqual(doc_ok["contracts"][0]["grounding"]["model_mutation_audited"], True)
            self.assertEqual(doc_ok["contracts"][0]["grounding"]["runtime_grounding"], "none")

            # 3) Unused allow_survived label: allowed with disclosure when strict=false, FAIL exit 1 when strict=true (M2).
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "redundant_model"\n'
                'spec = "redundant.dsl"\n'
                'domain = "workflow"\n'
                '[contract.meta]\n'
                f'allow_survived = [{allow_toml}, "nonexistent_mutant"]\n',
                encoding="utf-8",
            )
            res_unused_nonstrict = run_xiryu("contract", "check", "--json", str(manifest))
            self.assertEqual(res_unused_nonstrict.returncode, 0, msg=res_unused_nonstrict.stdout + res_unused_nonstrict.stderr)
            ns_checks = {ck["check"]: ck for ck in json.loads(res_unused_nonstrict.stdout)["contracts"][0]["checks"]}
            self.assertIn("nonexistent_mutant", ns_checks["meta"]["detail"])
            self.assertIn("nonexistent_mutant", ns_checks["meta"]["report"]["unused_allow_survived"])

            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "redundant_model"\n'
                'spec = "redundant.dsl"\n'
                'domain = "workflow"\n'
                '[contract.meta]\n'
                'strict = true\n'
                f'allow_survived = [{allow_toml}, "nonexistent_mutant"]\n',
                encoding="utf-8",
            )
            res_unused_strict = run_xiryu("contract", "check", "--json", str(manifest))
            self.assertEqual(res_unused_strict.returncode, 1, msg=res_unused_strict.stdout + res_unused_strict.stderr)
            st_doc = json.loads(res_unused_strict.stdout)
            self.assertEqual(st_doc["contracts"][0]["grounding"]["model_mutation_audited"], False)

            # 4) Unknown key `max_states` and core .xry `strict = true` fail closed exit 2.
            spec = root / "redundant.xry"
            spec.write_text("mode bmc\nsteps 1\nvar x\ninit not x\nforbid x\n", encoding="utf-8")
            manifest_bad = root / "bad_meta.toml"
            manifest_bad.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "bad"\n'
                'spec = "redundant.dsl"\n'
                'domain = "workflow"\n'
                '[contract.meta]\n'
                'max_states = 100\n',
                encoding="utf-8",
            )
            bad_res = run_xiryu("contract", "check", str(manifest_bad))
            self.assertEqual(bad_res.returncode, 2)
            self.assertIn("max_states", bad_res.stderr)

            manifest_core_strict = root / "core_strict.toml"
            manifest_core_strict.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "bad_core"\n'
                'spec = "redundant.xry"\n'
                '[contract.meta]\n'
                'strict = true\n',
                encoding="utf-8",
            )
            bad_core = run_xiryu("contract", "check", str(manifest_core_strict))
            self.assertEqual(bad_core.returncode, 2)

    def test_conformance_gate_allow_exec_warning_drift_pass_and_argv_spaces(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "pay.xry"
            spec.write_text(
                "mode bmc\n"
                "steps 2\n"
                "var paid\n"
                "init not paid\n"
                "action pay: not paid => next.paid\n"
                "invariant true\n",
                encoding="utf-8",
            )
            sentinel = root / "spawned.txt"
            spy = root / "spy.py"
            spy.write_text(
                f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\n",
                encoding="utf-8",
            )
            obs, _ = self._write_obs_and_driver(root, drifted=False)
            manifest = root / "xiryu-contract.toml"
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "pay_conf"\n'
                'spec = "pay.xry"\n'
                '[contract.conformance]\n'
                f'cmd = [{json.dumps(sys.executable)}, {json.dumps(str(spy))}]\n'
                'obs = "obs.toml"\n'
                'timeout_ms = 5000\n',
                encoding="utf-8",
            )
            # 1) Missing --allow-exec -> ERROR exit 2 without spawning anything.
            no_exec = run_xiryu("contract", "check", str(manifest))
            self.assertEqual(no_exec.returncode, 2, msg=no_exec.stdout + no_exec.stderr)
            self.assertIn("--allow-exec", no_exec.stderr)
            self.assertFalse(sentinel.exists(), "command must NOT spawn without --allow-exec")

            # 2) Drifted driver with --allow-exec -> FAIL exit 1, stderr warning, runtime_grounding=none.
            _, drifted_driver = self._write_obs_and_driver(root, drifted=True)
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "pay_conf"\n'
                'spec = "pay.xry"\n'
                '[contract.conformance]\n'
                f'cmd = [{json.dumps(sys.executable)}, {json.dumps(str(drifted_driver))}]\n'
                'obs = "obs.toml"\n'
                'timeout_ms = 5000\n',
                encoding="utf-8",
            )
            sarif_out = root / "conf.sarif"
            md_out = root / "conf.md"
            drift_res = run_xiryu(
                "contract",
                "check",
                "--allow-exec",
                "--json",
                "--sarif-out",
                str(sarif_out),
                "--markdown-out",
                str(md_out),
                str(manifest),
            )
            self.assertEqual(drift_res.returncode, 1, msg=drift_res.stdout + drift_res.stderr)
            self.assertIn(
                "[xiryu] WARNING: unsandboxed conformance command execution:",
                drift_res.stderr,
            )
            drift_doc = json.loads(drift_res.stdout)
            self.assertEqual(drift_doc["contracts"][0]["grounding"]["runtime_grounding"], "none")
            self.assertIn(
                "model-only; unmodeled: whether the implementation can take this run",
                md_out.read_text(encoding="utf-8"),
            )
            sarif_doc = json.loads(sarif_out.read_text(encoding="utf-8"))
            self.assertIn(
                "xiryu-contract/conformance",
                {r["ruleId"] for r in sarif_doc["runs"][0]["results"]},
            )

            # 3) Matching driver located inside directory with spaces -> PASS exit 0, runtime_grounding=conformance.
            _, ok_driver = self._write_obs_and_driver(root, drifted=False, dir_with_spaces=True)
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "pay_conf"\n'
                'spec = "pay.xry"\n'
                '[contract.conformance]\n'
                f'cmd = [{json.dumps(sys.executable)}, {json.dumps(str(ok_driver))}]\n'
                'obs = "obs.toml"\n'
                'timeout_ms = 5000\n',
                encoding="utf-8",
            )
            ok_res = run_xiryu("contract", "check", "--allow-exec", "--json", str(manifest))
            self.assertEqual(ok_res.returncode, 0, msg=ok_res.stdout + ok_res.stderr)
            warning_lines = [
                ln for ln in ok_res.stderr.splitlines()
                if ln.startswith("[xiryu] WARNING: unsandboxed conformance command execution:")
            ]
            self.assertEqual(len(warning_lines), 1, msg=f"expected exactly 1 warning line, got: {ok_res.stderr!r}")
            ok_doc = json.loads(ok_res.stdout)
            self.assertEqual(ok_doc["contracts"][0]["grounding"]["runtime_grounding"], "conformance")

            # 3b) COVERAGE_INSUFFICIENT (exit 3) when require_action_coverage=true and action never enabled/applied -> runtime_grounding=none.
            spec_two = root / "pay2.xry"
            spec_two.write_text(
                "mode bmc\n"
                "steps 2\n"
                "var paid\n"
                "var ready\n"
                "init not paid and not ready\n"
                "action pay: not paid => next.paid\n"
                "action refund: ready => not next.paid\n"
                "invariant true\n",
                encoding="utf-8",
            )
            obs_two = root / "obs2.toml"
            obs_two.write_text(
                'schema = "xiryu-obs/v1"\n'
                'hidden = ["ready"]\n'
                '[map]\n'
                'paid = "$.paid"\n',
                encoding="utf-8",
            )
            cov_manifest = root / "cov.toml"
            cov_manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "pay_cov"\n'
                'spec = "pay2.xry"\n'
                '[contract.conformance]\n'
                f'cmd = [{json.dumps(sys.executable)}, {json.dumps(str(ok_driver))}]\n'
                'obs = "obs2.toml"\n'
                'require_action_coverage = true\n'
                'timeout_ms = 5000\n',
                encoding="utf-8",
            )
            cov_res = run_xiryu("contract", "check", "--allow-exec", "--json", str(cov_manifest))
            self.assertEqual(cov_res.returncode, 3, msg=cov_res.stdout + cov_res.stderr)
            self.assertEqual(json.loads(cov_res.stdout)["contracts"][0]["grounding"]["runtime_grounding"], "none")

            # 3c) Missing conformance binary -> ERROR exit 2 with JSON artifact and runtime_grounding=none.
            miss_bin = root / "miss_bin.toml"
            miss_bin.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "pay_miss_bin"\n'
                'spec = "pay.xry"\n'
                '[contract.conformance]\n'
                'cmd = ["/definitely/missing/xiryu-driver-binary"]\n'
                'obs = "obs.toml"\n'
                'timeout_ms = 2000\n',
                encoding="utf-8",
            )
            miss_bin_res = run_xiryu("contract", "check", "--allow-exec", "--json", str(miss_bin))
            self.assertEqual(miss_bin_res.returncode, 2, msg=miss_bin_res.stdout + miss_bin_res.stderr)
            miss_bin_doc = json.loads(miss_bin_res.stdout)
            self.assertEqual(miss_bin_doc["contracts"][0]["grounding"]["runtime_grounding"], "none")

            # 3d) Both trace_check and conformance passing -> runtime_grounding == "both".
            trace_log = root / "pay.jsonl"
            trace_log.write_text(
                json.dumps({"state": {"paid": False}}) + "\n"
                + json.dumps({"action": "pay", "state": {"paid": True}}) + "\n",
                encoding="utf-8",
            )
            both_manifest = root / "both.toml"
            both_manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "pay_both"\n'
                'spec = "pay.xry"\n'
                '[contract.trace_check]\n'
                'log = "pay.jsonl"\n'
                'jsonl = true\n'
                '[contract.conformance]\n'
                f'cmd = [{json.dumps(sys.executable)}, {json.dumps(str(ok_driver))}]\n'
                'obs = "obs.toml"\n'
                'timeout_ms = 5000\n',
                encoding="utf-8",
            )
            both_res = run_xiryu("contract", "check", "--allow-exec", "--json", str(both_manifest))
            self.assertEqual(both_res.returncode, 0, msg=both_res.stdout + both_res.stderr)
            self.assertEqual(json.loads(both_res.stdout)["contracts"][0]["grounding"]["runtime_grounding"], "both")

            # 4) --*-out overwrite protection rejects overwriting obs.
            collide = run_xiryu(
                "contract",
                "check",
                "--allow-exec",
                "--json-out",
                str(obs),
                str(manifest),
            )
            self.assertEqual(collide.returncode, 2, msg=collide.stdout + collide.stderr)

            # 5) Action script rejects invalid INPUT_ALLOW_EXEC and refuses without true.
            env = os.environ.copy()
            env["INPUT_XIRYU_PATH"] = str(_find_native_xiryu())
            env["INPUT_MANIFEST"] = str(manifest)
            env["INPUT_ALLOW_EXEC"] = "maybe"
            env["INPUT_BASE_REF"] = ""
            env["PR_BASE_SHA"] = ""
            env["INPUT_JSON_FILE"] = str(root / "a.json")
            env["INPUT_EVIDENCE_FILE"] = str(root / "a.ev.json")
            env["INPUT_SARIF_FILE"] = str(root / "a.sarif")
            env["INPUT_MARKDOWN_FILE"] = str(root / "a.md")
            cad = cadical_path()
            if cad:
                env["XIRYU_CADICAL"] = str(cad)
            bad_action = subprocess.run(
                ["bash", str(ACTION_SCRIPT), "run"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(bad_action.returncode, 2)
            self.assertIn("allow-exec", bad_action.stderr)

    def test_extracted_source_compose_and_sql_drift_crlf_and_missing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compose_src = root / "compose.yml"
            shutil.copy2(EXAMPLES / "guard" / "compose_safe" / "compose.yml", compose_src)
            ext_cfg = run_xiryu("domain", "extract", "compose", str(compose_src))
            self.assertEqual(ext_cfg.returncode, 0, msg=ext_cfg.stderr)
            cfg_dsl = root / "extracted.dsl"
            cfg_dsl.write_text(ext_cfg.stdout, encoding="utf-8")
            wrapper_dsl = root / "compose_checked.dsl"
            wrapper_dsl.write_text(
                'mode bmc\n'
                'include extracted.dsl\n'
                'forbid svc_db_public\n',
                encoding="utf-8",
            )

            # Matching compose extraction -> PASS exit 0, extraction_verified=True.
            manifest = root / "compose-contract.toml"
            manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "compose_cfg"\n'
                'spec = "compose_checked.dsl"\n'
                'domain = "config_policy"\n'
                '[contract.extracted_source]\n'
                'extractor = "compose"\n'
                'inputs = ["compose.yml"]\n'
                'target = "extracted.dsl"\n',
                encoding="utf-8",
            )
            ok = run_xiryu("contract", "check", "--json", str(manifest))
            self.assertEqual(ok.returncode, 0, msg=ok.stdout + ok.stderr)
            ok_doc = json.loads(ok.stdout)
            self.assertEqual(ok_doc["contracts"][0]["grounding"]["extraction_verified"], True)

            # CRLF-only line endings still PASS.
            cfg_dsl.write_bytes(ext_cfg.stdout.replace("\n", "\r\n").encode("utf-8"))
            crlf_ok = run_xiryu("contract", "check", "--json", str(manifest))
            self.assertEqual(crlf_ok.returncode, 0, msg=crlf_ok.stdout + crlf_ok.stderr)

            # Hand-edited comment/pragma -> FAIL exit 1, extraction_verified=False, SARIF rule.
            cfg_dsl.write_text("# hand-edited comment\n" + ext_cfg.stdout, encoding="utf-8")
            sarif_out = root / "ext.sarif"
            drift = run_xiryu(
                "contract",
                "check",
                "--json",
                "--sarif-out",
                str(sarif_out),
                str(manifest),
            )
            self.assertEqual(drift.returncode, 1, msg=drift.stdout + drift.stderr)
            drift_doc = json.loads(drift.stdout)
            self.assertEqual(drift_doc["contracts"][0]["grounding"]["extraction_verified"], False)
            self.assertIn(
                "xiryu-contract/extracted-source",
                {r["ruleId"] for r in json.loads(sarif_out.read_text(encoding="utf-8"))["runs"][0]["results"]},
            )

            # Overwrite protection rejects overwriting inputs and target.
            collide_in = run_xiryu("contract", "check", "--json-out", str(compose_src), str(manifest))
            self.assertEqual(collide_in.returncode, 2)
            collide_target = run_xiryu("contract", "check", "--json-out", str(cfg_dsl), str(manifest))
            self.assertEqual(collide_target.returncode, 2)

            # SQL extractor: matching -> PASS, edited pragma -> FAIL, missing input -> ERROR exit 2, "auto" -> ERROR exit 2.
            sql_dir = root / "sql"
            shutil.copytree(EXAMPLES / "db" / "sql_pr_safe", sql_dir)
            ext_sql = run_xiryu("domain", "sql-extract", "--dialect", "postgres", str(sql_dir))
            self.assertEqual(ext_sql.returncode, 0, msg=ext_sql.stderr)
            sqlm = root / "mig.sqlm"
            sqlm.write_text(ext_sql.stdout, encoding="utf-8")
            sql_manifest = root / "sql-contract.toml"
            sql_manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "sql_mig"\n'
                'spec = "mig.sqlm"\n'
                'domain = "sql_migration"\n'
                '[contract.extracted_source]\n'
                'extractor = "postgres"\n'
                'inputs = ["sql"]\n',
                encoding="utf-8",
            )
            sql_ok = run_xiryu("contract", "check", "--json", str(sql_manifest))
            self.assertEqual(sql_ok.returncode, 0, msg=sql_ok.stdout + sql_ok.stderr)
            self.assertEqual(json.loads(sql_ok.stdout)["contracts"][0]["grounding"]["extraction_verified"], True)

            sqlm.write_text("-- xiryu: tampered pragma\n" + ext_sql.stdout, encoding="utf-8")
            sql_drift = run_xiryu("contract", "check", "--json", str(sql_manifest))
            self.assertEqual(sql_drift.returncode, 1, msg=sql_drift.stdout + sql_drift.stderr)
            self.assertEqual(json.loads(sql_drift.stdout)["contracts"][0]["grounding"]["extraction_verified"], False)

            missing_manifest = root / "missing.toml"
            missing_manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "sql_missing"\n'
                'spec = "mig.sqlm"\n'
                'domain = "sql_migration"\n'
                '[contract.extracted_source]\n'
                'extractor = "postgres"\n'
                'inputs = ["does_not_exist.sql"]\n',
                encoding="utf-8",
            )
            miss_sarif = root / "miss.sarif"
            miss_ev = root / "miss.ev.json"
            miss_md = root / "miss.md"
            miss_res = run_xiryu(
                "contract",
                "check",
                "--json",
                "--sarif-out",
                str(miss_sarif),
                "--evidence-out",
                str(miss_ev),
                "--markdown-out",
                str(miss_md),
                str(missing_manifest),
            )
            self.assertEqual(miss_res.returncode, 2)
            miss_doc = json.loads(miss_res.stdout)
            self.assertEqual(miss_doc["contracts"][0]["grounding"]["extraction_verified"], False)
            self.assertIn(
                "xiryu-contract/extracted-source",
                {r["ruleId"] for r in json.loads(miss_sarif.read_text(encoding="utf-8"))["runs"][0]["results"]},
            )
            self.assertEqual(
                json.loads(miss_ev.read_text(encoding="utf-8"))["records"][0]["grounding"]["extraction_verified"],
                False,
            )
            self.assertIn("sql_missing", miss_md.read_text(encoding="utf-8"))

            # ignore_kind = [] rejected on compose and postgres (M4).
            for bad_name, bad_ext, bad_in in [
                ("ik_compose.toml", "compose", "compose.yml"),
                ("ik_sql.toml", "postgres", "sql"),
            ]:
                ik_m = root / bad_name
                ik_m.write_text(
                    'schema = "xiryu-contract/v1"\n'
                    '[[contract]]\n'
                    'name = "ik_bad"\n'
                    'spec = "mig.sqlm"\n'
                    'domain = "sql_migration"\n'
                    '[contract.extracted_source]\n'
                    f'extractor = "{bad_ext}"\n'
                    f'inputs = ["{bad_in}"]\n'
                    'ignore_kind = []\n',
                    encoding="utf-8",
                )
                ik_res = run_xiryu("contract", "check", str(ik_m))
                self.assertEqual(ik_res.returncode, 2, msg=ik_res.stdout + ik_res.stderr)
                self.assertIn("ignore_kind", ik_res.stderr)

            # Implicit .sqlm native Tier 2 meta (no domain key) matches explicit domain = "sql_migration" (H3).
            sql_explicit = root / "sql_explicit.toml"
            sql_explicit.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "sql_meta_explicit"\n'
                'spec = "mig.sqlm"\n'
                'domain = "sql_migration"\n'
                '[contract.meta]\n'
                'include_synthetic = true\n',
                encoding="utf-8",
            )
            exp_res = run_xiryu("contract", "check", "--json", str(sql_explicit))
            exp_doc = json.loads(exp_res.stdout)
            sql_implicit = root / "sql_implicit.toml"
            sql_implicit.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "sql_meta_implicit"\n'
                'spec = "mig.sqlm"\n'
                '[contract.meta]\n'
                'include_synthetic = true\n',
                encoding="utf-8",
            )
            imp_res = run_xiryu("contract", "check", "--json", str(sql_implicit))
            imp_doc = json.loads(imp_res.stdout)
            # Pin expected verdict and grounding independently (not only implicit == explicit).
            self.assertEqual(exp_res.returncode, 0, msg=exp_res.stdout + exp_res.stderr)
            self.assertEqual(imp_res.returncode, 0, msg=imp_res.stdout + imp_res.stderr)
            self.assertEqual(
                imp_doc["contracts"][0]["grounding"],
                {"model_mutation_audited": True, "runtime_grounding": "none", "extraction_verified": None},
            )
            self.assertEqual(
                exp_doc["contracts"][0]["grounding"],
                {"model_mutation_audited": True, "runtime_grounding": "none", "extraction_verified": None},
            )
            imp_checks = {ck["check"]: ck for ck in imp_doc["contracts"][0]["checks"]}
            exp_checks = {ck["check"]: ck for ck in exp_doc["contracts"][0]["checks"]}
            self.assertEqual(imp_checks["meta"]["report"]["surface"], "native_verified_domain")
            self.assertEqual(imp_checks["meta"]["status"], "PASS")
            self.assertEqual(exp_checks["meta"]["status"], "PASS")
            self.assertEqual(imp_checks["meta"]["exit_code"], 0)
            self.assertEqual(exp_checks["meta"]["exit_code"], 0)

            # Implicit .sqlm with --base-ref runs native diff (never UNSUPPORTED_CORE_DIFF) (r3 H2).
            imp_repo = root / "imp_sqlm_repo"
            imp_repo.mkdir()
            shutil.copy2(sqlm, imp_repo / "mig.sqlm")
            imp_diff_manifest = imp_repo / "xiryu-contract.toml"
            imp_diff_manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "sql_imp_diff"\n'
                'spec = "mig.sqlm"\n',
                encoding="utf-8",
            )
            _git(imp_repo, "init", "-b", "main")
            _git(imp_repo, "add", ".")
            _git(imp_repo, "commit", "-m", "baseline sqlm")
            imp_diff_res = run_xiryu("contract", "check", "--base-ref", "main", "--json", str(imp_diff_manifest))
            self.assertEqual(imp_diff_res.returncode, 0, msg=imp_diff_res.stdout + imp_diff_res.stderr)
            imp_diff_checks = {ck["check"]: ck for ck in json.loads(imp_diff_res.stdout)["contracts"][0]["checks"]}
            self.assertEqual(imp_diff_checks["diff"]["status"], "MATCH")

            # Implicit .sqlm rejects trace_check just like explicit domain = "sql_migration" (H3).
            dummy_log = root / "dummy.jsonl"
            dummy_log.write_text("{}\n", encoding="utf-8")
            sql_imp_trace = root / "sql_imp_trace.toml"
            sql_imp_trace.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "sql_imp_trace"\n'
                'spec = "mig.sqlm"\n'
                '[contract.trace_check]\n'
                'log = "dummy.jsonl"\n',
                encoding="utf-8",
            )
            tr_res = run_xiryu("contract", "check", str(sql_imp_trace))
            self.assertEqual(tr_res.returncode, 2, msg=tr_res.stdout + tr_res.stderr)
            self.assertIn("trace_check", tr_res.stderr)

            auto_manifest = root / "auto.toml"
            auto_manifest.write_text(
                'schema = "xiryu-contract/v1"\n'
                '[[contract]]\n'
                'name = "auto_bad"\n'
                'spec = "extracted.dsl"\n'
                'domain = "config_policy"\n'
                '[contract.extracted_source]\n'
                'extractor = "auto"\n'
                'inputs = ["compose.yml"]\n',
                encoding="utf-8",
            )
            auto_res = run_xiryu("contract", "check", str(auto_manifest))
            self.assertEqual(auto_res.returncode, 2)
            self.assertIn("auto", auto_res.stderr)


if __name__ == "__main__":
    unittest.main()
