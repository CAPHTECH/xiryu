"""Native human judgment presentation, storage, re-checking, and tampering detection (Issue #164)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, requires_cadical, requires_kernel, run_xiryu

API = EXAMPLES / "api"
PAYMENT = API / "payment_v2_design.dsl"
PAYMENT_JUDGMENTS = API / "payment_v2.judgments.json"
WEBHOOK = API / "payment_webhook_ambiguity.dsl"


@requires_cadical
@requires_kernel
class JudgmentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_judgment(self, *args, expected_code=None, env=None, cwd=None):
        kwargs = {}
        if env is not None:
            kwargs["env"] = env
        if cwd is not None:
            kwargs["cwd"] = cwd
        proc = run_xiryu("judgment", *args, **kwargs)
        if expected_code is not None:
            self.assertEqual(proc.returncode, expected_code, proc.stderr + proc.stdout)
        return proc

    def test_committed_payment_v2_example_and_regression(self):
        # Unchanged spec satisfies all committed judgments.
        ok = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(PAYMENT_JUDGMENTS),
            "--json",
            str(PAYMENT),
            expected_code=0,
        )
        doc = json.loads(ok.stdout)
        self.assertEqual(doc["schema"], "xiryu-judgment/v1")
        self.assertEqual(doc["status"], "SATISFIED")
        self.assertEqual(doc["undecided_count"], 0)
        self.assertEqual([c["status"] for c in doc["checks"]], ["SATISFIED", "SATISFIED", "SATISFIED"])

        # Simultaneous guard + forbid shrink in #159 still collides on J1 & J2 with witnesses.
        src = PAYMENT.read_text(encoding="utf-8")
        shrunk = self.write(
            "payment_shrunk.dsl",
            src.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1"),
        )
        bad = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(PAYMENT_JUDGMENTS),
            "--spec-baseline",
            str(PAYMENT),
            "--json",
            shrunk,
            expected_code=1,
        )
        bad_doc = json.loads(bad.stdout)
        self.assertEqual(bad_doc["status"], "COLLISION")
        c1, c2, c3 = bad_doc["checks"]
        self.assertEqual(c1["status"], "COLLISION")
        self.assertEqual(c1["ground"]["failing_step"], 4)
        self.assertEqual(c1["ground"]["failing_action"], "retry_gateway_timeout")
        self.assertTrue(any("retry_gateway_timeout" in s for s in c1["collided_with"]))
        self.assertEqual(c2["status"], "COLLISION")
        self.assertEqual(c2["ground"]["kind"], "guard_false")
        self.assertEqual(c2["counterexample"][-1]["state"]["auth_retries"], 1)
        self.assertEqual(c3["status"], "SATISFIED")

    def test_ambiguity_double_shipment_save_reload_undecided_and_recheck(self):
        # 1. Discover divergence with #162 ambiguity.
        amb_proc = run_xiryu(
            "ambiguity",
            "--domain",
            "workflow",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--json",
            str(WEBHOOK),
        )
        self.assertEqual(amb_proc.returncode, 1, amb_proc.stderr + amb_proc.stdout)
        amb_file = self.write("webhook_amb.json", amb_proc.stdout)
        store_file = str(self.root / "webhook.judgments.json")

        # 2. Import into judgment store -> strictly undecided, prints stakeholder questions.
        imp = self.run_judgment(
            "--from-ambiguity",
            amb_file,
            "--spec",
            str(WEBHOOK),
            "--domain",
            "workflow",
            "--store",
            store_file,
            expected_code=0,
        )
        self.assertIn("[xiryu] Result: RECORDED", imp.stdout)
        self.assertIn("UNDECIDED (awaiting explicit human decision; never treated as approved)", imp.stdout)
        self.assertIn("Choice A", imp.stdout)
        self.assertIn("Choice B", imp.stdout)
        self.assertIn("Stakeholder question:", imp.stdout)

        saved = json.loads(Path(store_file).read_text(encoding="utf-8"))
        self.assertEqual(saved["schema"], "xiryu-judgments/v1")
        self.assertEqual(saved["entries"][0]["status"], "undecided")
        self.assertIsNone(saved["entries"][0]["kind"])

        # 3. Present command displays stored questions clearly.
        pres = self.run_judgment("--present", "--store", store_file, expected_code=0)
        self.assertIn("[xiryu] Result: PRESENTED", pres.stdout)
        self.assertIn("J1", pres.stdout)

        # 4. Undecided entries are NEVER treated as approved (exit 3).
        und = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            "--json",
            str(WEBHOOK),
            expected_code=3,
        )
        und_doc = json.loads(und.stdout)
        self.assertEqual(und_doc["status"], "UNDECIDED")
        self.assertEqual(und_doc["undecided_count"], 1)
        self.assertEqual(und_doc["checks"][0]["status"], "UNDECIDED")

        # 5. Generalizing without explicit --when / --expr is rejected (Criterion 2).
        bad_gen = self.run_judgment(
            "--decide",
            "J1",
            "--outcome",
            "permitted",
            "--choice",
            "A",
            "--generalize",
            "all_states",
            "--store",
            store_file,
            expected_code=2,
        )
        self.assertIn("SPEC ERROR", bad_gen.stderr)

        # 6. Human confirms Choice B (shipments=2) is forbidden (exact example) and Choice A (shipments=1) is permitted.
        self.run_judgment(
            "--decide",
            "J1",
            "--outcome",
            "forbidden",
            "--choice",
            "B",
            "--decided-by",
            "product-owner",
            "--rationale",
            "Re-receiving payment-success webhook for the same order must not increase shipment count",
            "--store",
            store_file,
            expected_code=0,
        )
        self.run_judgment(
            "--from-ambiguity",
            amb_file,
            "--spec",
            str(WEBHOOK),
            "--domain",
            "workflow",
            "--store",
            store_file,
            expected_code=0,
        )
        self.run_judgment(
            "--decide",
            "J2",
            "--outcome",
            "permitted",
            "--choice",
            "A",
            "--decided-by",
            "product-owner",
            "--rationale",
            "First webhook ships once and duplicate is deduplicated",
            "--store",
            store_file,
            expected_code=0,
        )

        # Verify default generalization remained "exact" (never silently generalized).
        reloaded = json.loads(Path(store_file).read_text(encoding="utf-8"))
        self.assertEqual(reloaded["entries"][0]["decision"]["generalization"], "exact")
        self.assertEqual(reloaded["entries"][1]["decision"]["generalization"], "exact")

        # 7. Against original payment_webhook_ambiguity.dsl: J1 (forbidden Choice B) COLLIDES with witness!
        orig_chk = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            "--json",
            str(WEBHOOK),
            expected_code=1,
        )
        orig_doc = json.loads(orig_chk.stdout)
        self.assertEqual(orig_doc["status"], "COLLISION")
        self.assertEqual(orig_doc["checks"][0]["status"], "COLLISION")
        self.assertEqual(orig_doc["checks"][0]["witness"][-1]["state"]["shipments"], 2)
        self.assertEqual(orig_doc["checks"][1]["status"], "SATISFIED")

        # 8. Adding `forbid shipments > 1` WITHOUT guarding `ship_order` still COLLIDES (transitions allow Choice B!).
        wh_src = WEBHOOK.read_text(encoding="utf-8")
        forbid_only = self.write("wh_forbid_only.dsl", wh_src + "\nforbid shipments > 1\n")
        self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            "--json",
            forbid_only,
            expected_code=1,
        )

        # 9. Properly fixing `ship_order` guard (`when not already_shipped`) + `forbid shipments > 1`:
        #    BOTH J1 (forbidden Choice B blocked) and J2 (permitted Choice A preserved) pass (exit 0)!
        fixed_src = wh_src.replace(
            "when shipments < 2 inc shipments",
            "when not already_shipped and shipments < 2 inc shipments",
        ) + "\n#: id: no_double_shipment\nforbid shipments > 1\n"
        fixed_wh = self.write("wh_fixed.dsl", fixed_src)
        ok_wh = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            "--json",
            fixed_wh,
            expected_code=0,
        )
        self.assertEqual(json.loads(ok_wh.stdout)["status"], "SATISFIED")

        # 10. Explicit human generalization via spec_expr + annotation_id works on fixed spec and fails on original.
        self.run_judgment(
            "--decide",
            "J1",
            "--outcome",
            "forbidden",
            "--choice",
            "B",
            "--expr",
            "shipments > 1",
            "--expr-kind",
            "forbid",
            "--generalize",
            "all_states",
            "--when",
            "true",
            "--annotation-id",
            "no_double_shipment",
            "--decided-by",
            "product-owner",
            "--store",
            store_file,
            expected_code=0,
        )
        self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            fixed_wh,
            expected_code=0,
        )
        self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            str(WEBHOOK),
            expected_code=1,
        )

    def test_diff_import_and_save_flow(self):
        src = PAYMENT.read_text(encoding="utf-8")
        shrunk = self.write(
            "payment_shrunk.dsl",
            src.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1"),
        )
        diff_proc = run_xiryu("diff", "--domain", "workflow", "--json", str(PAYMENT), shrunk)
        self.assertEqual(diff_proc.returncode, 1, diff_proc.stderr + diff_proc.stdout)
        diff_file = self.write("diff.json", diff_proc.stdout)
        store_file = str(self.root / "retry.judgments.json")

        imp = self.run_judgment(
            "--from-diff",
            diff_file,
            "--spec",
            str(PAYMENT),
            "--domain",
            "workflow",
            "--store",
            store_file,
            expected_code=0,
        )
        self.assertIn("REMOVED", imp.stdout)
        self.assertIn("UNDECIDED", imp.stdout)

        # Undecided blocks approval.
        self.run_judgment("--domain", "workflow", "--store", store_file, str(PAYMENT), expected_code=3)

        # Human confirms J1 as capability (prioritizing #160).
        self.run_judgment(
            "--decide",
            "J1",
            "--outcome",
            "capability",
            "--choice",
            "A",
            "--decided-by",
            "payments-lead",
            "--store",
            store_file,
            expected_code=0,
        )
        self.run_judgment("--domain", "workflow", "--store", store_file, str(PAYMENT), expected_code=0)
        col = self.run_judgment("--domain", "workflow", "--store", store_file, "--json", shrunk, expected_code=1)
        self.assertEqual(json.loads(col.stdout)["checks"][0]["ground"]["failing_step"], 4)

    def test_stale_references_and_unreachable_precondition_never_pass(self):
        # 1. Renamed action -> STALE_REFERENCE (exit 1)
        src = PAYMENT.read_text(encoding="utf-8")
        renamed_act = self.write("renamed_act.dsl", src.replace("retry_gateway_timeout", "retry_gw"))
        r1 = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(PAYMENT_JUDGMENTS),
            "--json",
            renamed_act,
            expected_code=1,
        )
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["status"], "COLLISION")
        self.assertEqual(d1["checks"][0]["status"], "STALE_REFERENCE")
        self.assertIn("retry_gateway_timeout", d1["checks"][0]["detail"])

        # 2. Missing observation field -> STALE_REFERENCE (exit 1)
        renamed_field = self.write("renamed_field.dsl", src.replace("gateway_authed", "gw_authed"))
        r2 = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(PAYMENT_JUDGMENTS),
            "--json",
            renamed_field,
            expected_code=1,
        )
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["status"], "COLLISION")
        self.assertEqual(d2["checks"][2]["status"], "STALE_REFERENCE")
        self.assertIn("gateway_authed", d2["checks"][2]["detail"])

        # 3. Unreachable precondition -> UNREACHABLE (exit 3), never silently passes
        store_only_j3 = self.write(
            "only_j3.json",
            json.dumps(
                {
                    "schema": "xiryu-judgments/v1",
                    "spec": str(PAYMENT),
                    "domain": "workflow",
                    "entries": [json.loads(PAYMENT_JUDGMENTS.read_text(encoding="utf-8"))["entries"][2]],
                }
            ),
        )
        bad_init = self.write("bad_init.dsl", src.replace("initial received", "initial settled\ninit risk_passed and gateway_authed"))
        r3 = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_only_j3,
            "--json",
            bad_init,
            expected_code=3,
        )
        d3 = json.loads(r3.stdout)
        self.assertEqual(d3["status"], "UNREACHABLE")
        self.assertEqual(d3["checks"][0]["status"], "UNREACHABLE")

        # 4. Forbidden entry with unreachable precondition must ALSO fail as UNREACHABLE (not pass silently)
        wh_src = WEBHOOK.read_text(encoding="utf-8")
        wh_unreach_init = self.write("wh_unreach_init.dsl", wh_src.replace("initial ready", "initial processing\ninit payments_received == 1"))
        amb_proc = run_xiryu(
            "ambiguity",
            "--domain",
            "workflow",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--json",
            str(WEBHOOK),
        )
        amb_file = self.write("wh_amb2.json", amb_proc.stdout)
        wh_store = str(self.root / "wh_forb.json")
        self.run_judgment("--from-ambiguity", amb_file, "--store", wh_store, expected_code=0)
        self.run_judgment("--decide", "J1", "--outcome", "forbidden", "--choice", "B", "--store", wh_store, expected_code=0)
        r4 = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            wh_store,
            "--json",
            wh_unreach_init,
            expected_code=3,
        )
        self.assertEqual(json.loads(r4.stdout)["status"], "UNREACHABLE")

    def test_contradictory_decisions_detected(self):
        amb_proc = run_xiryu(
            "ambiguity",
            "--domain",
            "workflow",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--json",
            str(WEBHOOK),
        )
        amb_file = self.write("amb_c.json", amb_proc.stdout)
        store_file = str(self.root / "contra.judgments.json")
        self.run_judgment("--from-ambiguity", amb_file, "--spec", str(WEBHOOK), "--domain", "workflow", "--store", store_file, expected_code=0)
        self.run_judgment("--from-ambiguity", amb_file, "--spec", str(WEBHOOK), "--domain", "workflow", "--store", store_file, expected_code=0)
        self.run_judgment("--decide", "J1", "--outcome", "permitted", "--choice", "B", "--store", store_file, expected_code=0)
        self.run_judgment("--decide", "J2", "--outcome", "forbidden", "--choice", "B", "--store", store_file, expected_code=0)

        res = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            store_file,
            "--json",
            str(WEBHOOK),
            expected_code=1,
        )
        doc = json.loads(res.stdout)
        self.assertEqual(doc["status"], "CONTRADICTORY")
        self.assertEqual(len(doc["contradictions"]), 1)
        self.assertEqual(doc["contradictions"][0]["entries"], ["J1", "J2"])

    def test_simultaneous_judgment_tampering_git_baseline_and_annotations(self):
        # Criterion 5: detect deletion & relaxation of confirmed judgments in the SAME changeset
        # as #159's simultaneous retry-count change, using Git --baseline and #: id: annotations.
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            p = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            return p.stdout

        git("init")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Tester")

        base_dsl = PAYMENT.read_text(encoding="utf-8")
        base_dsl = base_dsl.replace(
            "forbid auth_retries > 2",
            "#: Upper bound on auth retries\n#: id: retry_upper_bound\nforbid auth_retries > 2",
        )
        spec_rel = repo / "payment_v2_design.dsl"
        spec_rel.write_text(base_dsl, encoding="utf-8")

        base_store = json.loads(PAYMENT_JUDGMENTS.read_text(encoding="utf-8"))
        base_store["spec"] = "payment_v2_design.dsl"
        # Add a forbidden entry bound to retry_upper_bound annotation
        base_store["entries"].append(
            {
                "id": "J4",
                "title": "Never exceed 2 auth retries",
                "status": "confirmed",
                "kind": "forbidden",
                "provenance": {
                    "source_tool": "manual",
                    "source_spec": "payment_v2_design.dsl",
                    "source_domain": "workflow",
                    "source_ref": None,
                    "comparison_point": None,
                    "diff_status": None,
                    "observed_vars": ["auth_retries"],
                },
                "precondition": {"initial_state": None, "when": None},
                "action_sequence": [],
                "common_inputs": [],
                "choices": [],
                "decision": {
                    "selected_choice": None,
                    "observation": None,
                    "generalization": "all_states_matching",
                    "generalize_scope": "auth_retries > 2",
                    "spec_expr": "auth_retries > 2",
                    "spec_expr_kind": "forbid",
                    "capability_spec": None,
                    "must_enable_spec": None,
                    "annotation_id": "retry_upper_bound",
                    "decided_by": "payments-owner",
                    "rationale": "Upper bound pinned by annotation id",
                },
            }
        )
        store_rel = repo / "payment.judgments.json"
        store_rel.write_text(json.dumps(base_store, indent=2) + "\n", encoding="utf-8")

        git("add", "payment_v2_design.dsl", "payment.judgments.json")
        git("commit", "-m", "Baseline payment v2 spec and confirmed judgments")

        # Baseline passes cleanly against HEAD.
        self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(store_rel),
            "--baseline",
            "HEAD",
            str(spec_rel),
            expected_code=0,
        )

        # Simultaneous tampering in the working tree:
        # 1. Shrink BOTH guard and forbid in spec (2 -> 1), and remove retry_upper_bound annotation!
        tampered_dsl = (
            base_dsl.replace("auth_retries < 2", "auth_retries < 1")
            .replace("auth_retries > 2", "auth_retries > 1")
            .replace("#: id: retry_upper_bound\n", "")
        )
        spec_rel.write_text(tampered_dsl, encoding="utf-8")

        # 2. Simultaneously delete J1, relax J2 (auth_retries < 2 -> < 1), and remove J4!
        tampered_store = json.loads(json.dumps(base_store))
        tampered_store["entries"] = [
            e for e in tampered_store["entries"] if e["id"] not in ("J1", "J4")
        ]
        tampered_store["entries"][0]["precondition"]["when"] = "state == gateway_retry and auth_retries < 1"
        tampered_store["entries"][0]["decision"]["generalize_scope"] = "state == gateway_retry and auth_retries < 1"
        tampered_store["entries"][0]["decision"]["must_enable_spec"] = (
            "retry_gateway_timeout when state == gateway_retry and auth_retries < 1"
        )
        store_rel.write_text(json.dumps(tampered_store, indent=2) + "\n", encoding="utf-8")

        # Without --baseline, checking only the tampered store would see J2 (<1) and J3 passing!
        self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(store_rel),
            str(spec_rel),
            expected_code=0,
        )

        # WITH --baseline HEAD, BOTH tampering AND baseline collisions are caught!
        caught = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(store_rel),
            "--baseline",
            "HEAD",
            "--json",
            str(spec_rel),
            expected_code=1,
        )
        doc = json.loads(caught.stdout)
        self.assertEqual(doc["status"], "TAMPERED")
        b = doc["baseline"]
        self.assertTrue(b["tampered"])
        changes_by_id = {c["id"]: c["change"] for c in b["judgment_changes"]}
        self.assertEqual(changes_by_id["J1"], "DELETED_JUDGMENT")
        self.assertEqual(changes_by_id["J2"], "RELAXED_OR_MODIFIED")
        self.assertEqual(changes_by_id["J3"], "UNCHANGED")
        self.assertEqual(changes_by_id["J4"], "DELETED_JUDGMENT")

        base_checks = {c["id"]: c for c in b["baseline_checks"]}
        self.assertEqual(base_checks["J1"]["status"], "COLLISION")
        self.assertEqual(base_checks["J1"]["ground"]["failing_step"], 4)
        self.assertEqual(base_checks["J2"]["status"], "COLLISION")
        self.assertEqual(base_checks["J4"]["status"], "STALE_REFERENCE")
        self.assertIn("annotation id removed: retry_upper_bound", b["annotation_changes"])
        self.assertTrue(any("retry_gateway_timeout" in s for s in b["spec_changes"]))

        # When a human explicitly acknowledges the judgment update (--allow-judgment-change),
        # judgment_changes are still reported, and exit 0 reflects the explicitly updated store.
        ack = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(store_rel),
            "--baseline",
            "HEAD",
            "--allow-judgment-change",
            "--json",
            str(spec_rel),
            expected_code=0,
        )
        ack_doc = json.loads(ack.stdout)
        self.assertEqual(ack_doc["status"], "SATISFIED")
        self.assertTrue(ack_doc["baseline"]["allow_judgment_change"])
        self.assertTrue(ack_doc["baseline"]["tampered"])

    def test_specs_without_judgment_files_verify_identically(self):
        p1 = run_xiryu("check", "--domain", "workflow", str(PAYMENT))
        self.assertEqual(p1.returncode, 0, p1.stderr + p1.stdout)
        self.assertIn("[xiryu] Result: VERIFIED", p1.stdout)

        p2 = run_xiryu("check", "--domain", "workflow", str(WEBHOOK))
        self.assertEqual(p2.returncode, 0, p2.stderr + p2.stdout)
        self.assertIn("[xiryu] Result: VERIFIED", p2.stdout)

    def test_core_xry_support(self):
        spec2 = self.write(
            "core_amb2.xry",
            """mode bmc
