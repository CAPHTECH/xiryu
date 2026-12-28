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

            ev = json.loads(ev_out.read_text(encoding="utf-8"))
            self.assertEqual(ev["schema"], "xiryu-contract-evidence/v1")
            self.assertEqual(len(ev["records"]), 1)
            self.assertEqual(ev["records"][0]["evidence"]["schema"], "xiryu-evidence/v1")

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


if __name__ == "__main__":
    unittest.main()
