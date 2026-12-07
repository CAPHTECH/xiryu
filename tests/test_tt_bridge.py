"""Tests for `xiryu-forge/tt_bridge.py` and `xiryu.py prove --equiv / --implies`."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, requires_tt, result_line, run_cli, speaks_protocol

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

[properties.never_state]
kind = "forbid"
params = [{ name = "s", type = "state" }]
expr = "state == {s}"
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
            ("bool_eq_neq", "(a and b) == (b and a)", "not ((a and b) != (b and a))"),
            ("zero_vars", "not false and true", "true"),
            ("six_vars_assoc", "(x1 and x2 and x3) and (x4 or x5 or x6)", "x1 and (x2 and x3 and (x6 or x5 or x4))"),
            ("reserved_tt_var_names", "Nat or not Nat", "Zero -> Zero"),
            ("prelude_var_band", "band or not band", "true"),
            ("prelude_var_collision_mix", "band and p_band and bor and bnot", "bnot and bor and p_band and band"),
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

            # `distinct_pair` binds `x` and `y` via `type = "flag"` so `{x} != {y}` is statically Bool
            proc3 = run_cli(
                "prove",
                "--domain",
                str(sp),
                "--equiv",
                "distinct_pair(x, y)",
                "not (x <-> y)",
                "--name",
                "distinct_pair_xor",
            )
            self.assertEqual(proc3.returncode, 0, proc3.stdout + proc3.stderr)
            self.assertIn("QED [distinct_pair_xor]", proc3.stdout)

            # `never_state(draft)` (`type = "state"` macro) must fail with exit 2
            proc_bad_state_macro = run_cli(
                "prove",
                "--domain",
                str(sp),
                "--equiv",
                "never_state(draft)",
                "true",
            )
            self.assertEqual(proc_bad_state_macro.returncode, 2, proc_bad_state_macro.stdout + proc_bad_state_macro.stderr)
            self.assertIn("[xiryu] ERROR:", proc_bad_state_macro.stderr)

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

        # Non-boolean int / enum / temporal / container / ambiguous `==` & `!=` -> ERROR exit 2
        bad_exprs = [
            ("n <= 1", "true"),
            ("n + 1 == 2", "true"),
            ("state == draft", "true"),
            ("next.a", "a"),
            ("forall(n in nodes: n.healthy)", "true"),
            ("unknown_macro(a)", "a"),
            ("a == b", "not (a != b)"),
            ("x == y or y == z or x == z", "true"),
            ("phase != draft and phase != review", "draft == review"),
            ("flag_a and (x == y)", "false"),
            ("flag_a and (flag_a == y)", "false"),
        ]
        for lhs, rhs in bad_exprs:
            with self.subTest(lhs=lhs):
                proc = run_cli("prove", "--equiv", lhs, rhs)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)

        # Ambiguous `!=` / `==` under `--implies` (both with and without `--domain state_machine`) -> exit 2
        for extra in ((), ("--domain", "state_machine")):
            with self.subTest(extra=extra):
                proc_imp_amb = run_cli(
                    "prove",
                    *extra,
                    "--implies",
                    "phase != draft and phase != review",
                    "draft == review",
                )
                self.assertEqual(proc_imp_amb.returncode, 2, proc_imp_amb.stdout + proc_imp_amb.stderr)
                self.assertEqual(proc_imp_amb.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc_imp_amb.stderr)
                self.assertIn("<->", proc_imp_amb.stderr)

        # Non-boolean / liveness DSFL macros -> ERROR exit 2
        for dom, expr in (
            ("config_policy", "no_single_point_of_failure(cfg_replicas)"),
            ("workflow", "forbid_state(paid)"),
            ("workflow", "require_before(state:paid, approved)"),
            ("state_machine", "leads_to(a, b)"),
            ("state_machine", "never(state == draft)"),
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

    def test_unprefixed_state_or_flag_excluded_from_eq_bool_inference(self):
        # Major 1 reproducer: unprefixed `state_or_flag` arguments (`paid`, `draft`, `review`)
        # could represent distinct workflow states, so `paid == draft` MUST be rejected (exit 2).
        repro_lhs = (
            "(require_before(paid, ok) or true) and "
            "(require_before(draft, ok) or true) and "
            "(require_before(review, ok) or true) and "
            "(paid == draft or draft == review or paid == review)"
        )
        proc_repro = run_cli("prove", "--equiv", repro_lhs, "true", "--domain", "workflow")
        self.assertEqual(proc_repro.returncode, 2, proc_repro.stdout + proc_repro.stderr)
        self.assertEqual(proc_repro.stdout, "")
        self.assertIn("[xiryu] ERROR:", proc_repro.stderr)
        self.assertIn("state_or_flag", proc_repro.stderr)

        for label, args in (
            ("stmt_sof_eq", ("prove", "--implies", "require_before paid ok", "paid == ok", "--domain", "workflow")),
            (
                "mixed_sof_and_flag_neq",
                ("prove", "--equiv", "require_before(paid, ok) and forbid_flag(paid)", "paid != ok", "--domain", "workflow"),
            ),
            (
                "sof_eq_bool_const",
                ("prove", "--equiv", "require_before(paid, ok) and (paid == true)", "paid and ok", "--domain", "workflow"),
            ),
        ):
            with self.subTest(case=label):
                proc_bad = run_cli(*args)
                self.assertEqual(proc_bad.returncode, 2, proc_bad.stdout + proc_bad.stderr)
                self.assertEqual(proc_bad.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc_bad.stderr)

        # Explicit `flag:` disambiguation proves over boolean flags cleanly (exit 0).
        flag_lhs = (
            "(require_before(flag:paid, ok) or true) and "
            "(require_before(flag:draft, ok) or true) and "
            "(require_before(flag:review, ok) or true) and "
            "(paid == draft or draft == review or paid == review)"
        )
        proc_flag = run_cli("prove", "--equiv", flag_lhs, "true", "--domain", "workflow")
        self.assertEqual(proc_flag.returncode, 0, proc_flag.stdout + proc_flag.stderr)
        self.assertEqual(result_line(proc_flag.stdout, "[xiryu-tt] Result: "), "VERIFIED")

        proc_flag_pair = run_cli(
            "prove",
            "--equiv",
            "require_before(flag:paid, flag:ok) and (paid == paid)",
            "not paid or ok",
            "--domain",
            "workflow",
        )
        self.assertEqual(proc_flag_pair.returncode, 0, proc_flag_pair.stdout + proc_flag_pair.stderr)
        self.assertEqual(result_line(proc_flag_pair.stdout, "[xiryu-tt] Result: "), "VERIFIED")

        # Standard workflow macro proof without `==`/`!=` on unprefixed `state_or_flag` still exits 0.
        proc_std = run_cli(
            "prove",
            "--equiv",
            "require_before(paid, approved)",
            "forbid_flag(paid) when not approved",
            "--domain",
            "workflow",
        )
        self.assertEqual(proc_std.returncode, 0, proc_std.stdout + proc_std.stderr)
        self.assertEqual(result_line(proc_std.stdout, "[xiryu-tt] Result: "), "VERIFIED")

    def test_chained_eq_and_neq_rejected_exit_2(self):
        for bad_cmp in (
            "true == false == false",
            "true != false == true",
            "(a and b) == (c and d) != true",
            "true == not false == true",
            "not (true == false == false)",
        ):
            with self.subTest(expr=bad_cmp):
                proc = run_cli("prove", "--equiv", bad_cmp, "true")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)
                self.assertIn("chained", proc.stderr)

        # Unchained `==` with `not` on RHS (`(a and b) == not (not a or not b)`) remains valid (exit 0).
        proc_ok = run_cli("prove", "--equiv", "(a and b) == not (not a or not b)", "true")
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        self.assertEqual(result_line(proc_ok.stdout, "[xiryu-tt] Result: "), "VERIFIED")

    def test_formula_nesting_depth_cap_exit_2(self):
        # Depth == 64 is accepted, and flat associative `and`/`or`/`<->` chains (70..100+ terms) do not
        # accumulate nesting depth and verify cleanly (exit 0).
        ok_cases = [
            ("not_64", "not " * 64 + "a", "a"),
            ("flat_70_and", " and ".join(f"a{i % 4}" for i in range(70)), "a0 and a1 and a2 and a3"),
            ("flat_100_and", "a and " * 100 + "a", "a"),
            ("flat_100_or", " or ".join(f"a{i % 3}" for i in range(100)), "a0 or a1 or a2"),
            ("flat_101_iff", " <-> ".join("a" for _ in range(101)), "a"),
        ]
        for label, lhs, rhs in ok_cases:
            with self.subTest(case=label):
                ok_proc = run_cli("prove", "--equiv", lhs, rhs)
                self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
                self.assertEqual(result_line(ok_proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")

        # True nesting depth > 64 (unary `not`, parens, right-assoc `->`, alternating `and`/`or`) exits 2
        for label, deep in (
            ("deep_70_not", "not " * 70 + "a"),
            ("deep_100_not", "not " * 100 + "a"),
            ("deep_70_parens", "(" * 70 + "a" + ")" * 70),
            ("deep_70_imp", "a -> " * 70 + "a"),
            ("deep_alt_ops", "a and (b or " * 36 + "a" + ")" * 36),
        ):
            with self.subTest(case=label):
                proc = run_cli("prove", "--equiv", deep, "a")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)
                self.assertIn("maximum nesting depth", proc.stderr)

        # Total AST node cap (`MAX_AST_NODES = 4096`) also exits 2 cleanly without traceback
        huge_flat = " and ".join("a" for _ in range(2100))
        proc_huge = run_cli("prove", "--equiv", huge_flat, "a")
        self.assertEqual(proc_huge.returncode, 2, proc_huge.stdout + proc_huge.stderr)
        self.assertEqual(proc_huge.stdout, "")
        self.assertNotIn("Traceback", proc_huge.stderr)
        self.assertIn("[xiryu] ERROR:", proc_huge.stderr)
        self.assertIn("maximum AST size", proc_huge.stderr)

    def test_reject_hash_comments_and_control_chars_no_header_injection(self):
        bad_cli_cases = [
            ("hash_comment", ("prove", "--equiv", "a # trailing comment", "a")),
            ("header_injection", ("prove", "--equiv", "a #\n(def evil Nat (Succ Zero))\n;", "a")),
            ("stmt_macro_hash", ("prove", "--domain", "workflow", "--equiv", "forbid_flag paid # c", "not paid")),
            ("newline_in_lhs", ("prove", "--equiv", "a\nand b", "a and b")),
            ("cr_in_rhs", ("prove", "--equiv", "a", "a\r")),
            ("ctrl_in_lhs", ("prove", "--equiv", "a\x07", "a")),
            ("newline_in_name", ("prove", "--equiv", "a", "a", "--name", "equiv_thm\n")),
            ("newline_in_domain", ("prove", "--equiv", "a", "a", "--domain", "workflow\n")),
        ]
        for label, args in bad_cli_cases:
            with self.subTest(case=label):
                proc = run_cli(*args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)

    def test_fake_tt_exit_0_without_expected_qed_lines_raises_error(self):
        with tempfile.TemporaryDirectory() as td:
            fake_tt = Path(td) / "fake_tt.sh"
            for label, body in (
                ("garbage_stdout", '#!/bin/sh\necho "garbage"\nexit 0\n'),
                ("missing_thm_qed", '#!/bin/sh\necho "VERIFIED (ALL THEOREMS QED)"\nexit 0\n'),
                (
                    "missing_final_banner",
                    "#!/bin/sh\n"
                    + "".join(f'echo "QED [{n}]"\n' for n in (*tt_bridge.PRELUDE_DEF_NAMES, "equiv_thm"))
                    + "exit 0\n",
                ),
            ):
                with self.subTest(case=label):
                    fake_tt.write_text(speaks_protocol(body, attr="TT_BIN"), encoding="utf-8")
                    os.chmod(fake_tt, 0o755)
                    with mock.patch.object(tt_bridge.runner, "TT_BIN", fake_tt):
                        with self.assertRaises(tt_bridge.XiryuError):
                            tt_bridge.synthesize_proof("equiv", "a and b", "b and a")
                        with self.assertRaises(tt_bridge.XiryuError):
                            tt_bridge.verify_xrytt_text(tt_bridge.PRELUDE_XRYTT)
                        with self.assertRaises(tt_bridge.XiryuError):
                            tt_bridge.synthesize_bundle(
                                [tt_bridge.TheoremSpec("equiv_thm", "equiv", "a and b", "b and a")]
                            )

    def test_existing_prove_xrytt_regression(self):
        proc = run_cli("prove", "examples/poc_theorem/add_zero.xrytt")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [add_zero_right]", proc.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)


if __name__ == "__main__":
    unittest.main()
