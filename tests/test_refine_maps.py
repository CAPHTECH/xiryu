"""`xiryu refine` with `.xry` maps, sets and indexed actions (Issue #119 PR-B).

Inputs name map cells `m[key]`; outputs name cells `m[key]` and action instances `a(key)`.
Every expected value below is written by hand from the unexpanded specs (no product tables).
They run against the native `xiryu refine` (the only implementation since Issue #137 P2b).
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import make_python_exe  # also puts xiryu-forge/ on sys.path
from native_cli import native_xiryu
import runner

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/refine"
INTERNAL = re.compile(r"@a?[0-9]+\.[0-9]+")


def _run_refine(args, env=None):
    """The native `xiryu refine` (Issue #137 P2b: `refine` is native only)."""
    return subprocess.run(
        [str(native_xiryu()), "refine", *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=300,
        env=None if env is None else {**os.environ, **env},
    )


def _cli(design, req, mapping, extra_args=(), env=None):
    with tempfile.TemporaryDirectory() as temp:
        files = tuple(Path(temp) / n for n in ("d.xry", "r.xry", "map.txt"))
        for path, text in zip(files, (design, req, mapping)):
            path.write_text(text, encoding="utf-8")
        res = _run_refine([*extra_args, *files], env=env)
    # Messages carry the temporary path; tests compare the text after it.
    return res, str(files[2])


# A two-user lock: the design keeps one bool cell per user (label keys), the requirement one
# enum cell per user number (integer keys) plus a plain variable.
DESIGN = """\
mode bmc
steps 2
map lock : alice | bob -> bool = false
rule not (lock[alice] and lock[bob])
forbid lock[alice] and lock[bob]
action grab(u in lock): not lock[alice] and not lock[bob] => next.lock[u]
action put(u in lock): lock[u] => not next.lock[u]
"""
REQ = """\
mode bmc
steps 2
map held : 1..2 -> free | taken = free
var any
init not any
rule any <-> (held[1] == taken or held[2] == taken)
forbid held[1] == taken and held[2] == taken
action acquire(k in held): held[1] == free and held[2] == free => next.held[k] == taken and next.any
action release(k in held): held[k] == taken => next.held[k] == free and not next.any
"""
# `held[02]` is `held[2]`: integer keys are compared as numbers.
MAP = """\
held[1] := case (lock[alice]) -> taken | (not lock[alice]) -> free
held[02] := case (lock[bob]) -> taken | (not lock[bob]) -> free
any := lock[alice] or lock[bob]
"""
# `pass(alice)` hands the lock from alice to bob in one step; the requirement has no such step.
# `pass(bob)` is never enabled (`lock[bob] and not lock[bob]`).
BAD_DESIGN = DESIGN + "action pass(u in lock): lock[u] and not lock[bob] => not next.lock[u] and next.lock[bob]\n"
# The same lock without maps in the design.
PLAIN_DESIGN = """\
mode bmc
steps 2
var a
var b
init not a and not b
rule not (a and b)
forbid a and b
action grab_a: not a and not b => next.a
action grab_b: not a and not b => next.b
action put_a: a => not next.a
action put_b: b => not next.b
"""
PLAIN_DESIGN_MAP = """\
held[1] := case (a) -> taken | (not a) -> free
held[2] := case (b) -> taken | (not b) -> free
any := a or b
"""
# A design with an enum map and an int map (stuttering spends), against a requirement without maps.
BUDGET_DESIGN = """\
mode bmc
steps 2
map st : alice | bob -> idle | busy = idle
map budget : alice | bob -> 0..2 = 2
rule not (st[alice] == busy and st[bob] == busy)
forbid st[alice] == busy and st[bob] == busy
action go(u in st): st[alice] == idle and st[bob] == idle => next.st[u] == busy
action stop(u in st): st[u] == busy => next.st[u] == idle
action spend(u in budget): budget[u] > 0 => next.budget[u] == budget[u] - 1
"""
PLAIN_REQ = """\
mode bmc
steps 2
var a_on
var b_on
init not a_on and not b_on
forbid a_on and b_on
action on_a: not a_on and not b_on => next.a_on
action on_b: not a_on and not b_on => next.b_on
action off_a: a_on => not next.a_on
action off_b: b_on => not next.b_on
"""
BUDGET_MAP = "a_on := st[alice] == busy\nb_on := st[bob] == busy\nrank := budget[alice] + budget[bob]\n"


def _expected_image(s: dict) -> dict:
    """MAP applied by hand to a DESIGN state."""
    return {
        "any": s["lock[alice]"] or s["lock[bob]"],
        "held[1]": "taken" if s["lock[alice]"] else "free",
        "held[2]": "taken" if s["lock[bob]"] else "free",
    }


def _field(line: str, label: str):
    prefix = f"  {label} = "
    assert line.startswith(prefix), (line, label)
    return json.loads(line[len(prefix):])


class RefineMapsHoldTest(unittest.TestCase):
    def assert_refines(self, design, req, mapping, extra_args=()):
        res, _ = _cli(design, req, mapping, extra_args)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "REFINES\n", ""), res)

    def test_map_design_refines_map_requirement(self):
        self.assert_refines(DESIGN, REQ, MAP)

    def test_key_spellings_on_the_left(self):
        # `held[+1]` is `held[1]`, and spaces inside the brackets are allowed.
        self.assert_refines(DESIGN, REQ, MAP.replace("held[1] :=", "held[+1] :=").replace("held[02]", "held[ 2 ]"))

    def test_crossed_cells_still_refine(self):
        # The requirement is symmetric in its keys, so mapping alice to 2 and bob to 1 also refines.
        crossed = MAP.replace("held[1] :=", "held[9] :=").replace("held[02] :=", "held[1] :=").replace(
            "held[9] :=", "held[2] :=")
        self.assertNotEqual(crossed, MAP)
        self.assert_refines(DESIGN, REQ, crossed)

    def test_plain_design_refines_map_requirement(self):
        self.assert_refines(PLAIN_DESIGN, REQ, PLAIN_DESIGN_MAP)

    def test_map_design_refines_plain_requirement_with_rank(self):
        # Each `spend(u)` is an abstract stutter that lowers `rank`.
        self.assert_refines(BUDGET_DESIGN, PLAIN_REQ, BUDGET_MAP)

    def test_terminal_and_deadlock_check_with_cells(self):
        self.assert_refines(DESIGN, REQ, MAP, ("--check-deadlock-free", "--terminal", "lock[alice]"))
        self.assert_refines(BUDGET_DESIGN, PLAIN_REQ, BUDGET_MAP,
                            ("--check-deadlock-free", "--terminal", "st[alice] == busy and st[bob] == idle"))


