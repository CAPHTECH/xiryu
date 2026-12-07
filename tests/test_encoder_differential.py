"""Encoder tests & CaDiCaL-free differential verification against `reference.py`.

Uses a pure-Python CDCL SAT solver (stdlib only) to solve CNFs emitted by
`xiryu-forge/bmc_compiler.py`, validate decoded traces, and cross-check every
verdict against the explicit-state reference oracle `tests/differential/reference.py`.
"""
from __future__ import annotations

import contextlib
import io
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO / "xiryu-forge"))
sys.path.insert(0, str(REPO / "tests/differential"))

import bmc_compiler as bc  # noqa: E402
import calibrate  # noqa: E402
import gen  # noqa: E402
import harness  # noqa: E402
import reference as ref  # noqa: E402
import targeted  # noqa: E402
from helpers import EXAMPLES, run_cli  # noqa: E402


def solve_cnf(num_vars: int, clauses: list[list[int]]) -> dict[int, bool] | None:
    """Pure-Python 1UIP CDCL SAT solver (stdlib only) for differential testing."""
    norm = [list(dict.fromkeys(c)) for c in clauses]
    for c in norm:
        if not c:
            return None
    if num_vars == 0:
        return {}

    level = [0] * (num_vars + 1)
    val = [0] * (num_vars + 1)
    reason: list[int | None] = [None] * (num_vars + 1)
    trail: list[int] = []
    trail_lim: list[int] = []
    watches: dict[int, list[int]] = {l: [] for v in range(1, num_vars + 1) for l in (v, -v)}

    for ci, c in enumerate(norm):
        if len(c) == 1:
            lit = c[0]
            v = abs(lit)
            sign = 1 if lit > 0 else -1
            if val[v] == -sign:
                return None
            if val[v] == 0:
                val[v] = sign
                level[v] = 0
                reason[v] = None
                trail.append(lit)
        else:
            watches[c[0]].append(ci)
            watches[c[1]].append(ci)

    act = [0.0] * (num_vars + 1)
    bump = 1.0
    qhead = 0

    def lit_val(l: int) -> int:
        return val[abs(l)] * (1 if l > 0 else -1)

    def propagate() -> int | None:
        nonlocal qhead
        while qhead < len(trail):
            p = trail[qhead]
            qhead += 1
            wlist = watches[-p]
            i = 0
            while i < len(wlist):
                ci = wlist[i]
                c = norm[ci]
                if c[0] == -p:
                    c[0], c[1] = c[1], c[0]
                if lit_val(c[0]) == 1:
                    i += 1
                    continue
                found = False
                for j in range(2, len(c)):
                    if lit_val(c[j]) != -1:
                        c[1], c[j] = c[j], c[1]
                        watches[c[1]].append(ci)
                        wlist[i] = wlist[-1]
                        wlist.pop()
                        found = True
                        break
                if found:
                    continue
                if lit_val(c[0]) == -1:
                    return ci
                lit = c[0]
                v = abs(lit)
                val[v] = 1 if lit > 0 else -1
                level[v] = len(trail_lim)
                reason[v] = ci
                trail.append(lit)
                i += 1
        return None

    def analyze(confl: int) -> tuple[list[int], int]:
        nonlocal bump
        learnt = [0]
        seen: set[int] = set()
        c = norm[confl]
        counter = 0
        idx = len(trail) - 1
        cur_lv = len(trail_lim)
        p = None
        while True:
            for q in c:
                if q == p:
                    continue
                qv = abs(q)
                if qv not in seen and level[qv] > 0:
                    seen.add(qv)
                    act[qv] += bump
                    if level[qv] == cur_lv:
                        counter += 1
                    else:
                        learnt.append(q)
            while True:
                p = trail[idx]
                idx -= 1
                if abs(p) in seen:
                    break
            counter -= 1
            if counter <= 0:
                learnt[0] = -p
                break
            c = norm[reason[abs(p)]]  # type: ignore[index]
        bump *= 1.05
        if bump > 1e100:
            for k in range(len(act)):
                act[k] *= 1e-100
            bump *= 1e-100
        bt = 0
        for q in learnt[1:]:
            if level[abs(q)] > bt:
                bt = level[abs(q)]
        if len(learnt) > 1:
            for j in range(1, len(learnt)):
                if level[abs(learnt[j])] == bt:
                    learnt[1], learnt[j] = learnt[j], learnt[1]
                    break
        return learnt, bt

    def backtrack(bt: int) -> None:
        nonlocal qhead
        while len(trail_lim) > bt:
            lim = trail_lim.pop()
            while len(trail) > lim:
                v = abs(trail.pop())
                val[v] = 0
                reason[v] = None
        qhead = len(trail)

    while True:
        confl = propagate()
        if confl is not None:
            if not trail_lim:
                return None
            learnt, bt = analyze(confl)
            backtrack(bt)
            if len(learnt) == 1:
                lit = learnt[0]
                v = abs(lit)
                val[v] = 1 if lit > 0 else -1
                level[v] = 0
                reason[v] = None
                trail.append(lit)
            else:
                ci = len(norm)
                norm.append(learnt)
                watches[learnt[0]].append(ci)
                watches[learnt[1]].append(ci)
                lit = learnt[0]
                v = abs(lit)
                val[v] = 1 if lit > 0 else -1
                level[v] = len(trail_lim)
                reason[v] = ci
                trail.append(lit)
        else:
            best_v = 0
            best_a = -1.0
            for v in range(1, num_vars + 1):
                if val[v] == 0 and act[v] > best_a:
                    best_a = act[v]
                    best_v = v
            if best_v == 0:
                return {v: val[v] == 1 for v in range(1, num_vars + 1)}
            trail_lim.append(len(trail))
            val[best_v] = -1
            level[best_v] = len(trail_lim)
            reason[best_v] = None
            trail.append(-best_v)


