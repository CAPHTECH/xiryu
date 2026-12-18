"""Spec text handling that must not change what is verified.

- Lines are split on "\\n" only. str.splitlines() also splits on U+2028, \\f, \\v, \\x1c-\\x1e
  and \\x85, so text an editor shows inside one comment line became a live directive
  (a hidden `rule` turned a VIOLATION into VERIFIED). Such characters are now a SPEC ERROR.
- Reserved words cannot be enum values (`enum s = and | b` used to be accepted but `s==and`
  could not be written).
- meta must not pass a spec it could not mutate.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "xiryu-forge"))
import bmc_compiler  # noqa: E402
from bmc_compiler import XrySpecError  # noqa: E402

from helpers import requires_cadical, requires_kernel  # noqa: E402


class LineSplittingTest(unittest.TestCase):
    VISIBLE = "steps 2\nvar a\ninit not a\ntrans next.a\nforbid a\n"

    def test_hidden_directive_after_separator_is_rejected(self):
        for sep in (" ", " ", "\x0c", "\x0b", "\x1c", "\x1d", "\x1e", "\x85"):
            with self.subTest(sep=hex(ord(sep))):
                text = f"# note{sep}rule not a\n" + self.VISIBLE
                with self.assertRaises(XrySpecError) as cm:
                    bmc_compiler.parse_spec(text)
                self.assertIn("line 1:", str(cm.exception))
                self.assertIn("is not allowed", str(cm.exception))

    def test_other_control_characters_are_rejected(self):
        for ch in ("\x00", "\x01", "\x1b", "\x7f"):
            with self.subTest(ch=hex(ord(ch))):
                with self.assertRaises(XrySpecError):
                    bmc_compiler.parse_spec(f"var a{ch}\nforbid a\n")

    def test_crlf_tab_and_line_numbers(self):
        spec = bmc_compiler.parse_spec(self.VISIBLE.replace("\n", "\r\n").replace("var a", "var a\t"))
        self.assertEqual(spec.steps, 2)
        with self.assertRaises(XrySpecError) as cm:
            bmc_compiler.parse_spec("var a\r\n\r\nrule (a\r\nforbid a\r\n")
        self.assertIn("line 3:", str(cm.exception))


class ReservedEnumValueTest(unittest.TestCase):
    def test_reserved_words_are_not_enum_values(self):
        for word in sorted(bmc_compiler.RESERVED):
            with self.subTest(word=word):
                with self.assertRaises(XrySpecError) as cm:
                    bmc_compiler.parse_spec(f"enum s = {word} | b\nforbid s==b\n")
                self.assertIn("reserved word", str(cm.exception))


@requires_cadical
@requires_kernel
class MetaMutantsTest(unittest.TestCase):
    def run_meta(self, text):
        """Native `xiryu meta` (Issue #137 P2b: the Python mutator is gone); `ok` is exit 0, and only 0 / 1 are verdicts."""
        import tempfile
        from helpers import run_xiryu
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.xry"
            p.write_text(text)
            proc = run_xiryu("meta", str(p))
        self.assertIn(proc.returncode, (0, 1), proc.stdout + proc.stderr)
        return proc.returncode == 0, proc.stdout

    def test_no_mutants_is_not_a_pass(self):
        ok, out = self.run_meta("var a\nvar b\ninit not a\nforbid a and b\n")
        self.assertFalse(ok)
        self.assertIn("no mutants generated", out)

    def test_action_guards_and_fairness_are_mutated(self):
        ok, out = self.run_meta(
            "mode ltl\nsteps 2\nvar a\ninit not a\n"
            "action set: not a => next.a\naction idle: not a => true\naction stay: a => true\n"
            "weak_fair set\neventually a\n")
        self.assertIn("s.xry:8: weak_fair set'", out)
        self.assertIn("[guard -> true]", out)
        self.assertIn("PASS (caught): 's.xry:8: weak_fair set'", out)


class IncludeAndLimitsTest(unittest.TestCase):
    def test_duplicate_steps_is_an_error_also_across_includes(self):
        import tempfile
        with self.assertRaises(XrySpecError):
            bmc_compiler.parse_spec("steps 3\nsteps 0\nvar a\nforbid a\n")
        with tempfile.TemporaryDirectory() as d:
            Path(d, "inc.xry").write_text("steps 0\n")
            with self.assertRaises(XrySpecError) as cm:
                bmc_compiler.parse_spec("steps 3\ninclude inc.xry\nvar a\nforbid a\n",
                                        base_dir=Path(d), source_name="main.xry")
            self.assertIn("inc.xry:1:", str(cm.exception))

    def test_product_cap_error_is_not_swallowed_by_parentheses(self):
        with self.assertRaises(XrySpecError) as cm:
            bmc_compiler.parse_spec("int x 0..1023\nint y 0..1023\nforbid ((x + y) < 3)\n")
        self.assertIn("combinations", str(cm.exception))

    def test_include_needs_the_typed_path_to_be_a_file(self):
        import subprocess
        import tempfile
        cli = Path(__file__).resolve().parent.parent / "xiryu-forge/delegate.py"
        with tempfile.TemporaryDirectory() as d:
            Path(d, "decl.xry").write_text("var a\n")
            main = Path(d, "main.xry")
            main.write_text("include decl.xry\nforbid a and not a\n")
            with open(main) as f:  # stdin redirected from a regular file
                r = subprocess.run([sys.executable, str(cli), "check", "/dev/stdin"], stdin=f,
                                   capture_output=True, text=True, cwd=d)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("requires a file-backed spec", r.stderr)


@requires_cadical
@requires_kernel
class IntDeclarationBoundsTest(unittest.TestCase):
    """Issue #134: out-of-i64 and >4300-digit `int` declaration bounds (including 4301 zeros)
    must produce identical, clean SPEC ERROR verdicts across native `xiryu`, `delegate.py`,
    `bmc_compiler.parse_spec`, and the differential reference oracle (never `ValueError` or
    `req_id mismatch`)."""

    def test_issue_134_int_decl_bounds_across_frontends(self):
        import json
        import subprocess
        import tempfile

        from native_cli import run_native

        repo = Path(__file__).resolve().parent.parent
        delegate = repo / "xiryu-forge/delegate.py"
        sys.path.insert(0, str(repo / "tests" / "differential"))
        import reference as diff_ref  # noqa: E402

        cases = [
            (
                "out_of_i64_pos",
                "mode bmc\nsteps 0\nint c 9223372036854775808..9223372036854775809\nforbid false\n",
                "does not fit in a signed 64-bit integer",
            ),
            (
                "out_of_i64_neg",
                "mode bmc\nsteps 0\nint c -9223372036854775810..-9223372036854775809\nforbid false\n",
                "does not fit in a signed 64-bit integer",
            ),
            (
                "over_4300_nines",
                f"mode bmc\nsteps 0\nint c 0..{'9' * 4301}\nforbid false\n",
                "exceeds the 4300-digit limit (4301 digits)",
            ),
            (
                "over_4300_zeros",
                f"mode bmc\nsteps 0\nint c 0..{'0' * 4301}\nforbid false\n",
                "exceeds the 4300-digit limit (4301 digits)",
            ),
            (
                "over_4300_lo_zeros",
                f"mode bmc\nsteps 0\nint c -{'0' * 4301}..0\nforbid false\n",
                "exceeds the 4300-digit limit (4301 digits)",
            ),
            (
                "out_of_i64_hi_only",
                "mode bmc\nsteps 0\nint c 9223372036854775807..9223372036854775808\nforbid false\n",
                "does not fit in a signed 64-bit integer",
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            for name, text, expected_substr in cases:
                with self.subTest(case=name):
                    p = Path(td) / f"{name}.xry"
                    p.write_text(text, encoding="utf-8")

                    r_native = run_native(["check", str(p)])
                    r_del = subprocess.run(
                        [sys.executable, str(delegate), "check", str(p)],
                        capture_output=True, text=True, timeout=60,
                    )
                    r_del_json = subprocess.run(
                        [sys.executable, str(delegate), "check", "--json", str(p)],
                        capture_output=True, text=True, timeout=60,
                    )

                    for label, r in (("native", r_native), ("delegate", r_del)):
                        self.assertEqual(r.returncode, 2, f"{label}: {r.stdout + r.stderr}")
                        self.assertEqual(r.stdout, "", f"{label}: unexpected stdout: {r.stdout!r}")
                        self.assertTrue(r.stderr.startswith("[xiryu] SPEC ERROR: "), f"{label}: {r.stderr!r}")
                        self.assertIn(expected_substr, r.stderr, f"{label}: {r.stderr!r}")
                        self.assertNotIn("Traceback", r.stderr)
                        self.assertNotIn("ValueError", r.stderr)
                        self.assertNotIn("req_id mismatch", r.stderr)
                    self.assertEqual(r_native.stderr, r_del.stderr)

                    r_native_json = run_native(["check", "--json", str(p)])
                    self.assertEqual(r_del_json.returncode, 2, r_del_json.stdout + r_del_json.stderr)
                    self.assertEqual(r_native_json.returncode, 2, r_native_json.stdout + r_native_json.stderr)
                    self.assertEqual(r_native_json.stdout, r_del_json.stdout)
                    doc = json.loads(r_del_json.stdout)
                    self.assertEqual(doc["results"][0]["status"], "SPEC ERROR", doc)
                    self.assertIn(expected_substr, doc["results"][0]["error"], doc)

                    with self.assertRaises(XrySpecError) as cm:
                        bmc_compiler.parse_spec(text)
                    self.assertIn(expected_substr, str(cm.exception))

                    with self.assertRaises(diff_ref.SpecError):
                        diff_ref.parse_spec(text)

            # Exact boundaries remain accepted and agree across native and delegate.
            for name, text in (
                ("i64_max", "mode bmc\nsteps 0\nint c 9223372036854775807..9223372036854775807\nforbid false\n"),
                ("i64_min", "mode bmc\nsteps 0\nint c -9223372036854775808..-9223372036854775808\nforbid false\n"),
                ("exact_4300_zeros", f"mode bmc\nsteps 0\nint c 0..{'0' * 4300}\nforbid false\n"),
            ):
                with self.subTest(valid=name):
                    p = Path(td) / f"{name}.xry"
                    p.write_text(text, encoding="utf-8")
                    r_native = run_native(["check", str(p)])
                    r_del = subprocess.run(
                        [sys.executable, str(delegate), "check", str(p)],
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(r_native.returncode, 0, r_native.stdout + r_native.stderr)
                    self.assertEqual(r_del.returncode, 0, r_del.stdout + r_del.stderr)
                    self.assertEqual(r_native.stdout, r_del.stdout)
                    self.assertIsNotNone(diff_ref.parse_spec(text))


if __name__ == "__main__":
    unittest.main()