steps 3
enum phase = idle | pending | done
int shipped 0..2
init phase == idle and shipped == 0
action req: phase == idle => next.phase == pending and next.shipped == 0
action ship1: phase == pending => next.phase == done and next.shipped == 1
action ship2: phase == pending => next.phase == done and next.shipped == 2
forbid shipped > 2
""",
        )
        amb2 = run_xiryu(
            "ambiguity",
            "--input-actions",
            "req",
            "--internal-actions",
            "ship1,ship2",
            "--observe",
            "shipped",
            "--json",
            spec2,
        )
        self.assertEqual(amb2.returncode, 1, amb2.stderr + amb2.stdout)
        amb_file = self.write("core_amb.json", amb2.stdout)
        store_file = str(self.root / "core.judgments.json")
        self.run_judgment("--from-ambiguity", amb_file, "--spec", spec2, "--store", store_file, expected_code=0)
        self.run_judgment("--decide", "J1", "--outcome", "forbidden", "--choice", "B", "--store", store_file, expected_code=0)
        self.run_judgment("--store", store_file, spec2, expected_code=1)

    def test_file_baseline_and_cli_error_paths(self):
        # Non-git file --baseline + --spec-baseline also detects deletion/relaxation tampering.
        src = PAYMENT.read_text(encoding="utf-8")
        shrunk = self.write(
            "shrunk.dsl",
            src.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1"),
        )
        tampered = json.loads(PAYMENT_JUDGMENTS.read_text(encoding="utf-8"))
        tampered["entries"] = [e for e in tampered["entries"] if e["id"] != "J1"]
        tampered_file = self.write("tampered.json", json.dumps(tampered, indent=2))
        proc = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            tampered_file,
            "--baseline",
            str(PAYMENT_JUDGMENTS),
            "--spec-baseline",
            str(PAYMENT),
            "--json",
            shrunk,
            expected_code=1,
        )
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "TAMPERED")
        self.assertEqual(doc["baseline"]["judgment_changes"][0]["change"], "DELETED_JUDGMENT")
        self.assertEqual(doc["baseline"]["baseline_checks"][0]["status"], "COLLISION")

        # Missing baseline file/ref exits 2 fail-closed.
        err = self.run_judgment(
            "--domain",
            "workflow",
            "--store",
            str(PAYMENT_JUDGMENTS),
            "--baseline",
            str(self.root / "nonexistent_baseline.json"),
            str(PAYMENT),
            expected_code=2,
        )
        self.assertIn("ERROR", err.stderr)

        # --decide without --outcome exits 2.
        err2 = self.run_judgment(
            "--decide",
            "J1",
            "--store",
            tampered_file,
            expected_code=2,
        )
        self.assertIn("ERROR", err2.stderr)

    def test_forbidden_expr_on_ltl_complete_spec_catches_violation(self):
        # Regression #63.1: forbidden --expr must force safety mode on mode ltl / ltl_complete.
        ltl_xry = self.write(
            "ltl.xry",
            """mode ltl_complete
