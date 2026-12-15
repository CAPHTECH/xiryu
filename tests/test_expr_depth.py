"""Expression nesting limit (Issue #126).

Every `.xry` expression is measured on its tokens (`bmc_compiler._expr_depth`, mirrored by
`xry_parser::expr_depth` in Rust) before any recursive code runs; deeper than `MAX_EXPR_DEPTH` is a
SPEC ERROR with the same message in both frontends, never a RecursionError (Python, exit 1) or a
stack overflow (Rust, exit 134). These tests pin the measure, both sides of the limit for each kind
of nesting and each place an expression is written, and the three CLIs end to end.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel
from test_rust_xiryu_cli_parity import _find_native_xiryu, _run_py_backend, _run_rs

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "xiryu-forge"))
import bmc_compiler as bc  # noqa: E402
import declarative_domain as dd  # noqa: E402
import declarative_schema as ds  # noqa: E402
import mutator  # noqa: E402

LIMIT = bc.MAX_EXPR_DEPTH

# (expression, depth); `xry_parser.rs` (`expr_depth_matches_bmc_compiler`) holds the same table.
EXPR_DEPTHS = [
    ("x", 1),
    ("(x)", 2),
    ("x -> x -> x", 3),
    ("not not x", 3),
    ("not a and not b and not c", 2),
    ("((x -> x -> x) <-> a) <-> a", 7),
    ("n + n + 1 > 2 and m + 1 > 2", 3),
    ("((x", 3),
    ("x))", 1),
    (") (x", 2),
    ("not (not (x))", 5),
    ("a <-> (b", 3),
    ("(a) and ((b) or (c))", 3),
    ("- - n == 0", 3),
    ("unchanged(a, b) and havoc(c)", 2),
    ("m[k] -> next.m[-1] == 2", 2),
    ("x <-> y -> z or not w", 4),
    ("(n - 1) + 1 == (n)", 4),
    ("not (a -> b) or c -> d", 5),
    ("n >= -1", 1),
    ("(-1) < n and n + -1 == 0", 2),
    ("not -1 < n", 2),
    ("- - 3 == n", 2),
    ("x - 1 == n -1", 3),
    # Quantifiers (#119 Phase 1b): the header's `(` is the only level; the keyword adds none.
    ("forall(k in m: x)", 2),
    ("count(k in m: m[k] and not x) >= 1", 3),
    ("not exists(k in m: forall(j in m: x -> y))", 5),
    ("count(k in m: (x)) >= -1", 3),
    ("forall(k in m: count(j in m: m[j]) == 2) <-> x", 4),
    ("exists(k in m: not m[k]) and (forall(j in m: m[j]))", 3),
    ("forall(k in m: x", 2),
]

_H = "mode bmc\nsteps 2\nvar x\nvar y\nint n 0..3\n"


def _not_parens(d: int) -> str:
    """`not ( not ( ... true ) )` of depth exactly `d`."""
    q = (d - 1) // 2 if d % 2 else (d - 2) // 2
    inner = "not (" * q + "true" + ")" * q
    return inner if d % 2 else f"({inner})"


def depth_specs(d: int) -> dict[str, tuple[str, int, bool]]:
    """One spec per kind of nesting, whose deepest expression has depth exactly `d`:
    name -> (text, line of that expression, whether to build CNF). A `<->` chain is only parsed:
    its CNF grows exponentially with the chain length (unrelated to the limit)."""
    p = d - 1
    return {
        "paren_forbid": (_H + "forbid " + "(" * p + "x and n == 3" + ")" * p + "\n", 6, True),
        "not_init": (_H + "init " + "not " * p + "x\nforbid false\n", 6, True),
        "imp_trans": (_H + "trans " + "next.x -> " * (p - 1) + "not next.x\nforbid false\n", 6, True),
        "int_paren_assume": (_H + "assume " + "(" * p + "n" + ")" * p + " == 0\nforbid false\n", 6, True),
        "neg_forbid": (_H + "forbid n == " + "- " * p + "n\n", 6, True),
        "plus_effect": (_H + "action go: true => next.n == n" + " + 0" * p + " and havoc(x)\nforbid false\n", 6, True),
        "not_paren_guard": (_H + f"action go: {_not_parens(d)} => unchanged(x)\nforbid false\n", 6, True),
        "map_effect": (
            "mode bmc\nsteps 2\nmap m : a | b -> bool\naction go(k in m): true => "
            + "next.m[k] -> " * (p - 1) + "not next.m[k]\nforbid false\n",
            4,
            True,
        ),
        "havoc_iff_effect": (
            _H + "action go: true => havoc(y) and (" + " <-> ".join(["next.x"] * (d - 1)) + ")\nforbid false\n",
            6,
            False,
        ),
        # Quantifiers (#119 Phase 1b): 15 `forall` and a `count` (each `(` a level) around parentheses.
        "quant_forbid": (
            _H + "set s : a\nset t : a | b\nforbid " + "".join(f"forall(i{i} in s: " for i in range(15))
            + "count(j in t: " + "(" * (d - 17) + "t[j] and x" + ")" * (d - 17) + ") >= 1" + ")" * 15 + "\n",
            8,
            True,
        ),
        "quant_effect": (
            "mode bmc\nsteps 2\nset m : a | b\naction go(k in m): true => next.m[k] and "
            + "".join(f"exists(j{i} in m: " for i in range(3)) + "(" * (d - 4) + "m[j2]" + ")" * (d - 4) + ")" * 3
            + "\nforbid false\n",
            4,
            True,
        ),
    }


def depth_message(depth: int) -> str:
    return (
        f"Expression nesting depth {depth} exceeds the limit of {LIMIT} "
        "(each `(`, `not`, `->`, `<->`, `+` and `-` adds a level)"
    )


# The inputs of Issue #126: (name, text, line, depth).
ISSUE_INPUTS = [
    ("imp_1050", _H + "forbid " + " -> ".join(["x"] * 1050) + "\n", 6, 1050),
    (
        "havoc_iff_1050",
        _H + "action go: true => havoc(y) and (" + " <-> ".join(["next.x"] * 1050) + ")\nforbid false\n",
        6,
        1051,
    ),
    ("iff_100000", _H + "action go: true => " + " <-> ".join(["next.x"] * 100_000) + "\nforbid false\n", 6, 100_000),
]


class DepthMeasureTest(unittest.TestCase):
    def test_table(self):
        for expr, want in EXPR_DEPTHS:
            with self.subTest(expr=expr):
                self.assertEqual(bc._expr_depth(bc._tokenize_expr(expr, 1)), want)

    def test_generated_specs_have_the_requested_depth(self):
        for d in (LIMIT, LIMIT + 1):
            for name, (text, line, _) in depth_specs(d).items():
                with self.subTest(name=name, d=d):
                    expr = text.splitlines()[line - 1].split(" ", 1)[1]
                    if expr.startswith(("go:", "go(k in m):")):
                        expr = expr.split(":", 1)[1]
                    got = max(bc._expr_depth(bc._tokenize_expr(e, line)) for e in expr.split("=>"))
                    self.assertEqual(got, d)


class LimitTest(unittest.TestCase):
    def test_at_the_limit_parses_and_compiles(self):
        # The pure-Python parser and CNF builder at the limit, under the interpreter's own recursion limit.
        for name, (text, _, cnf) in depth_specs(LIMIT).items():
            with self.subTest(name=name):
                spec = bc.parse_spec(text)
                if cnf:
                    self.assertTrue(list(bc.iter_phases(spec)))

    def test_above_the_limit_is_a_spec_error(self):
        for name, (text, line, _) in depth_specs(LIMIT + 1).items():
            with self.subTest(name=name):
                with self.assertRaises(bc.XryLimitError) as cm:
                    bc.parse_spec(text)
                self.assertEqual(str(cm.exception), f"line {line}: {depth_message(LIMIT + 1)}")

    def test_issue_inputs(self):
        for name, text, line, depth in ISSUE_INPUTS:
            with self.subTest(name=name):
                with self.assertRaises(bc.XryLimitError) as cm:
                    bc.parse_spec(text)
                self.assertEqual(str(cm.exception), f"line {line}: {depth_message(depth)}")

    def test_flat_chains_do_not_count(self):
        for op in ("and", "or"):
            spec = bc.parse_spec(_H + "forbid " + f" {op} ".join(["x"] * 5000) + "\n")
            self.assertEqual(len(spec.forbids), 1)


@requires_cadical
@requires_kernel
class DepthCliParityTest(unittest.TestCase):
    """Both sides of the limit through the native binary, xiryu.py with the Rust forge, and xiryu.py
    without it: byte-identical stdout, stderr and exit code."""

    def three_way(self, args: list[str]) -> tuple[int, str, str]:
        rs = _run_rs(_find_native_xiryu(), args)
        got = (rs.returncode, rs.stdout, rs.stderr)
        for backend in ("rust", "python"):
            py = _run_py_backend(args, backend)
            self.assertEqual(got, (py.returncode, py.stdout, py.stderr), f"native vs xiryu.py ({backend} forge) for {args!r}")
        return got

    @staticmethod
    def write(td: Path, name: str, text: str) -> str:
        (td / name).write_text(text, encoding="utf-8")
        return str(td / name)

    def test_check_both_sides_of_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            at = [self.write(td, f"{n}_at.xry", t) for n, (t, _, cnf) in depth_specs(LIMIT).items() if cnf]
            rc, out, err = self.three_way(["check", *at])
            self.assertNotIn("SPEC ERROR", out + err)
            self.assertNotIn("Traceback", out + err)
            self.assertIn(rc, (0, 1, 3), out + err)
            above = depth_specs(LIMIT + 1)
            for name, (text, line, _) in above.items():
                self.write(td, f"{name}_above.xry", text)
            rc, out, err = self.three_way(["check", *(str(td / f"{n}_above.xry") for n in above)])
            self.assertEqual(rc, 2)
            for name, (_, line, _) in above.items():
                self.assertIn(f"[xiryu] SPEC ERROR: {name}_above.xry:{line}: {depth_message(LIMIT + 1)}\n", out, name)

    def test_issue_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text, line, depth in ISSUE_INPUTS:
                with self.subTest(name=name):
                    got = self.three_way(["check", self.write(Path(tmp), f"{name}.xry", text)])
                    self.assertEqual(got, (2, "", f"[xiryu] SPEC ERROR: {name}.xry:{line}: {depth_message(depth)}\n"))

    def test_refine_structure_and_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            spec = self.write(td, "s.xry", depth_specs(LIMIT)["paren_forbid"][0])
            trace = self.write(td, "t.json", '{"steps": [{"state": {"x": false, "y": false, "n": 0}}]}')
            for d in (LIMIT, LIMIT + 1):
                deep = "(" * (d - 1) + "n" + ")" * (d - 1)
                runs = {
                    "refine": ["refine", spec, spec, self.write(td, f"m{d}.txt", f"x := {deep} == 1\ny := y\nn := n\n")],
                    "structure": ["structure", "--monotone", deep, spec],
                    "trace": ["trace", "check", self.write(td, f"t{d}.xry", depth_specs(d)["paren_forbid"][0]), trace],
                }
                for what, args in runs.items():
                    with self.subTest(what=what, d=d):
                        rc, out, err = self.three_way(args)
                        self.assertNotIn("Traceback", out + err)
                        if d > LIMIT:
                            self.assertEqual(rc, 2, out + err)
                            self.assertIn(depth_message(d), out + err)
                        else:
                            self.assertNotIn("nesting depth", out + err)


if __name__ == "__main__":
    unittest.main()


# --- DSFL (declarative) expressions: the same measure at the DSFL entry, and the lowering ---

# (DSFL expression, depth) on the DSFL tokenizer, where `!` is `not`; `xiryu-decl-ir/src/depth.rs`
# (`dsfl_depths`) holds the same table.
DSFL_DEPTHS = [
    ("!a", 2),
    ("! !a", 3),
    ("not !a and !b", 3),
    ("!(a)", 3),
    ("forall(i in p: !i)", 3),
    ("n + 1 > -1", 2),
]

# config_policy with ints and flags; the expression is `assume` on line 7.
_DSFL_HEAD = "mode bmc\nsteps 0\nint n 0..4\nvar a\nvar b\nvar c\nassume "
_DSFL_TAIL = "\nno_single_point_of_failure n\n"

# (DSFL expression, lowered `rule` line): same-operator chains without inner parentheses, so the
# `.xry` depth follows the source. `xiryu-decl-xry/src/lib.rs` (`DSFL_EMIT`) holds the same table.
DSFL_EMIT = [
    ("n + 1 - 2 + n == 1", "rule int_n + 1 - 2 + int_n == 1"),
    ("n - (1 + 1) == -1", "rule int_n - (1 + 1) == -1"),
    ("- - n == 0", "rule --(int_n) == 0"),
    ("-(n + 1) < 0", "rule -(int_n + 1) < 0"),
    ("not not a", "rule (not not var_a)"),
    ("! !a", "rule (not not var_a)"),
    ("not (a -> b)", "rule (not (var_a -> var_b))"),
    ("a -> b -> c", "rule (var_a -> var_b -> var_c)"),
    ("(a -> b) -> c", "rule ((var_a -> var_b) -> var_c)"),
    ("a <-> b <-> c", "rule (var_a <-> var_b <-> var_c)"),
    ("a <-> (b <-> c)", "rule (var_a <-> (var_b <-> var_c))"),
    ("not (a and b) or c", "rule ((not (var_a and var_b)) or var_c)"),
    ("n + 1 > 2 -> a", "rule (int_n + 1 > 2 -> var_a)"),
]


def _schema(name: str):
    return dd.load_declarative_schema(dict(ds.list_declarative_templates())[name])


def dsfl_sum(k: int) -> str:
    """config_policy spec whose `assume` (line 4) adds `+ 0` k times: depth k + 1."""
    return "mode bmc\nsteps 0\nint n 0..4\nassume n" + " + 0" * k + " == 1\nno_single_point_of_failure n\n"


def dsfl_macro(k: int) -> str:
    """db_migration spec whose `forbid` (line 9) puts k `not` before the `has_legacy_writer` macro:
    depth k + 2 at the call, k + 4 with the macro body."""
    return (
        "mode bmc\nsteps 1\npool pods 1 {\n  healthy: bool = true\n  mode: enum(v1_legacy, v1_dual, v2_new) = v1_legacy\n}\n"
        "var x\ninit not x\nforbid " + "not " * k + "has_legacy_writer(pods) and x\n"
    )


class DsflDepthTest(unittest.TestCase):
    def test_table(self):
        for expr, want in DSFL_DEPTHS:
            with self.subTest(expr=expr):
                self.assertEqual(bc._expr_depth([t.text for t in ds._tokenize_expr(expr, 1, None)]), want)

    def test_entry_limit(self):
        # Codex review of 9abbc71: 60000 additions were a RecursionError (Python) / SIGABRT (Rust).
        schema = _schema("config_policy")
        for k, depth in ((60_000, 60_001), (LIMIT, LIMIT + 1)):
            with self.subTest(k=k):
                with self.assertRaises(bc.XryLimitError) as cm:
                    dd.parse_declarative_spec(schema, dsfl_sum(k), source_name="s.dsl")
                self.assertEqual(str(cm.exception), f"s.dsl:4: {depth_message(depth)}")
        # Just below: accepted, and the lowered `.xry` (one group) is within the limit too.
        xry = dd.emit_xry(dd.parse_declarative_spec(schema, dsfl_sum(LIMIT - 1)))
        self.assertIn("\nrule int_n" + " + 0" * (LIMIT - 1) + " == 1\n", xry)
        bc.parse_spec(xry)

    def test_macro_body_adds_the_callers_depth(self):
        schema = _schema("db_migration")
        xry = dd.emit_xry(dd.parse_declarative_spec(schema, dsfl_macro(LIMIT - 4)))
        bc.parse_spec(xry)
        # Over only with the body: the expanded depth. Over at the call already: before expanding.
        for k, depth in ((LIMIT - 3, LIMIT + 1), (5000, 5002)):
            with self.subTest(k=k):
                with self.assertRaises(bc.XryLimitError) as cm:
                    dd.parse_declarative_spec(schema, dsfl_macro(k), source_name="m.dsl")
                self.assertEqual(str(cm.exception), f"m.dsl:9: {depth_message(depth)}")

    def test_lowering_keeps_same_operator_chains_flat(self):
        schema = _schema("config_policy")
        for expr, want in DSFL_EMIT:
            with self.subTest(expr=expr):
                xry = dd.emit_xry(dd.parse_declarative_spec(schema, _DSFL_HEAD + expr + _DSFL_TAIL))
                self.assertEqual([ln for ln in xry.splitlines() if ln.startswith("rule ")], [want])
                bc.parse_spec(xry)


class MetaMutantDepthTest(unittest.TestCase):
    """Codex review of 9abbc71: the sign of a number does not count, so the boundary mutant
    `n >= -1` of a depth-100 `n >= 0` stays at depth 100."""

    EXPR = "(" * (LIMIT - 1) + "n >= 0" + ")" * (LIMIT - 1)

    def test_boundary_mutant_parses(self):
        muts = [m for _, m in mutator.strengthen_int_comparisons(self.EXPR, {"n": (-1, 0, 1)}, is_invariant=False)]
        self.assertIn("(" * (LIMIT - 1) + "n >= -1" + ")" * (LIMIT - 1), muts)
        for m in muts:
            with self.subTest(m=m[LIMIT - 2:LIMIT + 8]):
                bc.parse_spec("mode bmc\nsteps 1\nint n -1..1\ninit n == -1\ntrans unchanged(n)\nforbid " + m + "\n")


@requires_cadical
@requires_kernel
class DsflDepthCliParityTest(DepthCliParityTest):
    """`check --domain` on DSFL specs and `meta --check-properties` on the boundary mutant: the
    three CLIs agree (stdout, stderr, exit code; kernel-check timings masked)."""

    def three_way(self, args: list[str]) -> tuple[int, str, str]:
        import re

        def norm(r) -> tuple[int, str, str]:
            mask = lambda t: re.sub(r"kernel-checked in [0-9.]+s", "kernel-checked in Xs", t)  # noqa: E731
            return r.returncode, mask(r.stdout), mask(r.stderr)

        got = norm(_run_rs(_find_native_xiryu(), args))
        for backend in ("rust", "python"):
            self.assertEqual(got, norm(_run_py_backend(args, backend)), f"native vs xiryu.py ({backend} forge) for {args!r}")
        return got

    test_check_both_sides_of_the_limit = None
    test_issue_inputs = None
    test_refine_structure_and_trace = None

    def test_dsfl_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            for name, domain, text, line, depth in (
                ("sum_60000", "config_policy", dsfl_sum(60_000), 4, 60_001),
                ("sum_100", "config_policy", dsfl_sum(LIMIT), 4, LIMIT + 1),
                ("macro_97", "db_migration", dsfl_macro(LIMIT - 3), 9, LIMIT + 1),
            ):
                with self.subTest(name=name):
                    got = self.three_way(["check", "--domain", domain, self.write(td, f"{name}.dsl", text)])
                    self.assertEqual(got, (2, "", f"[xiryu] SPEC ERROR: {name}.dsl:{line}: {depth_message(depth)}\n"))
            for name, domain, text, rc in (
                ("sum_99", "config_policy", dsfl_sum(LIMIT - 1), 1),
                ("macro_96", "db_migration", dsfl_macro(LIMIT - 4), 0),
            ):
                with self.subTest(name=name):
                    got = self.three_way(["check", "--domain", domain, self.write(td, f"{name}.dsl", text)])
                    self.assertEqual(got[0], rc, got)
                    self.assertNotIn("ERROR", got[1] + got[2])

    def test_meta_boundary_mutant(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.write(
                Path(tmp), "m.xry",
                "mode bmc\nsteps 1\nint n -1..1\ninit n == -1\ntrans unchanged(n)\nforbid " + MetaMutantDepthTest.EXPR + "\n",
            )
            rc, out, err = self.three_way(["meta", "--check-properties", spec])
            self.assertEqual(rc, 0, out + err)
            self.assertIn("[meta] PASS (property non-trivial)", out + err)
            self.assertNotIn("UNDECIDED", out + err)