def run_compiler_with_python_sat(
    text: str,
    compiler_mod=bc,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> tuple[str, str, list | None, int | None]:
    """Run parse + sanity + fair_run (ltl modes) + iter_phases, in the order of
    runner.verify_text, using `solve_cnf` instead of CaDiCaL."""
    spec = compiler_mod.parse_spec(text, base_dir=base_dir, source_name=source_name)
    scnf = compiler_mod.sanity_cnf(spec)
    if solve_cnf(scnf.num_vars, scnf.clauses) is None:
        return "VACUOUS", "sanity", None, None
    if spec.mode in ("ltl", "ltl_complete"):
        fcnf = compiler_mod.fair_run_cnf(spec)
        if solve_cnf(fcnf.num_vars, fcnf.clauses) is None:
            return "VACUOUS", "fair_run", None, None

    for phase, cnf in compiler_mod.iter_phases(spec):
        assignment = solve_cnf(cnf.num_vars, cnf.clauses)
        if assignment is None:
            continue
        for clause in cnf.clauses:
            assert any(assignment[abs(l)] == (l > 0) for l in clause), "solver model falsifies clause"
        trace = [cnf.decode_state(assignment, t) for t in range(cnf.steps + 1)]
        starts = [l for l, lv in cnf.loop_vars.items() if assignment[lv]]
        loop_start = starts[0] if starts else None
        if phase in ("inductive_step", "ltl_completeness"):
            return "INCONCLUSIVE", phase, trace, loop_start
        return "VIOLATION", phase, trace, loop_start

    return "VERIFIED", "", None, None


def assert_matches_reference(
    tc: unittest.TestCase,
    text: str,
    compiler_mod=bc,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> str:
    rspec = ref.parse_spec(text, base_dir=base_dir, source_name=source_name)
    rv = ref.verdicts(rspec)
    status, phase, trace, loop_start = run_compiler_with_python_sat(
        text, compiler_mod, base_dir=base_dir, source_name=source_name
    )

    if rv["vacuous"]:
        tc.assertEqual((status, phase), ("VACUOUS", "sanity"), f"ref vacuous but got {status} for:\n{text}")
        return status
    if rspec.mode in ("ltl", "ltl_complete") and not rv["fair_run"]:
        tc.assertEqual((status, phase), ("VACUOUS", "fair_run"), f"ref has no fair run but got {status} for:\n{text}")
        return status
    tc.assertNotEqual(status, "VACUOUS", f"spurious VACUOUS ({phase}) for:\n{text}")

    if status in ("VIOLATION", "INCONCLUSIVE"):
        ok, why = ref.validate_trace(rspec, phase, trace, loop_start, rv)
        tc.assertTrue(ok, f"invalid trace ({phase}): {why}\n{text}")

    if rspec.mode == "bmc":
        tc.assertEqual(status == "VIOLATION", rv["bmc_prefix"], f"BMC mismatch: {status} vs {rv}")
    elif rspec.mode == "induction":
        if status == "VERIFIED":
            tc.assertFalse(rv["exact"])
            tc.assertFalse(rv[f"step_fail_k{rspec.steps + 1}"])
        elif status == "VIOLATION":
            tc.assertEqual(phase, "base_case")
            tc.assertTrue(rv["bmc_prefix"])
        else:
            tc.assertEqual(status, "INCONCLUSIVE")
            tc.assertEqual(phase, "inductive_step")
            tc.assertFalse(rv["bmc_prefix"])
            tc.assertTrue(rv[f"step_fail_k{rspec.steps + 1}"])
    elif rspec.mode == "ltl":
        if status == "VIOLATION":
            tc.assertTrue(rv["exact"] and rv["bounded_eq"])
        else:
            tc.assertEqual(status, "VERIFIED")
            tc.assertFalse(rv["bounded_eq"])
    else:  # ltl_complete
        if status == "VIOLATION":
            tc.assertTrue(rv["exact"] and rv["bounded_eq"])
        elif status == "INCONCLUSIVE":
            tc.assertEqual(phase, "ltl_completeness")
            tc.assertFalse(rv["bounded_eq"])
        else:
            tc.assertEqual(status, "VERIFIED")
            tc.assertFalse(rv["bounded_eq"])
            tc.assertFalse(rv["exact"])
    return status


class SpecErrorLineNumberTest(unittest.TestCase):
    CASES = [
        ("# comment\nmode BOGUS\nvar a\nforbid a\n", 2, "Unknown mode"),
        ("mode bmc\nsteps -3\nvar a\nforbid a\n", 2, "`steps` needs"),
        ("mode ltl\nsteps 0\nvar a\neventually a\n", 2, "steps >= 1"),
        ("mode bmc\nvar 123bad\nforbid a\n", 2, "Invalid name"),
        ("mode bmc\nvar a\nvar a\nforbid a\n", 3, "already declared"),
        ("mode bmc\nenum e = x | x\nforbid e==x\n", 2, "duplicate value"),
        ("mode bmc\nint n 3..1\nforbid n==1\n", 2, "lo <= hi"),
        ("mode bmc\nvar a\nbogus_dir a\nforbid a\n", 3, "Unsupported syntax"),
        ("mode bmc\nvar a\nrule b\nforbid a\n", 3, "Undeclared variable 'b'"),
        ("mode bmc\nenum e = p | q\nrule e==z\nforbid e==p\n", 3, "not a declared value"),
        ("mode bmc\nvar a\ninit next.a\nforbid a\n", 3, "only allowed in `trans`"),
        ("mode bmc\nvar a\ninit unchanged(a)\nforbid a\n", 3, "only allowed in `trans`"),
        ("mode bmc\nvar a\naction step: a -> next.a\nforbid a\n", 3, "use `=>`"),
        ("mode bmc\nvar a\naction a: true => next.a\nforbid a\n", 3, "collides with a declared variable"),
        ("mode bmc\nvar a\nfair a\nforbid a\n", 3, "requires `mode ltl`"),
        ("mode ltl\nsteps 2\nvar a\nforbid a\neventually a\n", 4, "safety property"),
        ("mode bmc\nint n 0..2\nrule 5 == n # trailing comment\nforbid n == 0\n", 3, "not a declared value"),
        ("mode bmc\nsteps 1\nvar a\ntrans unchanged()\nforbid a\n", 4, "requires at least one variable"),
    ]

    def test_parse_spec_reports_exact_line_numbers(self):
        for text, line_no, fragment in self.CASES:
            with self.subTest(line=line_no, fragment=fragment):
                with self.assertRaises(bc.XrySpecError) as cm:
                    bc.parse_spec(text)
                msg = str(cm.exception)
                self.assertTrue(msg.startswith(f"line {line_no}: "), msg)
                self.assertIn(fragment, msg)

    def test_cli_check_prints_line_numbers_in_spec_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.xry"
            p.write_text("# header\nvar a\naction step: a -> next.a\nforbid a\n")
            proc = run_cli("check", str(p))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("[xiryu] SPEC ERROR: bad.xry:3:", proc.stderr)
            self.assertIn("use `=>`", proc.stderr)


class DslFeaturesTest(unittest.TestCase):
    def test_general_expressions_and_precedence(self):
        # Right-hand `and`, parentheses, `<->`, `not (a or b)`, `true`/`false`, precedence `not > and > or > -> > <->`
        spec = """mode bmc
steps 2
var a
var b
var c
init not (a or b) and not c
trans (a or not a) -> (next.a and next.b)
trans true -> (next.c <-> next.a)
forbid a and (not b or not c)
"""
        self.assertEqual(assert_matches_reference(self, spec), "VERIFIED")

        # Precedence check: `a or b and c` parses as `a or (b and c)`, so with a=True, b=False, c=False it holds.
        prec_spec = """mode bmc
steps 0
var a
var b
var c
init a and not b and not c
rule a or b and c
forbid not a
"""
        self.assertEqual(assert_matches_reference(self, prec_spec), "VERIFIED")

    def test_unchanged_and_action_automatic_frames(self):
        # Without manual frame lines, `x` and `mode_st` stay unchanged when `bump` fires.
        spec = """mode induction
steps 1
var x
enum st = idle | busy
int cnt 0..2
init not x and st==idle and cnt==0
action bump: cnt==0 => next.cnt==1
action stay: true => unchanged(x, st, cnt)
forbid x or st!=idle or cnt==2
"""
        self.assertEqual(assert_matches_reference(self, spec), "VERIFIED")

        # If `bump` modifies `cnt` and `x` is untouched, `x` stays False even across arbitrary transitions.
        # Modifying `next.x` in a second action should be caught when `forbid x` fails.
        buggy = spec.replace(
            "action stay: true => unchanged(x, st, cnt)",
            "action flip_x: st==idle => next.x",
        )
        self.assertEqual(assert_matches_reference(self, buggy), "VIOLATION")

    def test_weak_vs_strong_fairness_and_ltl_complete(self):
        # Classic difference between weak_fair and strong_fair:
        # Process alternates `req` (toggling `r`) while `grant` is enabled only when `r` holds.
        # Under `weak_fair grant`, `r` is not continuously enabled so `grant` may starve -> VIOLATION.
        # Under `strong_fair grant`, `r` holds infinitely often so `grant` must eventually run -> VERIFIED (ltl_complete)!
        base = """mode ltl_complete
steps 4
var r
var g
init not r and not g
action req_on:  not r and not g => next.r
action req_off: r and not g => not next.r
action grant:   r and not g => next.g
action done:    g => true
{FAIR}
eventually g
"""
        weak_spec = base.format(FAIR="weak_fair grant")
        self.assertEqual(assert_matches_reference(self, weak_spec), "VIOLATION")

        strong_spec = base.format(FAIR="strong_fair grant")
        self.assertEqual(assert_matches_reference(self, strong_spec), "VERIFIED")

        # Too small a bound in `ltl_complete` -> INCONCLUSIVE (simple product path exists).
        # At steps 1 and 2 no fair lasso exists at all (the only fair loop, `done` at g, is
        # reached after 2 transitions), so the fair-run check reports VACUOUS there.
        too_small = strong_spec.replace("steps 4", "steps 3")
        self.assertEqual(assert_matches_reference(self, too_small), "INCONCLUSIVE")
        no_fair_run = strong_spec.replace("steps 4", "steps 2")
        self.assertEqual(assert_matches_reference(self, no_fair_run), "VACUOUS")
        self.assertEqual(run_compiler_with_python_sat(no_fair_run)[:2], ("VACUOUS", "fair_run"))

        # Removing strong_fair from `done` isn't needed; removing all fairness -> VIOLATION
        unfair = base.format(FAIR="")
        self.assertEqual(assert_matches_reference(self, unfair), "VIOLATION")

    def test_fair_true_and_false_repro(self):
        repro = "mode ltl\nsteps 1\nvar a\ninit a\ntrans a -> next.a\nfair true\neventually not a\n"
        self.assertEqual(assert_matches_reference(self, repro), "VIOLATION")
        vac = "mode ltl\nsteps 1\nvar a\ninit a\ntrans a -> next.a\nfair false\neventually not a\n"
        self.assertEqual(assert_matches_reference(self, vac), "VACUOUS")

    def test_integer_arithmetic_and_comparisons(self):
        retry_ok = """mode induction
steps 1
int fails 0..3
enum st = ready | locked
init fails==0 and st==ready
rule st==locked <-> fails == 3
action retry: st==ready and fails < 2 => next.fails == fails + 1 and next.st==ready
action lockout: st==ready and fails == 2 => next.fails == fails + 1 and next.st==locked
action stay_locked: st==locked => true
forbid st==locked and fails < 3
forbid st==ready and fails >= 3
"""
        self.assertEqual(assert_matches_reference(self, retry_ok), "VERIFIED")

        cnt_down = """mode bmc
steps 3
int x -1..2
int y 0..3
init x == 2 and y == 0
action step: x > -1 => next.x == x - 1 and next.y == y + 1
action stay: x == -1 => true
forbid x + y != 2
"""
        self.assertEqual(assert_matches_reference(self, cnt_down), "VERIFIED")

        cnt_viol = cnt_down.replace("forbid x + y != 2", "forbid x < 0")
        self.assertEqual(assert_matches_reference(self, cnt_viol), "VIOLATION")

        with self.assertRaises(bc.XrySpecError) as cm:
            bc.parse_spec("int n -1..1\nforbid n==2\n")
        self.assertIn("not a declared value of int 'n'", str(cm.exception))

    def test_include_multi_file_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "sub/types.xry").write_text("int c 0..2\ninit c==0\n")
            (root / "model.xry").write_text(
                "include sub/types.xry\naction inc: c < 2 => next.c == c + 1\naction stay: c == 2 => true\n"
            )
            (root / "safety.xry").write_text(
                "mode bmc\nsteps 2\ninclude model.xry\ninclude sub/types.xry\nforbid c > 2\n"
            )
            safety_text = (root / "safety.xry").read_text()
            self.assertEqual(
                assert_matches_reference(self, safety_text, base_dir=root, source_name="safety.xry"),
                "VERIFIED",
            )

            (root / "sub/bad.xry").write_text("var a\ninit next.a\n")
            (root / "main_bad.xry").write_text("mode bmc\nsteps 1\ninclude sub/bad.xry\nforbid a\n")
            proc = run_cli("check", str(root / "main_bad.xry"))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("sub/bad.xry:2:", proc.stderr)

            (root / "cyc_a.xry").write_text("include cyc_b.xry\n")
            (root / "cyc_b.xry").write_text("include cyc_a.xry\n")
            with self.assertRaises(bc.XrySpecError) as cm:
                bc.parse_spec((root / "cyc_a.xry").read_text(), base_dir=root, source_name="cyc_a.xry")
            self.assertIn("circular include", str(cm.exception))

            with self.assertRaises(bc.XrySpecError) as cm2:
                bc.parse_spec("include missing.xry\n", base_dir=root, source_name="main.xry")
            self.assertIn("cannot include 'missing.xry'", str(cm2.exception))

        with self.assertRaises(bc.XrySpecError) as cm3:
            bc.parse_spec("include foo.xry\n", base_dir=None)
        self.assertIn("requires a file-backed spec", str(cm3.exception))

    def test_cli_multi_check_auto_steps_and_meta_depth(self):
        import importlib.util
        import runner

        def fake_solve_and_certify(compiled):
            a = solve_cnf(compiled.num_vars, compiled.clauses)
            if a is None:
                return "UNSAT", None, None, "VERIFIED (UNSAT)"
            trace = [compiled.decode_state(a, t) for t in range(compiled.steps + 1)]
            starts = [l for l, lv in compiled.loop_vars.items() if a[lv]]
            return "SAT", trace, (starts[0] if starts else None), ""

        cli_spec = importlib.util.spec_from_file_location("xiryu_cli", REPO / "xiryu.py")
        cli = importlib.util.module_from_spec(cli_spec)
        cli_spec.loader.exec_module(cli)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_p = root / "live.xry"
            live_p.write_text(
                "mode ltl_complete\nsteps 1\nvar r\nvar g\ninit not r and not g\n"
                "action req_on:  not r and not g => next.r\n"
                "action req_off: r and not g => not next.r\n"
                "action grant:   r and not g => next.g\n"
                "action done:    g => true\n"
                "strong_fair grant\neventually g\n"
            )
            ok_p = root / "ok.xry"
            ok_p.write_text("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
            bad_p = root / "bad.xry"
            bad_p.write_text("mode bmc\nsteps 0\nvar a\ninit a\nforbid a\n")

            with mock.patch.object(runner, "_solve_and_certify", fake_solve_and_certify):
                res = runner.run_pipeline(live_p, auto_steps=6)
                self.assertEqual(res.status, "VERIFIED")
                self.assertIn("steps=4", res.detail)

                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "argv", ["xiryu", "check", str(ok_p), str(bad_p)]), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as cm:
                        cli.main()
                self.assertEqual(cm.exception.code, 1)
                self.assertIn(f"=== {ok_p} ===", out.getvalue())
                self.assertIn(f"=== {bad_p} ===", out.getvalue())

                deep_ind = root / "deep_ind.xry"
                deep_ind.write_text(
                    "mode induction\nsteps 1\nint x 0..3\nvar lock\n"
                    "init x == 0 and not lock\n"
                    "action inc:  not lock and x < 2 => next.x == x + 1\n"
                    "action stay: true => unchanged(x, lock)\n"
                    "forbid x == 3\n"
                    "forbid lock\n"
                )
                out1 = io.StringIO()
                with contextlib.redirect_stdout(out1):
                    ok_no_depth = cli.run_meta_verification(deep_ind)
                self.assertFalse(ok_no_depth)
                self.assertIn("UNDECIDED", out1.getvalue())

                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2):
                    ok_depth = cli.run_meta_verification(deep_ind, depth=3)
                self.assertTrue(ok_depth)
                self.assertIn("PASS (caught)", out2.getvalue())


