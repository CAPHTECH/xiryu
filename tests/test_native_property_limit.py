"""Issue #136: the memory limits of the native frontend, driving the native `xiryu` binary.

Two layers. The parse-time limits of xiryu-forge-rs/src/xry_parser.rs give early, precise SPEC ERRORs: the clause
limit for one property (`MAX_PROPERTY_CLAUSES`), the node budget of one specification (`MAX_SPEC_NODES`), and the
transition estimate (#128) checked as each rule and `trans` is parsed. Behind them, the process-wide memory cap
(xiryu-forge-rs/src/mem_cap.rs, `XIRYU_MAX_MEMORY_MB`) ends any other oversized run with exit 2 and
`[xiryu] ERROR: memory limit of N MiB exceeded; no verdict` instead of an abort (exit 134).

Every run sets the cap through the environment (no RLIMIT), so the tests behave the same on Linux, macOS and
Windows, and none is skipped.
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
# The cap for the parse-time limit tests (their specs stop at a SPEC ERROR far below it) and the low cap of the
# memory-cap tests.
SPEC_CAP_MB = 1024
LOW_CAP_MB = 512
OVER_CAP = f"[xiryu] ERROR: memory limit of {LOW_CAP_MB} MiB exceeded; no verdict"


def run_native(args: list[str], cwd: Path, cap_mb: int | None = SPEC_CAP_MB) -> subprocess.CompletedProcess[str]:
    """`cap_mb=None` runs with the default cap (the variable unset)."""
    env = dict(os.environ)
    env.pop("XIRYU_MAX_MEMORY_MB", None)
    if cap_mb is not None:
        env["XIRYU_MAX_MEMORY_MB"] = str(cap_mb)
    return subprocess.run(
        [str(find_native_xiryu()), *args], cwd=str(cwd), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=600,
    )


def spec(keys: int, top: int, line: str) -> str:
    return f"mode bmc\nsteps 1\nmap m : 1..{keys} -> 0..{top}\nint n 0..{top}\n{line}\n"


def run_in(args: list[str], files: dict[str, str], cap_mb: int | None = SPEC_CAP_MB) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as td:
        for name, text in files.items():
            (Path(td) / name).write_text(text, encoding="utf-8")
        return run_native(args, Path(td), cap_mb)


class NativePropertyLimitTest(unittest.TestCase):
    def check(self, args: list[str], files: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return run_in(args, files)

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



EXPR = "count(k in m: m[k] == n) >= 7"  # 3,991,417 clauses over 14 keys of 0..54: just under the property limit
SMALL_DESIGN = "mode bmc\nsteps 1\nmap m : 1..14 -> 0..54\nint n 0..54\naction a: true => true\nforbid false\n"


class NativeMemoryCapTest(unittest.TestCase):
    """Codex final review of cbb3088: specs whose every formula fits the parse-time limits, and specs without maps,
    still exhausted memory (exit 134 under 2 GiB). Under the cap each ends with exit 2: the memory-limit line, or a
    SPEC ERROR when one comes first, and never a verdict."""

    def assert_stopped(self, r: subprocess.CompletedProcess[str]) -> None:
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 2, out[-2000:])
        self.assertTrue(OVER_CAP in r.stderr or "[xiryu] SPEC ERROR:" in out, out[-2000:])
        self.assertNotIn("Result:", r.stdout)
        self.assertNotIn("VERIFIED", r.stdout)
        self.assertNotIn("VIOLATION", r.stdout)

    def capped(self, args: list[str], files: dict[str, str]) -> subprocess.CompletedProcess[str]:
        r = run_in(args, files, LOW_CAP_MB)
        self.assert_stopped(r)
        return r

    def test_aggregate_expansion_of_properties(self):
        # Finding 1: twelve properties, each under the 4M-clause estimate, expanded together; also through `meta`
        # and `structure`.
        text = "mode bmc\nsteps 1\nmap m : 1..14 -> 0..54\nint n 0..54\n" + f"forbid {EXPR}\n" * 12
        for args in (["check", "s.xry"], ["meta", "s.xry"]):
            with self.subTest(args=args[0]):
                self.assertIn(OVER_CAP, self.capped(args, {"s.xry": text}).stderr)
        design = text.replace("int n 0..54\n", "int n 0..54\naction a: true => true\n")
        r = self.capped(["structure", "s.xry", "--checks", "none", "--terminal", "missing"], {"s.xry": design})
        self.assertIn(OVER_CAP, r.stderr)

    def test_cnf_of_several_inits(self):
        # Finding 2: eight `init` lines of 3,991,417 clauses each, emitted into one CNF.
        text = "mode bmc\nsteps 1\nmap m : 1..14 -> 0..54\nint n 0..54\n" + f"init {EXPR}\n" * 8 + "forbid false\n"
        self.assertIn(OVER_CAP, self.capped(["check", "s.xry"], {"s.xry": text}).stderr)

    def test_repeated_structure_and_refine_expressions(self):
        # Finding 3: twelve `--terminal` expressions, twelve mapping right sides, twelve `refine --terminal`.
        self.capped(["structure", "d.xry", "--checks", "none", *["--terminal", EXPR] * 12], {"d.xry": SMALL_DESIGN})
        req = lambda n: ("mode bmc\nsteps 1\n" + "".join(f"var f{i}\n" for i in range(n))
                         + "action a: true => true\nforbid false\n")
        mapping = "".join(f"f{i} := {EXPR}\n" for i in range(12)) + "bad := missing\n"
        self.capped(["refine", "d.xry", "q.xry", "map.txt"], {"d.xry": SMALL_DESIGN, "q.xry": req(12), "map.txt": mapping})
        files = {"d.xry": SMALL_DESIGN, "q.xry": req(1), "map.txt": "f0 := n == 0\n"}
        self.capped(["refine", "d.xry", "q.xry", "map.txt", "--check-enabledness", *["--terminal", EXPR] * 12], files)

    def test_one_hot_and_frames_without_maps(self):
        # Finding 4: 35 integers of 1,024 values (18 million one-hot clauses); 4,200 booleans framed by 1,900 actions.
        ints = "mode bmc\nsteps 1\n" + "".join(f"int n{i} 0..1023\n" for i in range(35))
        self.capped(["check", "s.xry"], {"s.xry": ints + "forbid missing\n"})
        self.capped(["check", "s.xry"], {"s.xry": ints + "forbid false\n"})
        frames = ("mode ltl\nsteps 1\n" + "".join(f"var x{i}\n" for i in range(4200))
                  + "".join(f"action a{i}: true => true\n" for i in range(1900)) + "weak_fair nonexistent\neventually true\n")
        self.capped(["check", "s.xry"], {"s.xry": frames})

    def test_many_map_declarations_and_defaults(self):
        # Finding 5: 3,400 maps of 1,024 cells; 3,000 sets of 1,024 cells with a default.
        maps = "mode bmc\nsteps 1\n" + "".join(f"map m{i}:1..1024 -> 0..30\n" for i in range(3400)) + "forbid false\n"
        self.capped(["check", "s.xry"], {"s.xry": maps})
        sets = "mode bmc\nsteps 1\n" + "".join(f"set s{i}:1..1024={{}}\n" for i in range(3000)) + "forbid missing\n"
        self.capped(["check", "s.xry"], {"s.xry": sets})

    def test_earlier_reviews_under_the_low_cap(self):
        # Codex reviews of eec40df and 57e66da: stopped by the parse-time limits before the cap.
        unchanged = " and ".join(["unchanged(m)"] * 640)
        eqs = " and ".join(["n == p"] * 40_000)
        texts = [
            f"mode bmc\nsteps 1\nmap m : 1..1024 -> 0..21\ntrans count(i in m: {unchanged}) >= 0\nforbid false\n",
            f"mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\nforbid exists(i in s: {eqs})\n",
            "mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n"
            + "rule forall(i in s: forall(j in t: n == p))\n" * 24 + "set t : 1..24\nforbid false\n",
            "mode bmc\nsteps 1\nset s : 1..160\nset t : 1..12\nint n 0..415\nint p 0..415\n"
            + "forbid count(i in s: count(j in t: n == p) >= 6) >= 0\n" * 3,
            "mode bmc\nsteps 1\nmap m : 1..18 -> 0..159\nint n 0..159\nforbid count(k in m: m[k] == n) >= 9\n",
        ]
        for i, text in enumerate(texts):
            with self.subTest(case=i):
                self.capped(["check", "s.xry"], {"s.xry": text})

    def test_python_bridge_reports_a_capped_worker(self):
        # `xiryu.py check` hands the compiled spec to a `xiryu-forge serve` worker; a worker over the cap ends with
        # exit 2 mid-request, which the bridge reports as an ERROR (exit 2), never a verdict.
        text = "mode bmc\nsteps 1\nint n 0..299\nint p 0..299\n" + "forbid n == p and p == n\n" * 3
        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "s.xry").write_text(text, encoding="utf-8")
            env = dict(os.environ, XIRYU_REQUIRE_RUST_FORGE="1", XIRYU_MAX_MEMORY_MB="32")
            env.pop("XIRYU_NO_RUST_FORGE", None)
            r = subprocess.run([sys.executable, str(repo / "xiryu.py"), "check", "s.xry"], cwd=td, env=env,
                               capture_output=True, text=True, encoding="utf-8", timeout=600)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("[xiryu] ERROR: xiryu-forge exited with unexpected code 2: persistent worker EOF (exit 2: over "
                      "the native memory limit XIRYU_MAX_MEMORY_MB", r.stderr)
        self.assertNotIn("Result:", r.stdout)

    def test_default_cap_fits_the_largest_property(self):
        # The default cap (4096 MiB) does not trip on the largest accepted property (3,991,417 clauses), and an
        # invalid cap is an ERROR.
        r = run_in(["check", "s.xry"], {"s.xry": spec(14, 54, f"forbid {EXPR}")}, None)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", r.stdout)
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, XIRYU_MAX_MEMORY_MB="lots")
            r = subprocess.run([str(find_native_xiryu()), "--version"], cwd=td, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("[xiryu] ERROR: XIRYU_MAX_MEMORY_MB must be a whole number of MiB", r.stderr)


if __name__ == "__main__":
    unittest.main()