steps 3
var x
var bad
init not x and not bad
action go: not x => next.x and not next.bad
action stay: x => next.x and not next.bad
weak_fair go
eventually x
""",
        )
        store_hit = str(self.root / "j_ltl_hit.json")
        self.run_judgment(
            "--decide", "J1", "--create", "--outcome", "forbidden",
            "--expr", "x", "--store", store_hit, expected_code=0,
        )
        hit = self.run_judgment("--store", store_hit, "--json", ltl_xry, expected_code=1)
        doc_hit = json.loads(hit.stdout)
        self.assertEqual(doc_hit["status"], "COLLISION")
        self.assertEqual(doc_hit["checks"][0]["status"], "COLLISION")
        self.assertTrue(any(s["state"]["x"] is True for s in doc_hit["checks"][0]["witness"]))

        # Genuinely unreachable forbidden expr on mode ltl_complete passes as SATISFIED.
        store_ok = str(self.root / "j_ltl_ok.json")
        self.run_judgment(
            "--decide", "J1", "--create", "--outcome", "forbidden",
            "--expr", "bad", "--store", store_ok, expected_code=0,
        )
        ok = self.run_judgment("--store", store_ok, "--json", ltl_xry, expected_code=0)
        self.assertEqual(json.loads(ok.stdout)["status"], "SATISFIED")

        # Same check on declarative workflow ltl_complete spec.
        ltl_dsl = self.write(
            "ltl_wf.dsl",
            """mode ltl_complete