class PetersonTest(unittest.TestCase):
    def test_peterson_safety_verified_and_buggy_violated(self):
        pdir = EXAMPLES / "poc_peterson"
        safety_text = (pdir / "peterson_safety.xry").read_text()
        self.assertEqual(
            assert_matches_reference(self, safety_text, base_dir=pdir, source_name="peterson_safety.xry"),
            "VERIFIED",
        )

        expanded = "\n".join(
            sl.text for sl in bc.resolve_includes(safety_text, base_dir=pdir, source_name="peterson_safety.xry")
        ) + "\n"
        buggy = expanded.replace("pc0==wait and (not flag1 or turn==0)", "pc0==wait")
        status1, phase1, _, _ = run_compiler_with_python_sat(buggy)
        self.assertEqual((status1, phase1), ("INCONCLUSIVE", "inductive_step"))

        buggy_bmc = "\n".join(
            l for l in buggy.splitlines() if not l.startswith("forbid ")
        ).replace("steps 1", "steps 4") + "\nforbid pc0==crit and pc1==crit\n"
        status, phase, trace, _ = run_compiler_with_python_sat(buggy_bmc)
        self.assertEqual(status, "VIOLATION")
        self.assertEqual(phase, "base_case")
        self.assertTrue(trace is not None and trace[-1]["pc0"] == "crit" and trace[-1]["pc1"] == "crit")

    def test_peterson_liveness_fair_vs_unfair(self):
        pdir = EXAMPLES / "poc_peterson"
        liveness_text = (pdir / "peterson_liveness.xry").read_text()
        rv_fair = ref.verdicts(ref.parse_spec(liveness_text, base_dir=pdir, source_name="peterson_liveness.xry"))
        self.assertFalse(rv_fair["exact"])

        expanded = "\n".join(
            sl.text for sl in bc.resolve_includes(liveness_text, base_dir=pdir, source_name="peterson_liveness.xry")
        ) + "\n"
        unfair_lines = [l for l in expanded.splitlines() if not l.startswith("weak_fair ")]
        unfair_text = "\n".join(unfair_lines).replace("mode ltl_complete", "mode ltl").replace("steps 13", "steps 6") + "\n"
        self.assertEqual(assert_matches_reference(self, unfair_text), "VIOLATION")


