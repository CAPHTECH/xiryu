"""End-to-end regression suite for `db_migration.toml` and the 5-domain showcase suite
(`examples/{db,api,mobile,web,tt_universal}/`).
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from helpers import (
    EXAMPLES,
    requires_cadical,
    requires_kernel,
    requires_tt,
    result_line,
    run_cli,
)

import declarative_domain as dd
import declarative_meta
import domain_tv

SHOWCASE_CHECK_EXPECTED = {
    # 1. Database Design & Migration
    "db/expand_contract_safe.dsl": ("db_migration", "VERIFIED", 0),
    "db/expand_contract_unsafe.dsl": ("db_migration", "VIOLATION", 1),
    "db/write_skew_isolation_safe.dsl": ("protocol", "VERIFIED", 0),
    "db/write_skew_isolation_unsafe.dsl": ("protocol", "VIOLATION", 1),
    "db/soft_delete_fk_safe.dsl": ("protocol", "VERIFIED", 0),
    "db/soft_delete_fk_unsafe.dsl": ("protocol", "VIOLATION", 1),
    # 2. API Design (Saga & Multi-tenant BOLA + payment v1/v2 standalone specs)
    "api/idempotent_saga_safe.dsl": ("protocol", "VERIFIED", 0),
    "api/idempotent_saga_unsafe.dsl": ("protocol", "VIOLATION", 1),
    "api/multitenant_bola_safe.dsl": ("workflow", "VERIFIED", 0),
    "api/multitenant_bola_unsafe.dsl": ("workflow", "VIOLATION", 1),
    "api/payment_v1_req.dsl": ("state_machine", "VERIFIED", 0),
    "api/payment_v2_design.dsl": ("workflow", "VERIFIED", 0),
    # 3. Mobile App Offline Sync & Refresh Token Rotation
    "mobile/offline_sync_safe.dsl": ("protocol", "VERIFIED", 0),
    "mobile/offline_sync_unsafe.dsl": ("protocol", "VIOLATION", 1),
    "mobile/token_refresh_safe.dsl": ("protocol", "VERIFIED", 0),
    "mobile/token_refresh_unsafe.dsl": ("protocol", "VIOLATION", 1),
    # 4. Web Frontend / BFF Checkout Race
    "web/checkout_race_safe.dsl": ("protocol", "VERIFIED", 0),
    "web/checkout_race_unsafe.dsl": ("protocol", "VIOLATION", 1),
}

UNIVERSAL_TT_QEDS = (
    "QED [eq_symm]",
    "QED [eq_trans]",
    "QED [cong_succ]",
    "QED [add]",
    "QED [add_zero_r]",
    "QED [add_succ_r]",
    "QED [add_assoc]",
    "QED [add_comm]",
    "QED [ledger_transfer_conservation]",
    "QED [pred_nat]",
    "QED [sub_nat]",
    "QED [sub_add_cancel]",
    "QED [ledger_debit_credit_conservation]",
    "QED [le_nat]",
    "QED [lt_nat]",
    "QED [le_refl]",
    "QED [lt_irrefl]",
    "QED [epoch_step_strict]",
    "QED [max_nat]",
    "QED [max_zero_r]",
    "QED [max_nat_idempotent]",
    "QED [max_nat_comm]",
    "QED [max_nat_assoc]",
    "QED [le_max_left]",
    "QED [le_max_right]",
)


@requires_cadical
@requires_kernel
class DbMigrationTemplateGateTest(unittest.TestCase):
    def test_db_migration_builtin_template_passes_domain_check(self):
        proc = run_cli("domain", "check", "db_migration")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("Declarative gate PASSED: db_migration", proc.stdout)


@requires_cadical
@requires_kernel
class ShowcaseDeclarativeExamplesTest(unittest.TestCase):
    def _assert_showcase_examples(self, want_status: str):
        for rel, (dom, expected_status, expected_rc) in SHOWCASE_CHECK_EXPECTED.items():
            if expected_status != want_status:
                continue
            with self.subTest(example=rel, domain=dom):
                proc = run_cli("check", "--domain", dom, f"examples/{rel}")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(result_line(proc.stdout), expected_status, proc.stdout + proc.stderr)
                self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
                self.assertIn("Assurance: declarative+tv+explore", proc.stdout)
                if expected_status == "VIOLATION":
                    self.assertIn("Counterexample", proc.stdout)

    def test_showcase_safe_examples_verified(self):
        self._assert_showcase_examples("VERIFIED")

    def test_showcase_unsafe_examples_violation(self):
        self._assert_showcase_examples("VIOLATION")

    def test_safe_showcase_specs_have_zero_dead_actions_or_states(self):
        for rel, (dom, expected_status, _) in SHOWCASE_CHECK_EXPECTED.items():
            if expected_status != "VERIFIED":
                continue
            with self.subTest(example=rel, domain=dom):
                schema = dd.resolve_declarative_schema(dom)
                spec_path = EXAMPLES / rel
                decl = dd.parse_declarative_spec(
                    schema,
                    spec_path.read_text(encoding="utf-8"),
                    base_dir=spec_path.parent,
                    source_name=spec_path.name,
                )
                sem = domain_tv.parse_semantics(dd.build_semantics(decl))
                reach = declarative_meta.check_reachability(decl, sem)
                self.assertFalse(reach.truncated, f"{rel}: reachability truncated")
                self.assertGreater(reach.explored_states, 1, f"{rel}: trivial state space")
                self.assertEqual(reach.dead_states, (), f"{rel}: dead states {reach.dead_states}")
                self.assertEqual(reach.dead_actions, (), f"{rel}: dead actions {reach.dead_actions}")

    def test_payment_v2_refines_v1_and_catches_fault_injection(self):
        design_path = EXAMPLES / "api/payment_v2_design.dsl"
        req_path = EXAMPLES / "api/payment_v1_req.dsl"
        map_path = EXAMPLES / "api/payment_v1_v2_map.txt"

        # Neither specification may rely on `assume` / `rule` axioms: every invariant must be checked.
        for spec_p in (req_path, design_path):
            for raw_ln in spec_p.read_text(encoding="utf-8").splitlines():
                code_ln = raw_ln.split("#", 1)[0].strip()
                self.assertFalse(
                    code_ln.startswith(("assume ", "rule ")),
                    f"{spec_p.name} must contain zero assume/rule lines: {raw_ln!r}",
                )

        proc = run_cli(
            "refine",
            "--design-domain",
            "workflow",
            "--req-domain",
            "state_machine",
            str(design_path),
            str(req_path),
            str(map_path),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "REFINES\n")

        # Strict mutation testing confirms every guard in payment_v1_req and payment_v2_design is load-bearing.
        for dom, sp in (("state_machine", req_path), ("workflow", design_path)):
            meta_proc = run_cli("meta", "--domain", dom, "--strict", str(sp))
            self.assertEqual(meta_proc.returncode, 0, meta_proc.stdout + meta_proc.stderr)
            self.assertIn("assume_required=0 survived=0", meta_proc.stdout)
            self.assertIn("reachability_warnings=0", meta_proc.stdout)

        # Negative mutation 1: weakening `complete_authorization` guard in `payment_v2_design.dsl`
        # is caught directly by `check --domain workflow` (`VIOLATION`) AND by `refine`.
        design_src = design_path.read_text(encoding="utf-8")
        weak_design = design_src.replace("when risk_passed and gateway_authed", "when gateway_authed", 1)
        self.assertNotEqual(weak_design, design_src)
        with tempfile.TemporaryDirectory() as td:
            bad_design = Path(td) / "bad_payment_v2.dsl"
            bad_design.write_text(weak_design, encoding="utf-8")
            chk_bad = run_cli("check", "--domain", "workflow", str(bad_design))
            self.assertEqual(chk_bad.returncode, 1, chk_bad.stdout + chk_bad.stderr)
            self.assertEqual(result_line(chk_bad.stdout), "VIOLATION", chk_bad.stdout + chk_bad.stderr)

            ref_bad = run_cli(
                "refine",
                "--design-domain",
                "workflow",
                "--req-domain",
                "state_machine",
                str(bad_design),
                str(req_path),
                str(map_path),
            )
            self.assertEqual(ref_bad.returncode, 1, ref_bad.stdout + ref_bad.stderr)
            self.assertIn("REFINEMENT VIOLATION:", ref_bad.stdout)

        # Negative mutation 2: mapping `settlement_queued` backwards to `pending` breaks `Step(enqueue_settlement)`.
        bad_map_text = map_path.read_text(encoding="utf-8").replace(
            "(state == auth_webhook_ok or state == settlement_queued) -> authorized",
            "(state == auth_webhook_ok) -> authorized | (state == settlement_queued) -> pending",
        )
        self.assertNotEqual(bad_map_text, map_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            bad_map = Path(td) / "bad_map.txt"
            bad_map.write_text(bad_map_text, encoding="utf-8")
            proc_bad = run_cli(
                "refine",
                "--design-domain",
                "workflow",
                "--req-domain",
                "state_machine",
                str(design_path),
                str(req_path),
                str(bad_map),
            )
        self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout + proc_bad.stderr)
        self.assertIn("REFINEMENT VIOLATION:", proc_bad.stdout)

    def test_idempotent_saga_conservation_and_post_debit_refund_safety(self):
        saga_path = EXAMPLES / "api/idempotent_saga_safe.dsl"
        st_proc = run_cli(
            "structure",
            "--domain",
            "protocol",
            "--checks",
            "none",
            "--conserve",
            "stock + reserved + sold",
            str(saga_path),
        )
        self.assertEqual(st_proc.returncode, 0, st_proc.stdout + st_proc.stderr)
        self.assertIn("CONSERVED: stock + reserved + sold", st_proc.stdout)

        # Fault injection: compensating a post-timeout debited failure without refunding `charged`
        # must be rejected as VIOLATION.
        saga_src = saga_path.read_text(encoding="utf-8")
        unrefunded = saga_src.replace("and next.charged == charged - 1 ", "", 1)
        self.assertNotEqual(unrefunded, saga_src)
        with tempfile.TemporaryDirectory() as td:
            bad_saga = Path(td) / "unrefunded_saga.dsl"
            bad_saga.write_text(unrefunded, encoding="utf-8")
            bad_proc = run_cli("check", "--domain", "protocol", str(bad_saga))
        self.assertEqual(bad_proc.returncode, 1, bad_proc.stdout + bad_proc.stderr)
        self.assertEqual(result_line(bad_proc.stdout), "VIOLATION", bad_proc.stdout + bad_proc.stderr)


@requires_tt
class UniversalDependentTypeProofsTest(unittest.TestCase):
    def test_universal_invariants_xrytt_all_theorems_qed(self):
        tt_path = EXAMPLES / "tt_universal/universal_invariants.xrytt"
        proc = run_cli("prove", str(tt_path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertNotIn("Assumed Nat bounds", proc.stdout)
        for qed in UNIVERSAL_TT_QEDS:
            self.assertIn(qed, proc.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

        # Bounded `--nat-var` bridge output explicitly reports its `LO..HI` theorem premise bounds.
        bounded_proc = run_cli(
            "prove",
            "--nat-var",
            "n=1..3",
            "--implies",
            "n >= 1",
            "n + 1 >= 2",
        )
        self.assertEqual(bounded_proc.returncode, 0, bounded_proc.stdout + bounded_proc.stderr)
        self.assertIn("Assumed Nat bounds (theorem premise): n in 1..3\n", bounded_proc.stdout)

        # Negative mutation: falsifying `lt_irrefl` (`lt_nat n n = 1`) must be rejected by `xiryu-tt`.
        src = tt_path.read_text(encoding="utf-8")
        mutated = src.replace(
            "(Pi n Nat (Eq Nat (App lt_nat n n) Zero))",
            "(Pi n Nat (Eq Nat (App lt_nat n n) (Succ Zero)))",
            1,
        )
        self.assertNotEqual(src, mutated)
        with tempfile.TemporaryDirectory() as td:
            bad_tt = Path(td) / "bad_universal.xrytt"
            bad_tt.write_text(mutated, encoding="utf-8")
            proc_bad = run_cli("prove", str(bad_tt))
        self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout + proc_bad.stderr)
        self.assertEqual(result_line(proc_bad.stdout, "[xiryu-tt] Result: "), "REJECTED")


if __name__ == "__main__":
    unittest.main()