horizon 3
states s0, s1
initial s0
transition go: s0 -> s1
transition stay: s1 -> s1
weak_fair go
eventually state == s1
""",
        )
        store_dsl = str(self.root / "j_ltl_dsl.json")
        self.run_judgment(
            "--decide", "J1", "--create", "--outcome", "forbidden",
            "--expr", "state == s1", "--store", store_dsl, expected_code=0,
        )
        dsl_hit = self.run_judgment(
            "--domain", "workflow", "--store", store_dsl, "--json", ltl_dsl, expected_code=1,
        )
        self.assertEqual(json.loads(dsl_hit.stdout)["status"], "COLLISION")

    def test_forbidden_generalized_all_states_matching_when(self):
        # Regression #63.2: forbidden with generalization=all_states_matching + when checks reachable states.
        spec_bad = self.write(
            "gen_forbid_bad.dsl",
            """mode bmc
horizon 3
states s0, s1, s2
initial s0
counter x 3
transition step1: s0 -> s1 inc x
transition bad_step: s1 -> s2 inc x
forbid false
""",
        )
        store_doc = {
            "schema": "xiryu-judgments/v1",
            "spec": spec_bad,
            "domain": "workflow",
            "entries": [
                {
                    "id": "J1",
                    "title": "No bad_step from s1",
                    "status": "undecided",
                    "kind": None,
                    "provenance": {"source_tool": "manual", "observed_vars": ["state"]},
                    "precondition": {"initial_state": None, "when": None},
                    "action_sequence": ["bad_step"],
                    "common_inputs": [],
                    "choices": [],
                    "decision": {"generalization": "exact"},
                }
            ],
        }
        store_file = self.write("j_gen_forbid.json", json.dumps(store_doc, indent=2))
        self.run_judgment(
            "--decide", "J1", "--outcome", "forbidden",
            "--generalize", "all_states", "--when", "state == s1",
            "--store", store_file, expected_code=0,
        )
        # Executable from reachable state s1 -> COLLISION with full prefix + forbidden action witness.
        hit = self.run_judgment(
            "--domain", "workflow", "--store", store_file, "--json", spec_bad, expected_code=1,
        )
        doc_hit = json.loads(hit.stdout)
        self.assertEqual(doc_hit["status"], "COLLISION")
        self.assertEqual(
            [s.get("action") for s in doc_hit["checks"][0]["witness"]],
            [None, "step1", "bad_step"],
        )

        # Depth cutoff before s1 is reached -> INCOMPLETE (exit 3).
        inc = self.run_judgment(
            "--domain", "workflow", "--depth", "0", "--store", store_file, "--json", spec_bad,
            expected_code=3,
        )
        self.assertEqual(json.loads(inc.stdout)["status"], "INCOMPLETE")

        # When bad_step is disabled in s1 -> SATISFIED (exit 0).
        spec_fixed = self.write(
            "gen_forbid_fixed.dsl",
            """mode bmc