class RefineMapsViolationTest(unittest.TestCase):
    def test_step_counterexample_by_public_name(self):
        res, _ = _cli(BAD_DESIGN, REQ, MAP)
        self.assertEqual(res.returncode, 1, res)
        self.assertEqual(res.stderr, "")
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], "REFINEMENT VIOLATION: Step(pass(alice))")
        self.assertEqual(len(lines), 5, res.stdout)
        # The only enabled `pass` instance from the only state where it is enabled.
        s, s2 = {"lock[alice]": True, "lock[bob]": False}, {"lock[alice]": False, "lock[bob]": True}
        expected = {
            "s": s,
            "map(s)": {"any": True, "held[1]": "taken", "held[2]": "free"},
            "s'": s2,
            "map(s')": {"any": True, "held[1]": "free", "held[2]": "taken"},
        }
        self.assertEqual(expected["map(s)"], _expected_image(s))
        self.assertEqual(expected["map(s')"], _expected_image(s2))
        for line, label in zip(lines[1:], ("s", "map(s)", "s'", "map(s')")):
            shown = _field(line, label)
            self.assertEqual(set(shown), set(expected[label]), label)
            for name, value in expected[label].items():
                with self.subTest(state=label, name=name):
                    self.assertEqual(shown[name], value)
        self.assertIsNone(INTERNAL.search(lines[0]))

    def test_deadlock_counterexample_by_public_name(self):
        # Without `put`, a state holding the lock has no successor.
        res, _ = _cli("".join(ln for ln in DESIGN.splitlines(True) if not ln.startswith("action put")),
                      REQ, MAP, ("--check-deadlock-free",))
        self.assertEqual(res.returncode, 1, res)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], "REFINEMENT VIOLATION: DeadlockFree")
        s = _field(lines[1], "s")
        self.assertIn(s, ({"lock[alice]": True, "lock[bob]": False}, {"lock[alice]": False, "lock[bob]": True}))
        self.assertEqual(_field(lines[2], "map(s)"), _expected_image(s))

    def test_liveness_lasso_by_public_name(self):
        req = REQ.replace("mode bmc", "mode ltl").replace(
            "forbid held[1] == taken and held[2] == taken", "eventually held[2] == taken")
        res, _ = _cli(DESIGN, req, MAP, ("--check-liveness",))
        self.assertEqual(res.returncode, 1, res)
        # At the first bound (steps 2) the only lasso that never gives the lock to bob:
        # free -> grab(alice) -> put(alice) -> back to step 0.
        states = [{"lock[alice]": False, "lock[bob]": False}, {"lock[alice]": True, "lock[bob]": False},
                  {"lock[alice]": False, "lock[bob]": False}]
        self.assertEqual(res.stdout.splitlines(), [
            "REFINEMENT VIOLATION: Liveness",
            "  Lasso trace (loop back to step 0):",
            *(f"  step {i}: s = {json.dumps(st, sort_keys=True)} | map(s) = "
              f"{json.dumps(_expected_image(st), sort_keys=True)}" for i, st in enumerate(states)),
        ])

    def test_stutter_rank_counterexample_by_public_name(self):
        res, _ = _cli(BUDGET_DESIGN, PLAIN_REQ, BUDGET_MAP.replace("budget[alice] + budget[bob]", "budget[alice]"))
        self.assertEqual(res.returncode, 1, res)
        lines = res.stdout.splitlines()
        # `spend(alice)` lowers the rank; `spend(bob)` is the first stutter that does not.
        self.assertEqual(lines[0], "REFINEMENT VIOLATION: StutterDecreases(spend(bob))")
        labels = ("s", "map(s)", "rank(s)", "s'", "map(s')", "rank(s')")
        self.assertEqual([ln.split(" = ")[0].strip() for ln in lines[1:]], list(labels))
        s, s2 = _field(lines[1], "s"), _field(lines[4], "s'")
        names = {"st[alice]", "st[bob]", "budget[alice]", "budget[bob]"}
        self.assertEqual((set(s), set(s2)), (names, names))
        self.assertEqual(s2["budget[bob]"], s["budget[bob]"] - 1)
        for name in names - {"budget[bob]"}:
            self.assertEqual(s2[name], s[name], name)
        for state, image, rank in ((s, lines[2], lines[3]), (s2, lines[5], lines[6])):
            self.assertEqual(json.loads(image.split(" = ", 1)[1]),
                             {"a_on": state["st[alice]"] == "busy", "b_on": state["st[bob]"] == "busy"})
            self.assertEqual(int(rank.split(" = ", 1)[1]), state["budget[alice]"])

    def test_runtime_error_names_the_public_instance(self):
        # A kernel that rejects every proof except the one with both initial units (DRuleInit), so the
        # first unproved obligation is DRuleStep of the first instance.
        design = ("mode bmc\nsteps 1\nmap lock : alice | bob -> bool = true\n"
                  "forbid not lock[alice] and not lock[bob]\naction drop(u in lock): lock[u] => not next.lock[u]\n")
        req = "mode bmc\nsteps 1\nvar any\nforbid not any\naction off: any => not next.any\n"
        real = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        with tempfile.TemporaryDirectory() as td:
            kernel = make_python_exe(Path(td), "init_only_kernel", (
                "import subprocess\n"
                "data = sys.stdin.buffer.read() if '--protocol' not in sys.argv else b''\n"
                "lines = set(data.splitlines())\n"
                "if '--protocol' not in sys.argv and not (b'1 0' in lines and b'2 0' in lines):\n"
                "    print('bad proof', file=sys.stderr)\n"
                "    sys.exit(1)\n"
                f"sys.exit(subprocess.run([{real!r}, *sys.argv[1:]], input=data).returncode)\n"
            ))
            res, _ = _cli(design, req, "any := lock[alice] or lock[bob]\n", env={"XIRYU_KERNEL": str(kernel)})
        self.assertEqual((res.returncode, res.stdout), (2, ""), res)
        self.assertEqual(
            res.stderr, "[xiryu] ERROR: refine: DRuleStep(drop(alice)): no certified verdict (REJECTED): bad proof\n")


