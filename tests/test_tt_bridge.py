"""`xiryu prove --equiv / --implies` (the Rust `tt_bridge`, native only since Issue #137 P2b removed
`xiryu-forge/tt_bridge.py` and `prove` from xiryu-forge/delegate.py)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, make_python_exe, requires_tt, result_line, run_xiryu

# The `.xrytt` prelude every synthesized proof starts with (Rust `tt_bridge::PRELUDE_DEF_NAMES`).
PRELUDE_DEF_NAMES = ("b2n", "bnot", "band", "bor", "bimp", "biff", "bxor", "add", "mul", "le_nat", "eq_nat",
                     "ne_nat", "lt_nat", "ge_nat", "gt_nat", "add_zero_r", "add_succ_r", "bnot_b2n_involutive")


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
        # The written proof (prelude + theorem) re-checked on its own: the kernel certifies every prelude definition.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "trivial.xrytt"
            proc = run_xiryu("prove", "--equiv", "true", "true", "--name", "trivial", "-o", str(out))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = run_xiryu("prove", str(out))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(result_line(res.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        for name in PRELUDE_DEF_NAMES:
            self.assertIn(f"QED [{name}]", res.stdout)
        self.assertIn("QED [trivial]", res.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", res.stdout)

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
                proc = run_xiryu("prove", "--equiv", lhs, rhs, "--name", thm_name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
                self.assertNotIn("Assumed Nat bounds", proc.stdout)
                self.assertIn(f"QED [{thm_name}]", proc.stdout)
                self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

    def test_implies_and_standalone_output_recheck(self):
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "sub" / "imp_proof.xrytt"
            proc = run_xiryu(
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

            # Standalone `xiryu prove OUT.xrytt` must also verify cleanly!
            recheck = run_xiryu("prove", str(out_file))
            self.assertEqual(recheck.returncode, 0, recheck.stdout + recheck.stderr)
            self.assertEqual(result_line(recheck.stdout, "[xiryu-tt] Result: "), "VERIFIED")
            self.assertIn("QED [modus_ponens]", recheck.stdout)
            self.assertIn("VERIFIED (ALL THEOREMS QED)", recheck.stdout)

    def test_dsfl_expr_and_property_macros_via_domain(self):
        # Built-in `workflow` & `config_policy` & `protocol` property macros (both call and statement syntax)
        proc_wf = run_xiryu(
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

        proc_cp = run_xiryu(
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

        proc_proto = run_xiryu(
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

            proc1 = run_xiryu(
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
            self.assertEqual(run_xiryu("prove", str(out_xrytt)).returncode, 0)

            proc2 = run_xiryu(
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
            proc3 = run_xiryu(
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
            proc_bad_state_macro = run_xiryu(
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
            proc_eq = run_xiryu(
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

            proc_imp = run_xiryu(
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
        proc_cap = run_xiryu(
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
                proc = run_xiryu("prove", "--equiv", lhs, rhs)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)

        # Ambiguous `!=` / `==` under `--implies` (both with and without `--domain state_machine`) -> exit 2
        for extra in ((), ("--domain", "state_machine")):
            with self.subTest(extra=extra):
                proc_imp_amb = run_xiryu(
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
                proc = run_xiryu("prove", "--domain", dom, "--equiv", expr, "true")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)

        # Python DSFL passed to `prove --domain` -> ERROR exit 2
        proc_py = run_xiryu("prove", "--domain", "approval_flow", "--equiv", "a", "a")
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
                proc = run_xiryu(*bad_args)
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
        proc_repro = run_xiryu("prove", "--equiv", repro_lhs, "true", "--domain", "workflow")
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
                proc_bad = run_xiryu(*args)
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
        proc_flag = run_xiryu("prove", "--equiv", flag_lhs, "true", "--domain", "workflow")
        self.assertEqual(proc_flag.returncode, 0, proc_flag.stdout + proc_flag.stderr)
        self.assertEqual(result_line(proc_flag.stdout, "[xiryu-tt] Result: "), "VERIFIED")

        proc_flag_pair = run_xiryu(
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
        proc_std = run_xiryu(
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
                proc = run_xiryu("prove", "--equiv", bad_cmp, "true")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)
                self.assertIn("chained", proc.stderr)

        # Unchained `==` with `not` on RHS (`(a and b) == not (not a or not b)`) remains valid (exit 0).
        proc_ok = run_xiryu("prove", "--equiv", "(a and b) == not (not a or not b)", "true")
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
                ok_proc = run_xiryu("prove", "--equiv", lhs, rhs)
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
                proc = run_xiryu("prove", "--equiv", deep, "a")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)
                self.assertIn("maximum nesting depth", proc.stderr)

        # Total AST node cap (`MAX_AST_NODES = 4096`) also exits 2 cleanly without traceback
        huge_flat = " and ".join("a" for _ in range(2100))
        proc_huge = run_xiryu("prove", "--equiv", huge_flat, "a")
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
                proc = run_xiryu(*args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)

    def test_fake_tt_exit_0_without_expected_qed_lines_raises_error(self):
        with tempfile.TemporaryDirectory() as td:
            qeds = "\n".join(f'print("QED [{n}]")' for n in (*PRELUDE_DEF_NAMES, "equiv_thm"))
            for label, body in (
                ("garbage_stdout", 'print("garbage")\nsys.exit(0)\n'),
                ("missing_thm_qed", 'print("VERIFIED (ALL THEOREMS QED)")\nsys.exit(0)\n'),
                ("missing_final_banner", qeds + "\nsys.exit(0)\n"),
            ):
                with self.subTest(case=label):
                    py_body = (
                        "if len(sys.argv) > 1 and sys.argv[1] == '--protocol':\n"
                        "    print('xiryu-tt protocol 2')\n"
                        "    sys.exit(0)\n"
                        + body
                    )
                    fake_tt = make_python_exe(Path(td), f"fake_tt_{label}", py_body)
                    proc = run_xiryu("prove", "--equiv", "a and b", "b and a",
                                   env={**os.environ, "XIRYU_TT": str(fake_tt)})
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIsNone(result_line(proc.stdout, "[xiryu-tt] Result: "), proc.stdout)
                    self.assertIn("[xiryu] ERROR:", proc.stderr)

    def test_existing_prove_xrytt_regression(self):
        proc = run_xiryu("prove", "examples/poc_theorem/add_zero.xrytt")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [add_zero_right]", proc.stdout)
        self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

    def test_bounded_nat_quorum_overlap_and_unclamped_refl_soundness(self):
        with tempfile.TemporaryDirectory() as td:
            out_q = Path(td) / "quorum_overlap.xrytt"
            proc = run_xiryu(
                "prove",
                "--nat-var",
                "n=1..5",
                "--nat-var",
                "q1=0..5",
                "--nat-var",
                "q2=0..5",
                "--implies",
                "2 * q1 > n and 2 * q2 > n and q1 <= n and q2 <= n",
                "q1 + q2 > n",
                "--name",
                "quorum_overlap",
                "-o",
                str(out_q),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
            self.assertIn(
                "Assumed Nat bounds (theorem premise): n in 1..5, q1 in 0..5, q2 in 0..5\n",
                proc.stdout,
            )
            self.assertIn("QED [quorum_overlap]", proc.stdout)
            self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)
            self.assertTrue(out_q.is_file())

            text = out_q.read_text(encoding="utf-8")
            self.assertIn(
                "(def quorum_overlap\n  (Pi ((n Nat) (q1 Nat) (q2 Nat)) (Eq Nat (App bimp ",
                text,
            )
            self.assertIn("(App band (App le_nat n 5) (App le_nat 1 n))", text)
            self.assertIn("(App le_nat q1 5)", text)
            self.assertIn("(App le_nat q2 5)", text)

            # Standalone kernel recheck of emitted `.xrytt`
            recheck = run_xiryu("prove", str(out_q))
            self.assertEqual(recheck.returncode, 0, recheck.stdout + recheck.stderr)
            self.assertEqual(result_line(recheck.stdout, "[xiryu-tt] Result: "), "VERIFIED")
            self.assertIn("QED [quorum_overlap]", recheck.stdout)

        # Verify EVERY `(Refl Nat (Succ Zero))` leaf (< lo, in [lo, hi], and symbolic > hi tail)
        # in a synthesized unclamped bounded-Nat + Bool proof is checked by `xiryu-tt`.
        with tempfile.TemporaryDirectory() as td:
            out_leaf = Path(td) / "leaf.xrytt"
            res = run_xiryu(
                "prove",
                "--implies",
                "active and x >= 1",
                "x + 1 >= 2 and x <= 2",
                "--name",
                "bounded_leaf_soundness",
                "--nat-var",
                "x=1..2",
                "-o",
                str(out_leaf),
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(result_line(res.stdout, "[xiryu-tt] Result: "), "VERIFIED")
            self.assertIn("Assumed Nat bounds (theorem premise): x in 1..2", res.stdout)
            xrytt_text = out_leaf.read_text(encoding="utf-8")
            thm_start = xrytt_text.index("(def bounded_leaf_soundness")
            prefix = xrytt_text[:thm_start]
            thm_body = xrytt_text[thm_start:]
            needle = "(Refl Nat (Succ Zero))"
            pos = 0
            mutated_leaves = 0
            bad_path = Path(td) / "mutated.xrytt"
            while True:
                idx = thm_body.find(needle, pos)
                if idx == -1:
                    break
                mutated_leaves += 1
                bad_path.write_text(prefix + thm_body[:idx] + "(Refl Nat Zero)" + thm_body[idx + len(needle) :],
                                    encoding="utf-8")
                bad_res = run_xiryu("prove", str(bad_path))
                self.assertEqual(result_line(bad_res.stdout, "[xiryu-tt] Result: "), "REJECTED",
                                 f"leaf #{mutated_leaves} was not rejected")
                self.assertEqual(bad_res.returncode, 1)
                pos = idx + len(needle)
        # x=0 (< lo) -> 1 leaf; x=1 (active=0,1) -> 2 leaves; x=2 (active=0,1) -> 2 leaves; x>=3 tail -> 1 leaf
        self.assertEqual(mutated_leaves, 6)

    def test_bounded_nat_arithmetic_comparisons_and_domain_macros(self):
        cases = [
            (
                "distributive_law",
                ("a=0..3", "b=0..3", "c=0..3"),
                None,
                "equiv",
                "(a + b) * c == a * c + b * c",
                "true",
            ),
            (
                "all_six_nat_cmps",
                ("x=0..4", "y=0..4"),
                None,
                "equiv",
                "(x < y) and ((x >= y) == (not (x < y)))",
                "(x <= y and x != y) and (y > x) and not (x == y)",
            ),
            (
                "singleton_hi_16_and_lit_64",
                ("x=16..16",),
                None,
                "implies",
                "x * 4 == 64",
                "x + 48 >= 64 and not (x != 16)",
            ),
            (
                "reserved_tt_and_prelude_nat_names",
                ("Nat=1..2", "mul=0..2"),
                None,
                "implies",
                "2 * mul >= Nat",
                "mul >= 1",
            ),
            (
                "config_policy_spof_macro_call",
                ("replicas=0..5",),
                "config_policy",
                "equiv",
                "no_single_point_of_failure(replicas) when prod",
                "prod -> replicas >= 2",
            ),
            (
                "config_policy_spof_macro_stmt",
                ("replicas=0..4",),
                "config_policy",
                "implies",
                "no_single_point_of_failure replicas + 1 when active",
                "active -> replicas >= 1",
            ),
            (
                "exact_256_case_cap_boundary",
                ("n=0..15",),
                None,
                "implies",
                "b1 and b2 and b3 and b4 and n <= 15",
                "n < 16 and b1",
            ),
        ]
        for thm_name, nat_vars, dom, kind, lhs, rhs in cases:
            with self.subTest(theorem=thm_name):
                cli_args = ["prove"]
                for nv in nat_vars:
                    cli_args.extend(["--nat-var", nv])
                if dom is not None:
                    cli_args.extend(["--domain", dom])
                cli_args.extend([f"--{kind}", lhs, rhs, "--name", thm_name])
                proc = run_xiryu(*cli_args)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
                expected_bounds = ", ".join(nv.replace("=", " in ") for nv in nat_vars)
                self.assertIn(f"Assumed Nat bounds (theorem premise): {expected_bounds}\n", proc.stdout)
                self.assertIn(f"QED [{thm_name}]", proc.stdout)
                self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)

    def test_bounded_nat_counterexample_rejected_exit_1(self):
        with tempfile.TemporaryDirectory() as td:
            out_bad = Path(td) / "bad_quorum.xrytt"
            # Weakening `>` to `>=` (`2 * q1 >= n and 2 * q2 >= n`) fails at even n (e.g. n=4, q1=2, q2=2)
            proc = run_xiryu(
                "prove",
                "--nat-var",
                "n=4..5",
                "--nat-var",
                "q1=0..5",
                "--nat-var",
                "q2=0..5",
                "--implies",
                "2 * q1 >= n and 2 * q2 >= n and q1 <= n and q2 <= n",
                "q1 + q2 > n",
                "-o",
                str(out_bad),
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "REJECTED")
            self.assertIn(
                "Assumed Nat bounds (theorem premise): n in 4..5, q1 in 0..5, q2 in 0..5\n",
                proc.stdout,
            )
            self.assertIn("Counterexample: n=4, q1=2, q2=2: lhs=true, rhs=false", proc.stdout)
            self.assertFalse(out_bad.exists())

            # Mixed Nat + Bool counterexample includes both integer and boolean assignments
            proc_mix = run_xiryu(
                "prove",
                "--nat-var",
                "r=1..3",
                "--implies",
                "enforced and r >= 1",
                "r >= 2",
            )
            self.assertEqual(proc_mix.returncode, 1, proc_mix.stdout + proc_mix.stderr)
            self.assertEqual(result_line(proc_mix.stdout, "[xiryu-tt] Result: "), "REJECTED")
            self.assertIn("Assumed Nat bounds (theorem premise): r in 1..3\n", proc_mix.stdout)
            self.assertIn("Counterexample: r=1, enforced=true: lhs=true, rhs=false", proc_mix.stdout)

    def test_bounded_nat_sort_separation_subtraction_and_cap_errors_exit_2(self):
        # 1. Subtraction and negative integer literals -> exit 2 with rewrite guidance
        for label, expr in (
            ("binary_sub", "n - 1 <= 2"),
            ("neg_literal_lhs", "-1 <= n"),
            ("neg_literal_rhs", "n == -2"),
            ("sub_in_parens", "(n - 0) == n"),
        ):
            with self.subTest(sub_case=label):
                proc = run_xiryu("prove", "--nat-var", "n=0..3", "--equiv", expr, "true")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("[xiryu] ERROR:", proc.stderr)
                self.assertIn("subtraction on Nat is not supported in prove", proc.stderr)
                self.assertIn("rewrite 'a - b <= c' as 'a <= b + c'", proc.stderr)

        # 2. Strict two-sorted separation (Nat in Bool context, Bool/untyped in Nat context, literal/Peano caps)
        bad_formulas = [
            ("nat_in_and", ("--nat-var", "n=0..2", "--equiv", "n and true", "true")),
            ("nat_in_or", ("--nat-var", "n=0..2", "--equiv", "false or n", "true")),
            ("nat_in_not", ("--nat-var", "n=0..2", "--equiv", "not n", "false")),
            ("nat_in_imp", ("--nat-var", "n=0..2", "--equiv", "n -> true", "true")),
            ("nat_in_iff", ("--nat-var", "n=0..2", "--equiv", "n <-> n", "true")),
            ("nat_top_level", ("--nat-var", "n=0..2", "--implies", "n", "n")),
            ("int_lit_top_level", ("--nat-var", "n=0..2", "--equiv", "0", "false")),
            ("bool_var_in_add", ("--nat-var", "n=0..2", "--equiv", "a and (a + 1 == 2)", "false")),
            ("undeclared_in_add", ("--nat-var", "n=0..2", "--equiv", "m + 1 == 2", "false")),
            ("bool_expr_in_mul", ("--nat-var", "n=0..2", "--equiv", "(a or b) * 2 == 0", "false")),
            ("bool_const_in_lt", ("--nat-var", "n=0..2", "--equiv", "true < 2", "true")),
            ("bool_var_in_le", ("--nat-var", "n=0..2", "--equiv", "n <= a", "true")),
            ("nat_eq_bool_const", ("--nat-var", "n=0..2", "--equiv", "n == true", "false")),
            ("nat_neq_bool_var", ("--nat-var", "n=0..2", "--equiv", "a or (n != a)", "true")),
            ("untyped_eq_with_nat_var", ("--nat-var", "n=0..2", "--equiv", "(n == 1) and (x == y)", "false")),
            ("chained_nat_le", ("--nat-var", "n=0..5", "--equiv", "1 <= n <= 5", "true")),
            ("lit_over_64", ("--nat-var", "n=0..2", "--equiv", "n <= 65", "true")),
            ("peano_product_over_1024", ("--nat-var", "n=0..1", "--equiv", "64 * 64 == 0", "false")),
            ("division_op", ("--nat-var", "n=0..2", "--equiv", "n / 2 == 0", "true")),
            ("adjacent_digit_ident", ("--nat-var", "q1=0..2", "--equiv", "2q1 > 1", "true")),
            (
                "nat_var_to_flag_macro",
                ("--domain", "workflow", "--nat-var", "n=0..2", "--equiv", "forbid_flag(n)", "true"),
            ),
            (
                "undeclared_to_int_macro",
                (
                    "--domain",
                    "config_policy",
                    "--nat-var",
                    "n=0..2",
                    "--equiv",
                    "no_single_point_of_failure(other_var)",
                    "true",
                ),
            ),
        ]
        for label, extra in bad_formulas:
            with self.subTest(sort_case=label):
                proc = run_xiryu("prove", *extra)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)

        # 3. Invalid `--nat-var` CLI flags, malformed specs, bounds > 16, and domain product > 256 -> exit 2
        proof_path = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        bad_cli = [
            ("nat_var_alone", ("prove", "--nat-var", "n=0..2")),
            ("nat_var_with_xrytt", ("prove", proof_path, "--nat-var", "n=0..2")),
            ("missing_eq", ("prove", "--nat-var", "n", "--equiv", "true", "true")),
            ("missing_dots", ("prove", "--nat-var", "n=2", "--equiv", "true", "true")),
            ("extra_dots", ("prove", "--nat-var", "n=0..1..2", "--equiv", "true", "true")),
            ("lo_gt_hi", ("prove", "--nat-var", "n=4..3", "--equiv", "true", "true")),
            ("neg_lo", ("prove", "--nat-var", "n=-1..3", "--equiv", "true", "true")),
            ("hi_over_16", ("prove", "--nat-var", "n=0..17", "--equiv", "true", "true")),
            ("bad_ident_digit", ("prove", "--nat-var", "1n=0..2", "--equiv", "true", "true")),
            ("double_underscore", ("prove", "--nat-var", "a__b=0..2", "--equiv", "true", "true")),
            ("kw_true", ("prove", "--nat-var", "true=0..2", "--equiv", "true", "true")),
            ("kw_and", ("prove", "--nat-var", "and=0..2", "--equiv", "true", "true")),
            ("kw_state", ("prove", "--nat-var", "state=0..2", "--equiv", "true", "true")),
            ("duplicate_nat_var", ("prove", "--nat-var", "n=0..2", "--nat-var", "n=0..3", "--equiv", "n == 0", "n <= 0")),
            ("newline_in_nat_var", ("prove", "--nat-var", "n=0..2\n", "--equiv", "true", "true")),
            (
                "macro_name_collision",
                ("prove", "--domain", "workflow", "--nat-var", "forbid_flag=0..1", "--equiv", "true", "true"),
            ),
            (
                "nat_product_289_over_256",
                ("prove", "--nat-var", "a=0..16", "--nat-var", "b=0..16", "--equiv", "a + b == b + a", "true"),
            ),
            (
                "mixed_bool_nat_512_over_256",
                (
                    "prove",
                    "--nat-var",
                    "n=0..15",
                    "--implies",
                    "b1 and b2 and b3 and b4 and b5 and n <= 15",
                    "b1",
                ),
            ),
        ]
        for label, args in bad_cli:
            with self.subTest(cli_case=label):
                proc = run_xiryu(*args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)

    def test_ast_no_unused_imports_or_dead_helpers(self):
        import ast

        repo_root = Path(__file__).resolve().parent.parent
        public_exports = {
            "xiryu-forge/delegate.py": set(),
        }
        for rel, allowed_top in public_exports.items():
            src = (repo_root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
            defs: dict[str, int] = {}
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    defs[node.name] = node.lineno
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        defs[alias.asname or alias.name.split(".")[0]] = node.lineno
                elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                    for alias in node.names:
                        defs[alias.asname or alias.name] = node.lineno
            loaded = {
                n.id
                for n in ast.walk(tree)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            }
            unused = {k: ln for k, ln in defs.items() if k not in loaded and k not in allowed_top}
            self.assertEqual(unused, {}, f"unused top-level definitions/imports in {rel}: {unused}")


if __name__ == "__main__":
    unittest.main()