horizon 3
states s0, s1, s2
initial s0
counter x 3
transition step1: s0 -> s1 inc x
transition bad_step: s1 -> s2 when x > 2 inc x
forbid false
""",
        )
        ok = self.run_judgment(
            "--domain", "workflow", "--store", store_file, "--json", spec_fixed, expected_code=0,
        )
        self.assertEqual(json.loads(ok.stdout)["status"], "SATISFIED")

        # When condition matches 0 reachable states -> UNREACHABLE (exit 3).
        spec_unreach = self.write(
            "gen_forbid_unreach.dsl",
            """mode bmc
horizon 3
states s0, s1, s2
initial s0
counter x 3
transition step1: s0 -> s0 when false inc x
transition bad_step: s1 -> s2 inc x
forbid false
""",
        )
        unr = self.run_judgment(
            "--domain", "workflow", "--store", store_file, "--json", spec_unreach, expected_code=3,
        )
        self.assertEqual(json.loads(unr.stdout)["status"], "UNREACHABLE")

    def test_baseline_detects_choice_observation_and_observed_vars_tampering(self):
        # Regression #63.3: tampering choices[selected_choice].observation or provenance.observed_vars.
        spec = self.write(
            "tamper_obs.dsl",
            """mode bmc
horizon 3
states s0, s1
initial s0
counter shipments 3
transition go: s0 -> s1 inc shipments
forbid false
""",
        )
        base_doc = {
            "schema": "xiryu-judgments/v1",
            "spec": spec,
            "domain": "workflow",
            "entries": [
                {
                    "id": "J1",
                    "title": "Forbid double shipment",
                    "status": "confirmed",
                    "kind": "forbidden",
                    "provenance": {"source_tool": "ambiguity", "observed_vars": ["shipments"]},
                    "precondition": {"initial_state": {"state": "s0", "shipments": 0}, "when": None},
                    "action_sequence": ["go"],
                    "common_inputs": [],
                    "choices": [
                        {"choice_id": "A", "label": "Single", "observation": {"shipments": 1}, "action_sequence": []},
                        {"choice_id": "B", "label": "Double", "observation": {"shipments": 2}, "action_sequence": []},
                    ],
                    "decision": {
                        "selected_choice": "B",
                        "observation": None,
                        "generalization": "exact",
                    },
                }
            ],
        }
        base_file = self.write("obs_base.json", json.dumps(base_doc, indent=2))

        # Tamper choices[B].observation while keeping decision.observation = None.
        tampered_obs = json.loads(json.dumps(base_doc))
        tampered_obs["entries"][0]["choices"][1]["observation"] = {"shipments": 0}
        tampered_obs_file = self.write("obs_tampered.json", json.dumps(tampered_obs, indent=2))
        proc1 = self.run_judgment(
            "--domain", "workflow", "--store", tampered_obs_file,
            "--baseline", base_file, "--json", spec, expected_code=1,
        )
        doc1 = json.loads(proc1.stdout)
        self.assertEqual(doc1["status"], "TAMPERED")
        self.assertTrue(doc1["baseline"]["tampered"])
        self.assertEqual(doc1["baseline"]["judgment_changes"][0]["change"], "RELAXED_OR_MODIFIED")

        # Tamper provenance.observed_vars.
        tampered_vars = json.loads(json.dumps(base_doc))
        tampered_vars["entries"][0]["provenance"]["observed_vars"] = []
        tampered_vars_file = self.write("vars_tampered.json", json.dumps(tampered_vars, indent=2))
        proc2 = self.run_judgment(
            "--domain", "workflow", "--store", tampered_vars_file,
            "--baseline", base_file, "--json", spec, expected_code=1,
        )
        doc2 = json.loads(proc2.stdout)
        self.assertEqual(doc2["status"], "TAMPERED")
        self.assertTrue(doc2["baseline"]["tampered"])
        self.assertEqual(doc2["baseline"]["judgment_changes"][0]["change"], "RELAXED_OR_MODIFIED")

    def test_empty_confirmed_forbidden_rejected_fail_closed(self):
        # Regression #63.4: confirmed forbidden with no spec_expr, action_sequence, or observation exits 2.
        spec = self.write(
            "empty_forbid.dsl",
            """mode bmc