class RefineMapsErrorTest(unittest.TestCase):
    def assert_spec_error(self, mapping, message, design=DESIGN, req=REQ, extra_args=(), where="map"):
        res, map_path = _cli(design, req, mapping, extra_args)
        self.assertEqual((res.returncode, res.stdout), (2, ""), res)
        loc = f"{map_path}:" if where == "map" else ""
        self.assertEqual(res.stderr, f"[xiryu] SPEC ERROR: {loc}{message}\n")

    def test_unresolvable_left_sides(self):
        for line, message in (
            ("held[3] := lock[alice]", "1: Key '3' in 'held[3]' is out of range for map 'held' (1..2)"),
            ("held[x] := lock[alice]", "1: Key 'x' in 'held[x]' is not an integer key of map 'held'"),
            ("foo[1] := true", "1: Undeclared map 'foo' in 'foo[1]'"),
            ("any[1] := true", "1: 'any' is not a map, so 'any[1]' cannot index it"),
            ("held := true", "1: 'held' is a map; map each of its cells `held[key]` separately"),
            ("next.held[1] := true", "1: Unknown requirement variable 'next.held[1]'"),
            ("held[1] x := true", "1: Unknown requirement variable 'held[1] x'"),
        ):
            with self.subTest(line=line):
                self.assert_spec_error(line + "\n" + MAP, message)

    def test_unresolvable_right_sides(self):
        for old, new, message in (
            ("lock[alice] or lock[bob]", "lock[carol]", "3: Key 'carol' in 'lock[carol]' is not a key of map 'lock'"),
            ("lock[alice] or lock[bob]", "nope[alice]", "3: Undeclared map 'nope' in 'nope[alice]'"),
            ("(lock[bob]) -> taken", "(lock[0]) -> taken", "2: Key '0' in 'lock[0]' is not a key of map 'lock'"),
        ):
            with self.subTest(new=new):
                self.assert_spec_error(MAP.replace(old, new), message)

    def test_messages_name_design_cells_publicly(self):
        self.assert_spec_error(
            "a_on := st[alice]\nb_on := st[bob] == busy\n",
            "1: 'st[alice]' is an enum/int; compare it with a value (`st[alice]==v` / `st[alice]!=v`) in 'st[alice]'",
            design=BUDGET_DESIGN, req=PLAIN_REQ)
        self.assert_spec_error(
            BUDGET_MAP.replace("budget[alice] + budget[bob]", "budget[alice] + st[bob]"),
            "3: Arithmetic/ordered comparison is only supported on `int` variables, not enum 'st[bob]'",
            design=BUDGET_DESIGN, req=PLAIN_REQ)

    def test_messages_name_requirement_cells_publicly(self):
        self.assert_spec_error(MAP + "held[01] := true\n", "4: Duplicate mapping for 'held[1]'")
        self.assert_spec_error(MAP.replace("-> taken | (not lock[alice])", "-> busy | (not lock[alice])"),
                               "1: Unknown enum value 'busy' for 'held[1]'")
        # Python prints this message without the file name (as before, for specs without maps).
        res, _ = _cli(DESIGN, REQ, "\n".join(ln for ln in MAP.splitlines() if not ln.startswith("held[02]")))
        self.assertEqual((res.returncode, res.stdout), (2, ""), res)
        self.assertTrue(res.stderr.endswith(" Missing mapping for: held[2]\n"), res.stderr)

    def test_internal_names_are_rejected_as_written(self):
        for mapping, message in (
            ("@0.0 := true\n" + MAP, "1: '@0.0' is an internal name and cannot be written in a mapping; "
                                     "write a map cell as `m[key]`"),
            (MAP.replace("lock[alice] or lock[bob]", "@0.1"),
             "3: '@0.1' is an internal name and cannot be written in a mapping; write a map cell as `m[key]`"),
            (MAP.replace("lock[alice] or lock[bob]", "@a0.0"),
             "3: '@a0.0' is an internal name and cannot be written in a mapping; write a map cell as `m[key]`"),
        ):
            with self.subTest(mapping=mapping):
                self.assert_spec_error(mapping, message)

    def test_terminal_names(self):
        for terminal, message in (
            ("lock[carol]", "line 1: Key 'carol' in 'lock[carol]' is not a key of map 'lock'"),
            ("@0.0", "line 1: '@0.0' is an internal name and cannot be written in --terminal; "
                     "write a map cell as `m[key]`"),
        ):
            with self.subTest(terminal=terminal):
                self.assert_spec_error(MAP, message, extra_args=("--check-deadlock-free", "--terminal", terminal),
                                       where="terminal")


    def test_rank_left_side_with_a_requirement_map_named_rank(self):
        # A map or set named `rank` makes the bare `rank :=` a bare map name, not the ranking
        # function shorthand; `@rank :=` is still the ranking function.
        design = "mode bmc\nsteps 1\nmap m : a | b -> bool = false\nforbid m[a] and m[b]\n" \
                 "action go(k in m): not m[k] => next.m[k]\n"
        for decl in ("map rank : a | b -> bool = false", "set rank : a | b = {}"):
            req = (f"mode bmc\nsteps 1\n{decl}\nforbid rank[a] and rank[b]\n"
                   "action go(k in rank): not rank[k] => next.rank[k]\n")
            with self.subTest(decl=decl):
                self.assert_spec_error("rank[a] := m[a]\nrank[b] := m[b]\nrank := 1\n",
                                       "3: 'rank' is a map; map each of its cells `rank[key]` separately",
                                       design=design, req=req)
                res, _ = _cli(design, req, "rank[a] := m[a]\nrank[b] := m[b]\n@rank := 0 - 1\n")
                self.assertEqual(res.returncode, 1, res)
                self.assertEqual(res.stdout.splitlines()[0], "REFINEMENT VIOLATION: RankNonNeg")
        # An indexed action named `rank` is not a left-side name: `rank :=` stays the ranking function.
        req = ("mode bmc\nsteps 1\nmap q : a | b -> bool = false\nforbid q[a] and q[b]\n"
               "action rank(k in q): not q[k] => next.q[k]\n")
        res, _ = _cli(design, req, "q[a] := m[a]\nq[b] := m[b]\nrank := 0 - 1\n")
        self.assertEqual(res.returncode, 1, res)
        self.assertEqual(res.stdout.splitlines(), [
            "REFINEMENT VIOLATION: RankNonNeg",
            '  s = {"m[a]": false, "m[b]": false}',
            '  map(s) = {"q[a]": false, "q[b]": false}',
            "  rank(s) = -1",
        ])