def _has_out_of_range_direct_int_cmp(rspec: ref.Spec) -> bool:
    exprs = list(rspec.inits + rspec.rules + rspec.trans + rspec.forbids + rspec.eventually + rspec.justices)
    for a, b in rspec.always_eventually + rspec.compassions:
        exprs.extend((a, b))
    for act in rspec.actions:
        exprs.extend((act.guard, act.effect))
    for e in exprs:
        for n in ref._walk(e):
            if isinstance(n, ref.IntCmp):
                if isinstance(n.a, ref.IntVar) and isinstance(n.b, ref.IntConst):
                    if n.b.value not in rspec.domains[n.a.var]:
                        return True
                if isinstance(n.b, ref.IntVar) and isinstance(n.a, ref.IntConst):
                    if n.a.value not in rspec.domains[n.b.var]:
                        return True
    return False


class RandomizedDifferentialTest(unittest.TestCase):
    def test_160_seeded_specs_across_all_modes(self):
        rng = random.Random(20261206)
        checked = 0
        multi = 0
        out_of_range_rejected = 0
        for i in range(240):
            mode = gen.MODES[i % len(gen.MODES)]
            text, meta = gen.gen_spec(rng, probes=True, mode=mode)
            with contextlib.ExitStack() as stack:
                loc = {}
                if meta.get("files"):  # multi-file spec: check it from disk
                    main = stack.enter_context(harness.materialize(meta["files"]))
                    loc = dict(base_dir=main.parent, source_name=main.name)
                    multi += 1
                if "invalid" in meta["tags"]:
                    with self.assertRaises(ref.SpecError) as rcm:
                        ref.parse_spec(text, **loc)
                    if "bad include" in str(rcm.exception) and meta.get("files"):
                        stripped_files = {
                            k: "".join(
                                (ln.split("#", 1)[0].rstrip() + ("\r\n" if ln.endswith("\r\n") else "\n"))
                                if ln.lstrip().startswith("include ") and "#" in ln and ln.split("#", 1)[0].strip() != "include"
                                else ln
                                for ln in v.splitlines(keepends=True)
                            )
                            for k, v in meta["files"].items()
                        }
                        s_main = stack.enter_context(harness.materialize(stripped_files))
                        s_loc = dict(base_dir=s_main.parent, source_name=s_main.name)
                        try:
                            s_rspec = ref.parse_spec(stripped_files["main.xry"], **s_loc)
                        except ref.SpecError:
                            with self.assertRaises(bc.XrySpecError):
                                bc.parse_spec(text, **loc)
                        else:
                            if _has_out_of_range_direct_int_cmp(s_rspec):
                                with self.assertRaises(bc.XrySpecError):
                                    bc.parse_spec(text, **loc)
                            else:
                                bc.parse_spec(text, **loc)
                        continue
                    with self.assertRaises(bc.XrySpecError):
                        bc.parse_spec(text, **loc)
                    continue
                rspec = ref.parse_spec(text, **loc)
                if _has_out_of_range_direct_int_cmp(rspec):
                    with self.assertRaises(bc.XrySpecError):
                        bc.parse_spec(text, **loc)
                    out_of_range_rejected += 1
                    continue
                assert_matches_reference(self, text, **loc)
                checked += 1
        self.assertGreater(checked, 130)
        self.assertGreater(out_of_range_rejected, 0)
        self.assertGreater(multi, 0)

    def test_fault_injection_catches_new_encoder_bugs(self):
        # Verify dropping automatic frame conditions or fairness causes a mismatch against reference.
        src = (REPO / "xiryu-forge/bmc_compiler.py").read_text()

        frame_old = (
            "        if frame_vars:\n"
            "            frame_ast = _make_unchanged(list(frame_vars), decls)\n"
            "            eff_ast = AndNode((eff_ast, frame_ast))"
        )
        self.assertIn(frame_old, src)
        ns: dict = {}
        exec(compile(src.replace(frame_old, "        if False:\n            pass"), "bmc_no_frame.py", "exec"), ns)
        no_frame_mod = type("Mod", (), ns)
        spec_frame = (
            "mode bmc\nsteps 1\nvar x\ninit not x\n"
            "action step: true => true\nforbid x\n"
        )
        status, *_ = run_compiler_with_python_sat(spec_frame, no_frame_mod)
        self.assertEqual(status, "VIOLATION")
        self.assertFalse(ref.verdicts(ref.parse_spec(spec_frame))["bmc_prefix"])

        fair_old = "        clauses.append(j_sats)"
        self.assertIn(fair_old, src)
        ns2: dict = {}
        exec(compile(src.replace(fair_old, "        pass"), "bmc_no_fair.py", "exec"), ns2)
        no_fair_mod = type("Mod", (), ns2)
        spec_fair = (
            "mode ltl\nsteps 2\nvar x\ninit not x\n"
            "action stay: true => unchanged(x)\naction go: true => next.x\n"
            "fair go\neventually x\n"
        )
        status2, *_ = run_compiler_with_python_sat(spec_fair, no_fair_mod)
        self.assertEqual(status2, "VIOLATION")
        self.assertFalse(ref.verdicts(ref.parse_spec(spec_fair))["bounded_eq"])

        # Dropping pairwise simple-path distinctness stops a VERIFIED ltl_complete spec from verifying.
        dist_old = "            clauses.append(diffs)"
        self.assertIn(dist_old, src)
        ns3: dict = {}
        exec(compile(src.replace(dist_old, "            pass"), "bmc_no_dist.py", "exec"), ns3)
        no_dist_mod = type("Mod", (), ns3)
        spec_ver = (
            "mode ltl_complete\nsteps 2\nvar g\ninit not g\n"
            "action stay: not g => not next.g\n"
            "action win:  not g => next.g\n"
            "action done: g => next.g\n"
            "weak_fair win\neventually g\n"
        )
        self.assertEqual(assert_matches_reference(self, spec_ver), "VERIFIED")
        status3, *_ = run_compiler_with_python_sat(spec_ver, no_dist_mod)
        self.assertEqual(status3, "INCONCLUSIVE")

        # Dropping product monitor bits from vertex distinctness falsely verifies an unsafe ltl_complete spec.
        extra_old = "        return s_bools + extra_bools[t], s_onehots + extra_onehots[t]"
        self.assertIn(extra_old, src)
        ns4: dict = {}
        exec(compile(src.replace(extra_old, "        return s_bools, s_onehots"), "bmc_no_extra.py", "exec"), ns4)
        no_extra_mod = type("Mod", (), ns4)
        spec_m2 = (
            "mode ltl_complete\nsteps 3\nenum p = H | A0 | A1 | Z\ninit p==H or p==Z\n"
            "action go0: p==H => next.p==A0\naction ret0: p==A0 => next.p==H\n"
            "action go1: p==H => next.p==A1\naction ret1: p==A1 => next.p==H\n"
            "action toz: p==H => next.p==Z\naction zz: p==Z => true\n"
            "fair p==A0 or p==Z\nfair p==A1 or p==Z\neventually p==Z\n"
        )
        self.assertEqual(assert_matches_reference(self, spec_m2), "INCONCLUSIVE")
        self.assertTrue(ref.verdicts(ref.parse_spec(spec_m2))["exact"])
        status4, *_ = run_compiler_with_python_sat(spec_m2, no_extra_mod)
        self.assertEqual(status4, "VERIFIED")
        no_escape = spec_m2.replace("init p==H or p==Z", "init p==H").replace(
            "action toz: p==H => next.p==Z\n", "")
        self.assertEqual(assert_matches_reference(self, no_escape), "VACUOUS")
        self.assertEqual(run_compiler_with_python_sat(no_escape)[:2], ("VACUOUS", "fair_run"))

        # F18: swapping + and - in integer arithmetic produces wrong verdict
        with tempfile.TemporaryDirectory() as tmp:
            p18 = calibrate.make_faulty("F18-arith-wrong-op", Path(tmp))
            ns18: dict = {}
            exec(compile(p18.read_text(), str(p18), "exec"), ns18)
            arith_spec = "mode bmc\nsteps 1\nint x 0..2\ninit x == 0\ntrans next.x == x + 1\nforbid x == 1\n"
            self.assertEqual(assert_matches_reference(self, arith_spec), "VIOLATION")
            st18, *_ = run_compiler_with_python_sat(arith_spec, type("Mod", (), ns18))
            self.assertEqual(st18, "VERIFIED")

    def test_encoder_review_faults_detected(self):
        # Encoder faults of calibrate.py (T1, T13, T7, T6) on fixed specs, solved with the
        # pure-Python solver: each must change the verdict that the reference confirms.
        cases = {
            # T1 produced a false VERIFIED: a negated compound `<->` inside the bad-state formula.
            "T1-iff-negated-ignored": (
                "mode induction\nsteps 0\nvar b0\nvar b1\n"
                "forbid ((b0) and (b1)) and ((b0) and (false)) <-> ((true) or (b1)) <-> ((not b1) and (false))\n"),
            "T13-iff-neg-simple-wrong": "mode bmc\nsteps 0\nvar a\nvar b\ninit a and b\nforbid not (a <-> b)\n",
            # a -> b -> c is a -> (b -> c): true for a=F, b=T, c=F; (a -> b) -> c is false there.
            "T7-imp-left-assoc": "mode bmc\nsteps 0\nvar a\nvar b\nvar c\ninit not a and b and not c\n"
                                 "forbid not (a -> b -> c)\n",
            # a or b and c is a or (b and c): true for a=T, b=F, c=F.
            "T6-and-or-swapped": "mode bmc\nsteps 0\nvar a\nvar b\nvar c\ninit a and not b and not c\n"
                                 "forbid not (a or b and c)\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in cases.items():
                with self.subTest(fault=name):
                    good = assert_matches_reference(self, text)
                    ns: dict = {}
                    path = calibrate.make_faulty(name, Path(tmp))
                    exec(compile(path.read_text(), str(path), "exec"), ns)
                    status, *_ = run_compiler_with_python_sat(text, type("Mod", (), ns))
                    self.assertNotEqual(status, good, f"{name} not detected on:\n{text}")

    def test_arith_include_ltl_faults_detected(self):
        # Bounded-int lowering (A*), include expansion (I*) and "too strong" LTL (L*) faults of
        # calibrate.py on fixed specs, solved with the pure-Python solver.
        single = {
            # `next.m == n + 1`: n == 2 has no in-range successor -> deadlock, m stays 0
            "A1-fast-eq-out-of-range-ignored": "mode bmc\nsteps 2\nint n 0..2\nint m 0..2\ninit n==2 and m==0\n"
                                               "trans next.m == n + 1 and next.n == n\nforbid m == 2\n",
            # no (n, m) in 0..1 x 0..1 has n + m < 0
            "A2-general-unsat-combo-skipped": "mode bmc\nsteps 0\nint n 0..1\nint m 0..1\ninit n + m < 0\nforbid true\n",
            "A3-arith-next-not-modified": "mode bmc\nsteps 2\nint n 0..2\ninit n==0\n"
                                          "action inc: n < 2 => next.n == n + 1\nforbid n == 2\n",
            "A6-fast-ne-as-eq": "mode bmc\nsteps 1\nint n 0..1\nint m 0..1\ninit n==0 and m==1\n"
                                "trans next.m != n and next.n == n\nforbid m == 0\n",
            "L1-distinct-drop-ph": targeted.instances()["e4_fig8@2"],
            "L2-justice-at-loop-start": targeted.instances()["e4_fig8@4"],
            "L3-ae-goal-false-from-0": targeted.instances()["e7_ae_goal_in_stem@3"],
            "L4-ae-drop-bv-cyc": targeted.instances()["e7_ae_goal_in_stem@3"],
        }
        multi = {
            "I1-included-rules-dropped": {"main.xry": "mode bmc\nsteps 0\ninclude lib/d.xry\nforbid b\n",
                                          "lib/d.xry": "var b\nrule not b\n"},
            "I2-diamond-not-deduplicated": {"main.xry": "mode bmc\nsteps 0\ninclude a.xry\ninclude sub/b.xry\nforbid b\n",
                                            "a.xry": "include d.xry\ninit not b\n",
                                            "sub/b.xry": "include ../d.xry\n", "d.xry": "var b\n"},
            "I3-include-relative-to-root": {"main.xry": "mode bmc\nsteps 0\ninclude sub/a.xry\nforbid b\n",
                                            "sub/a.xry": "include d.xry\n", "sub/d.xry": "var b\ninit not b\n"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name in [*single, *multi]:
                with self.subTest(fault=name), contextlib.ExitStack() as stack:
                    text, loc = single.get(name), {}
                    if name in multi:
                        main = stack.enter_context(harness.materialize(multi[name]))
                        text, loc = main.read_text(), dict(base_dir=main.parent, source_name=main.name)
                    good = assert_matches_reference(self, text, **loc)
                    ns: dict = {}
                    path = calibrate.make_faulty(name, Path(tmp))
                    exec(compile(path.read_text(), str(path), "exec"), ns)
                    try:
                        status = run_compiler_with_python_sat(text, type("Mod", (), ns), **loc)[0]
                    except ValueError as e:  # spec error on a valid spec
                        status = f"rejected: {e}"
                    self.assertNotEqual(status, good, f"{name} not detected on:\n{text}")

    def test_calibrate_fault_patterns_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in calibrate.FAULTS:
                with self.subTest(fault=name):
                    p = calibrate.make_faulty(name, out)
                    self.assertTrue(p.is_file())


if __name__ == "__main__":
    unittest.main()