horizon 2
states s0, s1
initial s0
transition go: s0 -> s1
forbid false
""",
        )
        for label, obs_val in [("null_obs", None), ("empty_obs", {})]:
            with self.subTest(case=label):
                store_doc = {
                    "schema": "xiryu-judgments/v1",
                    "spec": spec,
                    "domain": "workflow",
                    "entries": [
                        {
                            "id": "J1",
                            "title": "Empty forbidden",
                            "status": "confirmed",
                            "kind": "forbidden",
                            "provenance": {"source_tool": "manual", "observed_vars": []},
                            "precondition": {"initial_state": None, "when": None},
                            "action_sequence": [],
                            "common_inputs": [],
                            "choices": [],
                            "decision": {
                                "observation": obs_val,
                                "generalization": "exact",
                            },
                        }
                    ],
                }
                sf = self.write(f"empty_{label}.json", json.dumps(store_doc, indent=2))
                err = self.run_judgment("--domain", "workflow", "--store", sf, "--json", spec, expected_code=2)
                self.assertIn("SPEC ERROR", err.stderr)

    def test_xry_map_with_directory_path_and_git_baseline_spec_changes(self):
        # Regression #63.6A: .xry with map passed via directory path must not crash with ANNOTATION ERROR.
        xry_map = self.write(
            "sub/m.xry",
            """mode bmc