# Issue #119 Phase 1b: quantifiers in the design, the requirement, `map.txt` right sides and `--terminal`.
Q_DESIGN = DESIGN.replace("action grab(u in lock): not lock[alice] and not lock[bob] =>",
                          "action grab(u in lock): forall(v in lock: not lock[v]) =>").replace(
    "rule not (lock[alice] and lock[bob])", "rule count(v in lock: lock[v]) <= 1")
Q_REQ = REQ.replace("rule any <-> (held[1] == taken or held[2] == taken)",
                    "rule any <-> exists(k2 in held: held[k2] == taken)")
Q_MAP = MAP.replace("any := lock[alice] or lock[bob]", "any := count(v in lock: lock[v]) >= 1")


class RefineQuantifierTest(unittest.TestCase):
    def test_quantified_specs_and_mapping_refine(self):
        self.assertNotEqual((Q_DESIGN, Q_REQ, Q_MAP), (DESIGN, REQ, MAP))
        for design, req, mapping in ((Q_DESIGN, Q_REQ, Q_MAP), (Q_DESIGN, REQ, MAP), (DESIGN, Q_REQ, Q_MAP)):
            res, _ = _cli(design, req, mapping, ("--check-deadlock-free", "--terminal", "exists(v in lock: lock[v])"))
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "REFINES\n", ""), res)

    def test_violation_by_public_name(self):
        bad = Q_DESIGN + "action pass(u in lock): lock[u] and not lock[bob] => not next.lock[u] and next.lock[bob]\n"
        res, _ = _cli(bad, Q_REQ, Q_MAP)
        self.assertEqual(res.returncode, 1, res)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], "REFINEMENT VIOLATION: Step(pass(alice))")
        self.assertEqual(_field(lines[2], "map(s)"), {"any": True, "held[1]": "taken", "held[2]": "free"})
        self.assertIsNone(INTERNAL.search(res.stdout))

    def test_errors(self):
        for line, message in (
            ("any := count(v in lock: lock[v])",
             "3: `count(v in lock: ...)` must be compared with an integer constant (`count(...) >= 1`; ==, !=, <, "
             "<=, >, >=)"),
            ("any := forall(v in lock: v)",
             "3: Bound variable 'v' of `forall` can only be used as a map key (`m[v]`); using it as a value or "
             "comparing bound variables is not supported yet"),
            ("any := forall(alice in lock: true)", "3: Bound variable 'alice' of `forall` is a key of map 'lock'; "
                                                   "choose another name"),
            ("any := exists(v in held: true)",
             "3: `exists(v in held: ...)` ranges over 'held', which is not a declared map or set"),
        ):
            with self.subTest(line=line):
                res, map_path = _cli(Q_DESIGN, Q_REQ, MAP.replace("any := lock[alice] or lock[bob]", line))
                self.assertEqual((res.returncode, res.stdout), (2, ""), res)
                self.assertEqual(res.stderr, f"[xiryu] SPEC ERROR: {map_path}:{message}\n")


