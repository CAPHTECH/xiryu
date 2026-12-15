"""Issue #136: the size limits of the native frontend (xiryu-forge-rs/src/xry_parser.rs), driving the native
`xiryu` binary: the clause limit for one property (`MAX_PROPERTY_CLAUSES`), the node budget of one specification
(`MAX_SPEC_NODES`), and the transition estimate (#128) checked as each rule and `trans` is parsed.

Quantified properties outside the transition estimate (`init`, `forbid`, `invariant`, `eventually`, fairness, and
the expressions of `structure` and `refine` options) used to be expanded without a bound: the report's `forbid`
aborted the native binary (exit 134) under a 2 GiB address-space limit. Over a limit is now a SPEC ERROR (exit
2) before memory fills. On Linux every run is limited to 2 GiB of address space, so a regression fails
fast; macOS does not enforce RLIMIT_AS and Windows has no preexec_fn, so there the same runs are unlimited (the
cases still run; none is skipped).
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_cli_coverage import find_native_xiryu

LIMIT = "needs more than 4000000 CNF clauses with every quantifier expanded, the limit for one property"
NODES = ("takes the expressions over 8000000 expression nodes (formulas before it included; quantifier copies, "
         "`count` terms and lowered comparisons counted as built), the limit for one specification")
ESTIMATE = ("the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted before "
            "stopping: S=249502 value exclusivity, F=0 frames, A=0 action exclusivity, B=499 guards/effects/trans/rules)")


def _limit_address_space() -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))


def run_native(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(find_native_xiryu()), *args], cwd=str(cwd), env=dict(os.environ), capture_output=True, text=True,
        encoding="utf-8", timeout=300,
        preexec_fn=_limit_address_space if sys.platform.startswith("linux") else None,
    )


def spec(keys: int, top: int, line: str) -> str:
    return f"mode bmc\nsteps 1\nmap m : 1..{keys} -> 0..{top}\nint n 0..{top}\n{line}\n"


class NativePropertyLimitTest(unittest.TestCase):
    def check(self, args: list[str], files: dict[str, str]) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as td:
            for name, text in files.items():
                (Path(td) / name).write_text(text, encoding="utf-8")
            return run_native(args, Path(td))

    def assert_spec_error(self, r: subprocess.CompletedProcess[str], where: str, limit: str = LIMIT) -> None:
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"[xiryu] SPEC ERROR: {where} {limit}", r.stdout + r.stderr)

    def test_quantifier_copies_are_bounded_as_they_are_built(self):
        # Codex review of eec40df: 4,096 nested copies of lowered `int` equalities (500 implications each) used to
        # be built before the property estimate ran (an abort under 2 GiB), also when `>= 0` folds them away.
        for eqs, threshold in ((4, 1), (8, 0)):
            eq = " and ".join(["n == p"] * eqs)
            text = (f"mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n"
                    f"forbid count(i in s: forall(j in s: {eq})) >= {threshold}\n")
            with self.subTest(eqs=eqs, threshold=threshold):
                self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": text}), "s.xry:6: `forbid`", NODES)

    def test_one_lowering_stops_part_way(self):
        # Codex re-review of 57e66da, finding 1: the first quantifier copy alone builds 14,417,920 implications
        # (`unchanged(m)` is 22,528 of them); it used to abort before it was counted.
        unchanged = " and ".join(["unchanged(m)"] * 640)
        trans = f"mode bmc\nsteps 1\nmap m : 1..1024 -> 0..21\ntrans count(i in m: {unchanged}) >= 0\nforbid false\n"
        eqs = " and ".join(["n == p"] * 40_000)
        cases = [
            (trans, "s.xry:4: `trans`"),
            (trans.replace("trans count", "action a: true => count"), "s.xry:4: `action a effect`"),
            (f"mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\nforbid exists(i in s: {eqs})\n",
             "s.xry:6: `forbid`"),
        ]
        for text, where in cases:
            with self.subTest(where=where):
                self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": text}), where, NODES)

    def test_rules_and_trans_are_estimated_as_parsed(self):
        # Codex re-review of 57e66da, finding 2: 24 formulas, each one over the transition estimate on its own, used
        # to be kept until all were parsed (an abort). The first one now stops the parse.
        for kw in ("rule", "trans"):
            text = ("mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n"
                    + f"{kw} forall(i in s: forall(j in t: n == p))\n" * 24 + "set t : 1..24\nforbid false\n")
            with self.subTest(kw=kw):
                r = self.check(["check", "s.xry"], {"s.xry": text})
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(f"[xiryu] SPEC ERROR: {ESTIMATE}", r.stdout + r.stderr)

    def test_count_terms_are_in_the_node_budget(self):
        # Codex re-review of 57e66da, finding 3: the terms of a nested `count` and their references to the shared
        # copies are charged. One formula is 3,435,201 nodes (checked: `forbid true`, a violation at step 0); the
        # budget is for the whole spec, so the third one is over it.
        line = "forbid count(i in s: count(j in t: n == p) >= 6) >= 0\n"
        head = "mode bmc\nsteps 1\nset s : 1..160\nset t : 1..12\nint n 0..415\nint p 0..415\n"
        r = self.check(["check", "s.xry"], {"s.xry": head + line})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", r.stdout)
        self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": head + line * 3}), "s.xry:9: `forbid`", NODES)

    def test_issue_report_is_a_spec_error(self):
        report = spec(18, 159, "forbid count(k in m: m[k] == n) >= 9")
        self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": report}), "s.xry:5: `forbid`")

    def test_both_sides_of_the_limit(self):
        # 14 keys of 0..54: 3,991,417 clauses, checked (a violation at step 0); 0..55: 4,063,489, rejected.
        line = "forbid count(k in m: m[k] == n) >= 7"
        r = self.check(["check", "s.xry"], {"s.xry": spec(14, 54, line)})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", r.stdout)
        self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": spec(14, 55, line)}), "s.xry:5: `forbid`")

    def test_structure_and_refine_expressions(self):
        big = "count(k in m: m[k] == n) >= 9"
        design = spec(18, 159, "action a: true => next.n == n\nforbid false")
        r = self.check(["structure", "d.xry", "--checks", "none", "--terminal", big], {"d.xry": design})
        self.assert_spec_error(r, "line 1: `--terminal`")
        r = self.check(["structure", "d.xry", "--checks", "none", "--monotone", big], {"d.xry": design})
        self.assert_spec_error(r, "line 1: `--monotone`")
        # `+` / `-` makes `--monotone` prefer the integer reading's error, but not over the size limit.
        r = self.check(["structure", "d.xry", "--checks", "none", "--monotone", big.replace("== n", "== n + 0")],
                       {"d.xry": design})
        self.assert_spec_error(r, "line 1: `--monotone`")
        files = {"d.xry": design, "q.xry": "mode bmc\nsteps 1\nvar flag\naction b: true => next.flag == flag\n"
                 "forbid false\n", "map.txt": f"flag := {big}\n"}
        self.assert_spec_error(self.check(["refine", "d.xry", "q.xry", "map.txt"], files), "map.txt:1: `mapping`")
        files["map.txt"] = "flag := n == 0\n"
        r = self.check(["refine", "d.xry", "q.xry", "map.txt", "--check-enabledness", "--terminal", big], files)
        self.assert_spec_error(r, "line 1: `--terminal`")


if __name__ == "__main__":
    unittest.main()