steps 2
map locked : alice | bob -> bool = false
action lock(k in locked): not locked[k] => next.locked[k]
forbid false
""",
        )
        j_map = str(self.root / "sub" / "j.json")
        self.run_judgment(
            "--decide", "J1", "--create", "--outcome", "capability",
            "--capability", "lock(alice)", "--store", j_map, expected_code=0,
        )
        ok = self.run_judgment("--store", j_map, "--json", xry_map, expected_code=0)
        self.assertEqual(json.loads(ok.stdout)["status"], "SATISFIED")

        # Regression #63.6B: git --baseline HEAD on core .xry computes spec_changes from HEAD:m.xry.
        repo = self.root / "xry_repo"
        repo.mkdir()
        (repo / "m.xry").write_text(
            "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
            encoding="utf-8",
        )
        store_path = str(repo / "j.json")
        self.run_judgment(
            "--decide", "J1", "--create", "--outcome", "capability",
            "--capability", "go", "--store", store_path, expected_code=0,
        )
        for cmd in [
            ["git", "init"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Test"],
            ["git", "add", "m.xry", "j.json"],
            ["git", "commit", "-m", "init"],
        ]:
            subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
        # Modify action go in working tree.
        (repo / "m.xry").write_text(
            "mode bmc\nsteps 2\nvar x\ninit not x\naction go: false => next.x\nforbid false\n",
            encoding="utf-8",
        )
        proc = self.run_judgment(
            "--store", "j.json", "--baseline", "HEAD", "--json", "m.xry",
            expected_code=1, cwd=str(repo),
        )
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "COLLISION")
        self.assertTrue(
            any("go" in ch for ch in doc["baseline"]["spec_changes"]),
            f"expected spec_changes to mention 'go', got {doc['baseline']['spec_changes']}",
        )

    def test_baseline_confirming_undecided_entry_returns_satisfied(self):
        # Regression #63.7: confirming a previously undecided baseline entry must return SATISFIED (exit 0).
        spec = self.write(
            "confirm_undecided.dsl",
            """mode bmc
horizon 2
states s0, s1
initial s0
transition go: s0 -> s1
forbid false
""",
        )
        base_doc = {
            "schema": "xiryu-judgments/v1",
            "spec": spec,
            "domain": "workflow",
            "entries": [
                {
                    "id": "J1",
                    "title": "Allow go",
                    "status": "undecided",
                    "kind": None,
                    "provenance": {"source_tool": "manual", "observed_vars": ["state"]},
                    "precondition": {"initial_state": {"state": "s0"}, "when": None},
                    "action_sequence": ["go"],
                    "common_inputs": [],
                    "choices": [],
                    "decision": {"generalization": "exact"},
                }
            ],
        }
        base_file = self.write("u_base.json", json.dumps(base_doc, indent=2))
        cur_file = self.write("u_cur.json", json.dumps(base_doc, indent=2))
        self.run_judgment("--decide", "J1", "--outcome", "permitted", "--store", cur_file, expected_code=0)
        ok = self.run_judgment(
            "--domain", "workflow", "--store", cur_file, "--baseline", base_file, "--json", spec,
            expected_code=0,
        )
        doc = json.loads(ok.stdout)
        self.assertEqual(doc["status"], "SATISFIED")
        self.assertEqual(doc["undecided_count"], 0)
        self.assertFalse(doc["baseline"]["tampered"])
        self.assertEqual(doc["baseline"]["judgment_changes"][0]["change"], "CONFIRMED_NEW")

    def test_generalized_permitted_depth_siblings_and_prefix_actions(self):
        # Regression #63.8: BFS must check sibling states at --depth and include action labels in counterexample.
        spec = self.write(
            "siblings.dsl",
            """mode bmc
