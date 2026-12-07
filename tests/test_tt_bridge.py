"""Tests for `xiryu-forge/tt_bridge.py` and `xiryu.py prove --equiv / --implies`."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, requires_tt, result_line, run_cli

import xiryu  # adds xiryu-forge to sys.path
import tt_bridge


CUSTOM_MACRO_TOML = """\
[domain]
name = "bridge_test_dom"
extends = "workflow"

[exprs.both_ok]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "{a} and {b}"

[exprs.either_missing]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "not {a} or not {b}"

[exprs.always_true_const]
expr = "true"

[exprs.distinct_pair]
params = [{ name = "x", type = "flag" }, { name = "y", type = "flag" }]
distinct_params = [["x", "y"]]
expr = "{x} != {y}"

[properties.must_have_both]
kind = "forbid"
optional_when = true
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "either_missing({a}, {b}) and ({when})"

[properties.assume_both]
kind = "assume"
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "both_ok({a}, {b})"
"""


@requires_tt
class TTBridgeProofTest(unittest.TestCase):
    def test_prelude_standalone_verified_by_kernel(self):
        res = tt_bridge.verify_xrytt_text(tt_bridge.PRELUDE_XRYTT)
        self.assertEqual(res.status, "VERIFIED", res.detail)
        for name in tt_bridge.PRELUDE_DEF_NAMES:
            self.assertIn(f"QED [{name}]", res.detail)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", res.detail)

    def test_de_morgan_contrapositive_and_operators_cli(self):
        cases = [
            ("de_morgan_and", "not (a and b)", "not a or not b"),
            ("de_morgan_or", "!(a or b)", "!a and !b"),
            ("contrapositive", "p -> q", "not q -> not p"),
            ("iff_decomp", "a <-> b", "(a -> b) and (b -> a)"),
            ("bool_eq_neq", "(a == b)", "not (a != b)"),
            ("zero_vars", "not false and true", "true"),
            ("six_vars_assoc", "(x1 and x2 and x3) and (x4 or x5 or x6)", "x1 and (x2 and x3 and (x6 or x5 or x4))"),
            ("reserved_tt_var_names", "Nat or not Nat", "Zero -> Zero"),
        ]
        for thm_name, lhs, rhs in cases:
            with self.subTest(theorem=thm_name):
                proc = run_cli("prove", "--equiv", lhs, rhs, "--name", thm_name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
                self.assertIn(f"QED [{thm_name}]", proc.stdout)
                self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

    def test_implies_and_standalone_output_recheck(self):
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "sub" / "imp_proof.xrytt"
            proc = run_cli(
                "prove",
                "--implies",
                "a and (a -> b)",
                "b",
                "--name",
                "modus_ponens",
                "-o",
                str(out_file),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
            self.assertIn("QED [modus_ponens]", proc.stdout)
            self.assertTrue(out_file.is_file())
            content = out_file.read_text(encoding="utf-8")
            self.assertIn("(def modus_ponens", content)
            self.assertIn("NatRec", content)
            self.assertIn("Refl Nat", content)

            # Standalone `xiryu.py prove OUT.xrytt` must also verify cleanly!
            recheck = run_cli("prove", str(out_file))
            self.assertEqual(recheck.returncode, 0, recheck.stdout + recheck.stderr)
            self.assertEqual(result_line(recheck.stdout, "[xiryu-tt] Result: "), "VERIFIED")
            self.assertIn("QED [modus_ponens]", recheck.stdout)
            self.assertIn("VERIFIED (ALL THEOREMS QED)", recheck.stdout)

    def test_dsfl_expr_and_property_macros_via_domain(self):
        # Built-in `workflow` & `config_policy` & `protocol` property macros (both call and statement syntax)
        proc_wf = run_cli(
            "prove",
            "--domain",
            "workflow",
            "--equiv",
            "require_before paid approved",
            "forbid_flag(paid) when not approved",
            "--name",
            "wf_macro_eq",
        )
        self.assertEqual(proc_wf.returncode, 0, proc_wf.stdout + proc_wf.stderr)
        self.assertIn("QED [wf_macro_eq]", proc_wf.stdout)

        proc_cp = run_cli(
            "prove",
            "--domain",
            "config_policy",
            "--equiv",
            "require_auth(ok) when prod",
            "prod -> ok",
            "--name",
            "cp_auth_eq",
        )
        self.assertEqual(proc_cp.returncode, 0, proc_cp.stdout + proc_cp.stderr)
        self.assertIn("QED [cp_auth_eq]", proc_cp.stdout)

        proc_proto = run_cli(
            "prove",
            "--domain",
            "protocol",
            "--implies",
            "invariant(a and b)",
            "not never(a)",
            "--name",
            "proto_inv_imp",
        )
        self.assertEqual(proc_proto.returncode, 0, proc_proto.stdout + proc_proto.stderr)
        self.assertIn("QED [proto_inv_imp]", proc_proto.stdout)

        # Custom `.toml` with `[exprs.*]` and `forbid`/`assume` `[properties.*]`
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "bridge_test_dom.toml"
            sp.write_text(CUSTOM_MACRO_TOML, encoding="utf-8")
            out_xrytt = Path(td) / "custom_macros.xrytt"

            proc1 = run_cli(
                "prove",
                "--domain",
                str(sp),
                "--equiv",
                "not both_ok(x, y)",
                "either_missing(x, y) and always_true_const",
                "--name",
                "expr_macro_demorgan",
                "-o",
                str(out_xrytt),
            )
            self.assertEqual(proc1.returncode, 0, proc1.stdout + proc1.stderr)
            self.assertIn("QED [expr_macro_demorgan]", proc1.stdout)
            self.assertEqual(run_cli("prove", str(out_xrytt)).returncode, 0)

            proc2 = run_cli(
                "prove",
                "--domain",
                str(sp),
                "--equiv",
                "must_have_both(x, y) when active",
                "active -> assume_both(x, y)",
                "--name",
                "prop_and_assume_eq",
            )
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertIn("QED [prop_and_assume_eq]", proc2.stdout)

    def test_counterexample_rejected_exit_1_and_does_not_write_out(self):
        with tempfile.TemporaryDirectory() as td:
            out_eq = Path(td) / "should_not_exist.xrytt"
            proc_eq = run_cli(
                "prove",
                "--equiv",
                "x and y",
                "x or y",
                "-o",
                str(out_eq),
            )
            self.assertEqual(proc_eq.returncode, 1, proc_eq.stdout + proc_eq.stderr)
            self.assertEqual(result_line(proc_eq.stdout, "[xiryu-tt] Result: "), "REJECTED")
            self.assertIn("Counterexample: x=false, y=true: lhs=false, rhs=true", proc_eq.stdout)
            self.assertFalse(out_eq.exists())

            proc_imp = run_cli(
                "prove",
                "--implies",
                "x or y",
                "x and y",
            )
            self.assertEqual(proc_imp.returncode, 1, proc_imp.stdout + proc_imp.stderr)
            self.assertEqual(result_line(proc_imp.stdout, "[xiryu-tt] Result: "), "REJECTED")
            self.assertIn("Counterexample: x=false, y=true: lhs=true, rhs=false", proc_imp.stdout)

    def test_parameter_cap_and_non_boolean_and_cli_errors_exit_2(self):
        # > 6 free boolean parameters -> ERROR exit 2
        proc_cap = run_cli(
            "prove",
            "--equiv",
            "v1 and v2 and v3 and v4",
            "v5 or v6 or v7",
        )
        self.assertEqual(proc_cap.returncode, 2, proc_cap.stdout + proc_cap.stderr)
        self.assertEqual(proc_cap.stdout, "")
        self.assertIn("[xiryu] ERROR:", proc_cap.stderr)
        self.assertIn("too many free boolean parameters (7 > max 6)", proc_cap.stderr)

        # Non-boolean int / enum / temporal / container syntax -> ERROR exit 2
        bad_exprs = [
            ("n <= 1", "true"),
            ("n + 1 == 2", "true"),
            ("state == draft", "true"),
            ("next.a", "a"),
            ("forall(n in nodes: n.healthy)", "true"),
            ("unknown_macro(a)", "a"),
        ]
        for lhs, rhs in bad_exprs:
            with self.subTest(lhs=lhs):
                proc = run_cli("prove", "--equiv", lhs, rhs)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)

        # Non-boolean / liveness DSFL macros -> ERROR exit 2
        for dom, expr in (
            ("config_policy", "no_single_point_of_failure(cfg_replicas)"),
            ("workflow", "forbid_state(paid)"),
            ("workflow", "require_before(state:paid, approved)"),
            ("state_machine", "leads_to(a, b)"),
        ):
            with self.subTest(domain=dom, expr=expr):
                proc = run_cli("prove", "--domain", dom, "--equiv", expr, "true")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)

        # Python DSFL passed to `prove --domain` -> ERROR exit 2
        proc_py = run_cli("prove", "--domain", "approval_flow", "--equiv", "a", "a")
        self.assertEqual(proc_py.returncode, 2, proc_py.stdout + proc_py.stderr)
        self.assertIn("declarative .toml DSFLs", proc_py.stderr)

        # Invalid CLI flag combinations -> ERROR exit 2
        proof_path = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        for bad_args in (
            ("prove",),
            ("prove", proof_path, "--equiv", "a", "a"),
            ("prove", proof_path, "--domain", "workflow"),
            ("prove", proof_path, "--name", "foo"),
            ("prove", "--equiv", "a", "a", "--name", "add"),  # collides with prelude `add`
        ):
            with self.subTest(args=bad_args):
                proc = run_cli(*bad_args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)

    def test_existing_prove_xrytt_regression(self):
        proc = run_cli("prove", "examples/poc_theorem/add_zero.xrytt")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [add_zero_right]", proc.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)


if __name__ == "__main__":
    unittest.main()
