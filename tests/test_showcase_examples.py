"""End-to-end regression suite for `db_migration.toml` and the 5-domain showcase suite
(`examples/{db,api,mobile,web,tt_universal}/`).
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import (
    EXAMPLES,
    REPO,
    requires_cadical,
    requires_kernel,
    requires_tt,
    result_line,
    run_cli,
    run_xiryu,
)

import domain_engine
import domain_tv
import runner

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
        proc = run_xiryu("domain", "check", "db_migration")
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
        """The reachability pass of native `meta --domain` (declarative_meta.check_reachability before Issue #137 P2b):
        not truncated, more than one state explored, no dead state and no dead action."""
        reach_ok = re.compile(
            r"^\[meta\] Reachability: (\d+) state\(s\) explored; all \d+ declared state\(s\) and \d+ action\(s\) reachable$",
            re.M,
        )
        for rel, (dom, expected_status, _) in SHOWCASE_CHECK_EXPECTED.items():
            if expected_status != "VERIFIED":
                continue
            with self.subTest(example=rel, domain=dom):
                proc = run_xiryu("meta", "--domain", dom, str(EXAMPLES / rel))
                out = proc.stdout + proc.stderr
                self.assertIn("[meta] Base spec: VERIFIED", proc.stdout, out)
                self.assertNotIn("truncated", proc.stdout, f"{rel}: reachability truncated")
                self.assertNotIn("DEAD STATE", proc.stdout, f"{rel}: dead states")
                self.assertNotIn("DEAD ACTION", proc.stdout, f"{rel}: dead actions")
                m = reach_ok.search(proc.stdout)
                self.assertIsNotNone(m, out)
                self.assertGreater(int(m.group(1)), 1, f"{rel}: trivial state space")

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

        proc = run_xiryu(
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
            meta_proc = run_xiryu("meta", "--domain", dom, "--strict", str(sp))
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

            ref_bad = run_xiryu(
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
            proc_bad = run_xiryu(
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
        st_proc = run_xiryu(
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
        proc = run_xiryu("prove", str(tt_path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertNotIn("Assumed Nat bounds", proc.stdout)
        for qed in UNIVERSAL_TT_QEDS:
            self.assertIn(qed, proc.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

        # Bounded `--nat-var` bridge output explicitly reports its `LO..HI` theorem premise bounds.
        bounded_proc = run_xiryu(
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
            proc_bad = run_xiryu("prove", str(bad_tt))
        self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout + proc_bad.stderr)
        self.assertEqual(result_line(proc_bad.stdout, "[xiryu-tt] Result: "), "REJECTED")


SQLM_SHOWCASE_EXPECTED = {
    "db/expand_contract_safe.sqlm": ("VERIFIED", 0),
    "db/expand_contract_premature_drop_unsafe.sqlm": ("VIOLATION", 1),
    "db/backfill_null_race_unsafe.sqlm": ("VIOLATION", 1),
    "db/postgres_lock_unsafe.sqlm": ("VIOLATION", 1),
    "db/mysql_online_ddl_safe.sqlm": ("VERIFIED", 0),
    "db/mysql_missing_lock_none_unsafe.sqlm": ("VIOLATION", 1),
    "db/rollback_expand_only_safe.sqlm": ("VERIFIED", 0),
    "db/rollback_after_drop_unsafe.sqlm": ("VIOLATION", 1),
    "db/soft_delete_fk_unsafe.sqlm": ("VIOLATION", 1),
    "db/soft_delete_fk_safe.sqlm": ("VERIFIED", 0),
}

AFLOW_SHOWCASE_EXPECTED = {
    "approval_flow/safe_workflow.aflow": "VERIFIED",
    "approval_flow/unsafe_pay_without_approval.aflow": "VIOLATION",
    "approval_flow/sod_self_approval_unsafe.aflow": "VIOLATION",
}


@requires_cadical
@requires_kernel
class SqlMigrationShowcaseEndToEndTest(unittest.TestCase):
    def test_sqlm_and_aflow_showcase_pr_sql_extract_check_and_structure_end_to_end(self):
        # 0. Verify user-facing `examples/approval_flow/*.aflow` against translator + reference + 1-step DRAT TV
        aflow_dir = REPO / "domains" / "approval_flow"
        af_trans = domain_engine._load_module(aflow_dir / "translator.py", "_showcase_af_trans")
        af_ref = domain_engine._load_module(aflow_dir / "reference.py", "_showcase_af_ref")
        for rel, expected_status in AFLOW_SHOWCASE_EXPECTED.items():
            txt = (EXAMPLES / rel).read_text(encoding="utf-8")
            xry = af_trans.translate(txt)
            parsed = runner._parse(xry)
            ora = af_ref.evaluate(txt)
            self.assertEqual(ora["status"], expected_status, rel)
            sem = domain_tv.parse_semantics(json.loads(json.dumps(af_ref.semantics(txt))), allowed_modes=("bmc",))
            tv = domain_tv.validate_translation(sem, parsed)
            self.assertEqual(tv.status, domain_tv.TV_PASS, f"{rel}: {tv.reason}")
            self.assertEqual(runner.verify_spec(parsed).status, expected_status, rel)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            env_cache = os.environ.get("XIRYU_CACHE_DIR", "").strip()
            reuse_env_cache = False
            if env_cache:
                try:
                    st = os.lstat(env_cache)
                    reuse_env_cache = stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o777) == 0o700
                except OSError:
                    reuse_env_cache = False
            if reuse_env_cache:
                cli_env = {**os.environ, "XIRYU_CACHE_DIR": env_cache}
            else:
                cache_dir = td_path / "gate_cache"
                cache_dir.mkdir(mode=0o700)
                os.chmod(cache_dir, 0o700)
                cli_env = {**os.environ, "XIRYU_CACHE_DIR": str(cache_dir)}

            # 1. Verify all 10 standalone `examples/db/*.sqlm` showcase files via `check --domain sql_migration`
            #    (first invocation runs the live gate and populates the HMAC-authenticated 0700 cache).
            for rel, (expected_status, expected_rc) in SQLM_SHOWCASE_EXPECTED.items():
                spec_path = EXAMPLES / rel
                for raw_ln in spec_path.read_text(encoding="utf-8").splitlines():
                    code_ln = raw_ln.split("#", 1)[0].split("--", 1)[0].strip()
                    self.assertFalse(
                        code_ln.startswith("assume "),
                        f"{rel} must not rely on unchecked `assume` axioms: {raw_ln!r}",
                    )
                proc = run_cli("check", "--domain", "sql_migration", str(spec_path), env=cli_env, timeout=600)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(result_line(proc.stdout), expected_status, f"{rel}:\n{proc.stdout}\n{proc.stderr}")
                self.assertEqual(proc.returncode, expected_rc, f"{rel}:\n{proc.stdout}\n{proc.stderr}")
                self.assertIn("Assurance: translator+semantics+evaluate", proc.stdout)

            # 2. Real PR `migrations/*.sql` CI flow (`domain sql-extract` -> `check --domain sql_migration`):
            #    `examples/db/sql_pr_safe/` -> VERIFIED (exit 0); `examples/db/sql_pr_unsafe/` -> VIOLATION (exit 1).
            pr_safe_dir = EXAMPLES / "db" / "sql_pr_safe"
            pr_safe_out = td_path / "pr_safe.sqlm"
            ext_safe = run_xiryu(
                "domain",
                "sql-extract",
                str(pr_safe_dir),
                "--releases",
                str(pr_safe_dir / "releases.toml"),
                "-o",
                str(pr_safe_out),
                env=cli_env,
            )
            self.assertEqual(ext_safe.returncode, 0, ext_safe.stdout + ext_safe.stderr)
            self.assertIn("[domain-sql-extract] Wrote", ext_safe.stdout)
            self.assertTrue(pr_safe_out.is_file())

            chk_pr_safe = run_cli("check", "--domain", "sql_migration", str(pr_safe_out), env=cli_env, timeout=120)
            self.assertEqual(chk_pr_safe.returncode, 0, chk_pr_safe.stdout + chk_pr_safe.stderr)
            self.assertEqual(result_line(chk_pr_safe.stdout), "VERIFIED")
            self.assertIn("Assurance: translator+semantics+evaluate", chk_pr_safe.stdout)

            pr_unsafe_dir = EXAMPLES / "db" / "sql_pr_unsafe"
            pr_unsafe_out = td_path / "pr_unsafe.sqlm"
            ext_unsafe = run_xiryu(
                "domain",
                "sql-extract",
                str(pr_unsafe_dir),
                "--releases",
                str(pr_unsafe_dir / "releases.toml"),
                "-o",
                str(pr_unsafe_out),
                env=cli_env,
            )
            self.assertEqual(ext_unsafe.returncode, 0, ext_unsafe.stdout + ext_unsafe.stderr)
            chk_pr_unsafe = run_cli("check", "--domain", "sql_migration", str(pr_unsafe_out), env=cli_env, timeout=120)
            self.assertEqual(chk_pr_unsafe.returncode, 1, chk_pr_unsafe.stdout + chk_pr_unsafe.stderr)
            self.assertEqual(result_line(chk_pr_unsafe.stdout), "VIOLATION")

            # 3. Structural audit of the sql_migration showcase, safe vs premature-drop unsafe. `sql_migration`
            # is a built-in native Tier 2 VerifiedDomain (Issue #425), so `structure --domain sql_migration` runs
            # natively; Python DSFLs such as `approval_flow` remain refused with exit 2 (Issue #137 P2c).
            native_st = run_xiryu(
                "structure", "--domain", "sql_migration", str(EXAMPLES / "db" / "expand_contract_safe.sqlm"),
                env=cli_env, timeout=120,
            )
            self.assertEqual(native_st.returncode, 0, native_st.stdout + native_st.stderr)
            self.assertIn("[structure] Result: PASS", native_st.stdout)

            refused = run_xiryu(
                "structure", "--domain", "approval_flow", str(EXAMPLES / "approval_flow" / "safe_workflow.aflow"),
                env=cli_env, timeout=120,
            )
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertEqual(refused.stdout, "")
            self.assertIn("is a Python DSFL; `xiryu structure --domain` supports declarative .toml DSFLs only", refused.stderr)
            self.assertIn("--emit-xry out.xry", refused.stderr)

            def emitted_xry(sqlm: str, name: str, rc: int) -> str:
                out = Path(td) / name
                chk = run_xiryu("check", "--domain", "sql_migration", "--emit-xry", str(out),
                                str(EXAMPLES / "db" / sqlm), env=cli_env, timeout=120)
                self.assertEqual(chk.returncode, rc, chk.stdout + chk.stderr)
                self.assertIn("Assurance: native_domain+tv+explore", chk.stdout)
                self.assertIn("1-step DRAT TV passed", chk.stdout)
                self.assertTrue(out.is_file(), chk.stdout + chk.stderr)
                return str(out)

            safe_term = (
                "mig_pc == 12 and not err_rw and not err_null_constraint "
                "and not err_blocking_lock and not err_fk_integrity and not err_soft_delete"
            )
            st_safe = run_xiryu(
                "structure",
                "--checks",
                "scc",
                "--terminal",
                safe_term,
                "--monotone",
                "mig_pc",
                "--strict",
                emitted_xry("expand_contract_safe.sqlm", "safe.xry", 0),
                env=cli_env,
                timeout=120,
            )
            self.assertEqual(st_safe.returncode, 0, st_safe.stdout + st_safe.stderr)
            self.assertIn("trap_sccs=0", st_safe.stdout)
            self.assertIn("MONOTONE (>=): mig_pc (1-step inductive DRAT)", st_safe.stdout)
            self.assertIn("[structure] Result: PASS", st_safe.stdout)

            unsafe_term = (
                "mig_pc == 5 and not err_rw and not err_null_constraint "
                "and not err_blocking_lock and not err_fk_integrity and not err_soft_delete"
            )
            st_unsafe = run_xiryu(
                "structure",
                "--checks",
                "scc",
                "--terminal",
                unsafe_term,
                "--strict",
                emitted_xry("expand_contract_premature_drop_unsafe.sqlm", "unsafe.xry", 1),
                env=cli_env,
                timeout=120,
            )
            self.assertEqual(st_unsafe.returncode, 1, st_unsafe.stdout + st_unsafe.stderr)
            self.assertIn("TRAP SCC", st_unsafe.stdout)
            self.assertIn("[structure] Result: FAIL", st_unsafe.stdout)

if __name__ == "__main__":
    unittest.main()