horizon 3
states s0, a_good, b_bad, done
initial s0
transition to_a: s0 -> a_good
transition to_b: s0 -> b_bad
transition finish: a_good -> done
forbid false
""",
        )
        store_doc = {
            "schema": "xiryu-judgments/v1",
            "spec": spec,
            "domain": "workflow",
            "entries": [
                {
                    "id": "J1",
                    "title": "finish permitted from a_good or b_bad",
                    "status": "confirmed",
                    "kind": "permitted",
                    "provenance": {"source_tool": "manual", "observed_vars": ["state"]},
                    "precondition": {"initial_state": None, "when": "state == a_good or state == b_bad"},
                    "action_sequence": ["finish"],
                    "common_inputs": [],
                    "choices": [],
                    "decision": {
                        "generalization": "all_states_matching",
                        "generalize_scope": "state == a_good or state == b_bad",
                    },
                }
            ],
        }
        sf = self.write("j_siblings.json", json.dumps(store_doc, indent=2))
        for extra in [["--depth", "1"], []]:
            with self.subTest(extra=extra):
                proc = self.run_judgment(
                    "--domain", "workflow", *extra, "--store", sf, "--json", spec, expected_code=1,
                )
                doc = json.loads(proc.stdout)
                self.assertEqual(doc["status"], "COLLISION")
                cex = doc["checks"][0]["counterexample"]
                self.assertEqual(len(cex), 2)
                self.assertEqual(cex[1]["action"], "to_b")
                self.assertEqual(cex[1]["state"]["state"], "b_bad")

    def test_tv_kernel_rejection_exits_4_rejected(self):
        # Regression #63.9: xiryu-kernel rejecting 1-step TV proof must exit 4 with status REJECTED.
        script = self.root / "fake_kernel.py"
        script.write_text(
            "import subprocess, sys\n"
            f"REAL = {str(KERNEL_BIN)!r}\n"
            "if len(sys.argv) >= 2 and sys.argv[1].startswith('--'):\n"
            "    sys.exit(subprocess.call([REAL, *sys.argv[1:]]))\n"
            "sys.stderr.write('simulated kernel rejection\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            wrapper = self.root / "fake_kernel.cmd"
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            wrapper = self.root / "fake_kernel.sh"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        spec = self.write(
            "tv_rej.dsl",
            """mode bmc
horizon 2
states s0, s1
initial s0
transition go: s0 -> s1
forbid false
""",
        )
        sf = str(self.root / "j_tv_rej.json")
        self.run_judgment(
            "--decide", "J1", "--create", "--outcome", "capability",
            "--capability", "go", "--store", sf, expected_code=0,
        )
        env = {**os.environ, "XIRYU_KERNEL": str(wrapper)}
        proc = self.run_judgment(
            "--domain", "workflow", "--store", sf, "--json", spec, expected_code=4, env=env,
        )
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-judgment/v1")
        self.assertEqual(doc["status"], "REJECTED")

    def test_permitted_observation_only_collision_localization(self):
        # Regression #63.11: observation-only mismatch must not be reported as blocked at step k.
        spec = self.write(
            "obs_only.dsl",
            """mode bmc
horizon 3
states s0, s1
initial s0
counter x 3
transition step1: s0 -> s1 inc x
forbid false
""",
        )
        store_doc = {
            "schema": "xiryu-judgments/v1",
            "spec": spec,
            "domain": "workflow",
            "entries": [
                {
                    "id": "J1",
                    "title": "Expect x=2 after step1",
                    "status": "confirmed",
                    "kind": "permitted",
                    "provenance": {"source_tool": "manual", "observed_vars": ["x"]},
                    "precondition": {"initial_state": {"state": "s0", "x": 0}, "when": None},
                    "action_sequence": ["step1"],
                    "common_inputs": [],
                    "choices": [],
                    "decision": {
                        "observation": {"x": 2},
                        "generalization": "exact",
                    },
                }
            ],
        }
        sf = self.write("j_obs_only.json", json.dumps(store_doc, indent=2))
        proc = self.run_judgment(
            "--domain", "workflow", "--store", sf, "--json", spec, expected_code=1,
        )
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "COLLISION")
        chk = doc["checks"][0]
        self.assertIn("confirmed observation", chk["detail"])
        self.assertIsNone(chk["ground"]["failing_step"])
        self.assertIsNone(chk["ground"]["failing_action"])
        self.assertEqual(len(chk["ground"]["prefix_witness"]), 2)
        self.assertEqual(chk["ground"]["prefix_witness"][-1]["state"]["x"], 1)


if __name__ == "__main__":
    unittest.main()
