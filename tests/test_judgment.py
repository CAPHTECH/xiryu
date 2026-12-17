"""Native human judgment presentation, storage, re-checking, and tampering detection (Issue #164)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, requires_cadical, requires_kernel, run_xiryu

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

    def run_judgment(self, *args, expected_code=None):
        proc = run_xiryu("judgment", *args)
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


if __name__ == "__main__":
    unittest.main()
