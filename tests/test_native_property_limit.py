"""Issue #136: the clause limit for one property (`MAX_PROPERTY_CLAUSES` in xiryu-forge-rs/src/xry_parser.rs),
driving the native `xiryu` binary.

Quantified properties outside the transition estimate (`init`, `forbid`, `invariant`, `eventually`, fairness, and
the expressions of `structure` and `refine` options) used to be expanded without a bound: the report's `forbid`
aborted the native binary (exit 134) under a 2 GiB address-space limit. Over the limit is now a SPEC ERROR (exit
2) before anything is expanded. On Linux every run is limited to 2 GiB of address space, so a regression fails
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
NODES = ("build more than 4000000 expression nodes (copies that a `count` folds away included), the limit for one "
         "formula")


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
                self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": text}),
                                       "s.xry:6: Quantifier copies in `forbid`", NODES)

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
