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

        # Negative mutation: mapping `settlement_queued` backwards to `pending` breaks `Step(enqueue_settlement)`.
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


@requires_tt
class UniversalDependentTypeProofsTest(unittest.TestCase):
    def test_universal_invariants_xrytt_all_theorems_qed(self):
        tt_path = EXAMPLES / "tt_universal/universal_invariants.xrytt"
        proc = run_cli("prove", str(tt_path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        for qed in UNIVERSAL_TT_QEDS:
            self.assertIn(qed, proc.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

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