class RefineNoMapRegressionTest(unittest.TestCase):
    """Specs without maps behave as before (outputs recorded at c445bb9, before refine accepted maps)."""

    def test_example_and_counterexample(self):
        files = [EXAMPLE / f for f in ("design.xry", "requirements.xry", "map.txt")]
        res = _run_refine(files)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "REFINES\n", ""))
        design = files[0].read_text(encoding="utf-8").replace(
            "action pay: phase==approved", "action pay: phase==approved or phase==finance_review")
        res, _ = _cli(design, files[1].read_text(encoding="utf-8"), files[2].read_text(encoding="utf-8"))
        self.assertEqual(res.returncode, 1, res)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], "REFINEMENT VIOLATION: Step(pay)")
        self.assertEqual([set(_field(ln, lb)) for ln, lb in zip(lines[1:], ("s", "map(s)", "s'", "map(s')"))], [
            {"finance_ok", "manager_ok", "phase", "returns"}, {"authorized", "stage"},
            {"finance_ok", "manager_ok", "phase", "returns"}, {"authorized", "stage"}])

    def test_error_messages(self):
        files = [EXAMPLE / f for f in ("design.xry", "requirements.xry")]
        texts = [f.read_text(encoding="utf-8") for f in files]
        mapping = (EXAMPLE / "map.txt").read_text(encoding="utf-8")
        for m, message in (
            ("foo[1] := true\n", "1: Unknown requirement variable 'foo[1]'"),
            (mapping.replace("authorized := manager_ok and finance_ok", "authorized := x[1]"),
             "3: Undeclared map 'x' in 'x[1]'"),
        ):
            with self.subTest(mapping=m):
                res, map_path = _cli(*texts, m)
                self.assertEqual((res.returncode, res.stdout), (2, ""), res)
                self.assertEqual(res.stderr, f"[xiryu] SPEC ERROR: {map_path}:{message}\n")


    def test_rank_left_side_without_maps(self):
        # As at c445bb9: a requirement variable named `rank` is mapped like any variable; an action
        # named `rank` leaves `rank :=` as the ranking function.
        design = "mode bmc\nsteps 1\nvar x\ninit not x\nforbid x\naction up: not x => next.x\n"
        res, _ = _cli(design, "mode bmc\nsteps 1\nvar rank\ninit not rank\nforbid rank\n"
                              "action up: not rank => next.rank\n", "rank := x\n")
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "REFINES\n", ""), res)
        res, _ = _cli(design, "mode bmc\nsteps 1\nvar y\ninit not y\nforbid y\naction rank: not y => next.y\n",
                      "y := x\nrank := 0 - 1\n")
        self.assertEqual(res.returncode, 1, res)
        self.assertEqual(res.stdout.splitlines(), [
            "REFINEMENT VIOLATION: RankNonNeg", '  s = {"x": false}', '  map(s) = {"y": false}', "  rank(s) = -1",
        ])


if __name__ == "__main__":
    unittest.main()
