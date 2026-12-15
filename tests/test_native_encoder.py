"""Verdicts of the product pipeline (the Rust forge, CaDiCaL and `xiryu-kernel`) against the
independent oracle `tests/differential/reference.py`, and SPEC ERROR line numbers of the native
binary (Issue #137 Phase 1b, from test_encoder_differential.py).

That file solved the CNF of the pure-Python encoder (`bmc_compiler.py`) with a pure-Python CDCL
solver. The forge is now mandatory, so the same hand-written specs run through `runner.verify_text`
(served by the Rust forge: every call is checked to reach it) and keep their reference cross-check
and pinned verdict; the CLI checks run the native `xiryu`."""
from __future__ import annotations

import collections
import random
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO / "xiryu-forge"))
sys.path.insert(0, str(REPO / "tests/differential"))

import bmc_compiler as bc  # noqa: E402
import gen  # noqa: E402
import harness  # noqa: E402
import reference as ref  # noqa: E402
import runner  # noqa: E402
import rust_bridge  # noqa: E402
from helpers import EXAMPLES  # noqa: E402
from native_cli import run_native  # noqa: E402


def run_product(text: str, base_dir: Path | None = None, source_name: str | None = None):
    """`runner.verify_text` -> (status, phase, trace, loop_start); the request must reach the Rust forge."""
    seq = rust_bridge._REQ_SEQ
    res = runner.verify_text(text, base_dir=base_dir, source_name=source_name)
    assert rust_bridge._REQ_SEQ > seq, "verify_text did not reach the Rust forge"
    return res.status, res.phase or "", res.trace, res.loop_start


def _expand_includes(path: Path) -> str:
    """The spec text with each `include F` line replaced by F's text (one level is all Peterson needs)."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("include "):
            out.append(_expand_includes(path.parent / line.split(None, 1)[1].strip()).rstrip("\n"))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def native_spec_error(tc: unittest.TestCase, path: Path, cwd: Path | None = None) -> str:
    """Run native `xiryu check` on `path`: exit 2 and one `[xiryu] SPEC ERROR:` line; return the message."""
    p = run_native(["check", path], cwd=cwd or path.parent)
    tc.assertEqual(p.returncode, 2, p.stdout + p.stderr)
    tc.assertTrue(p.stderr.startswith("[xiryu] SPEC ERROR: "), p.stderr)
    tc.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
    return p.stderr[len("[xiryu] SPEC ERROR: "):].rstrip("\n")


def assert_matches_reference(
    tc: unittest.TestCase,
    text: str,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> str:
    rspec = ref.parse_spec(text, base_dir=base_dir, source_name=source_name)
    rv = ref.verdicts(rspec)
    status, phase, trace, loop_start = run_product(text, base_dir=base_dir, source_name=source_name)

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

    def test_native_check_reports_exact_line_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            for text, line_no, fragment in self.CASES:
                with self.subTest(line=line_no, fragment=fragment):
                    p = Path(tmp) / "s.xry"
                    p.write_text(text, encoding="utf-8")
                    msg = native_spec_error(self, p)
                    self.assertTrue(msg.startswith(f"s.xry:{line_no}: "), msg)
                    self.assertIn(fragment, msg)

    def test_cli_check_prints_line_numbers_in_spec_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.xry"
            p.write_text("# header\nvar a\naction step: a -> next.a\nforbid a\n", encoding="utf-8")
            msg = native_spec_error(self, p)
            self.assertTrue(msg.startswith("bad.xry:3: "), msg)
            self.assertIn("use `=>`", msg)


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
        self.assertEqual(run_product(no_fair_run)[:2], ("VACUOUS", "fair_run"))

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

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "n.xry"
            p.write_text("int n -1..1\nforbid n==2\n", encoding="utf-8")
            self.assertIn("not a declared value of int 'n'", native_spec_error(self, p))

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
            self.assertIn("bad.xry:2:", native_spec_error(self, root / "main_bad.xry"))

            (root / "cyc_a.xry").write_text("include cyc_b.xry\n")
            (root / "cyc_b.xry").write_text("include cyc_a.xry\n")
            self.assertIn("circular include: cyc_a.xry -> cyc_b.xry -> cyc_a.xry",
                          native_spec_error(self, root / "cyc_a.xry"))
            (root / "main.xry").write_text("include missing.xry\n", encoding="utf-8")
            self.assertIn("cannot include 'missing.xry'", native_spec_error(self, root / "main.xry"))

        with self.assertRaises(bc.XrySpecError) as cm3:
            runner.verify_text("include foo.xry\n")
        self.assertIn("requires a file-backed spec", str(cm3.exception))

    def test_cli_multi_check_auto_steps_and_meta_depth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_p = root / "live.xry"
            live_p.write_text(
                "mode ltl_complete\nsteps 1\nvar r\nvar g\ninit not r and not g\n"
                "action req_on:  not r and not g => next.r\n"
                "action req_off: r and not g => not next.r\n"
                "action grant:   r and not g => next.g\n"
                "action done:    g => true\n"
                "strong_fair grant\neventually g\n", encoding="utf-8")
            p = run_native(["check", "--auto-steps", "6", live_p])
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("[xiryu] Result: VERIFIED", p.stdout)
            self.assertIn("steps=4", p.stdout)

            ok_p = root / "ok.xry"
            ok_p.write_text("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n", encoding="utf-8")
            bad_p = root / "bad.xry"
            bad_p.write_text("mode bmc\nsteps 0\nvar a\ninit a\nforbid a\n", encoding="utf-8")
            p = run_native(["check", ok_p, bad_p])
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn(f"=== {ok_p} ===", p.stdout)
            self.assertIn(f"=== {bad_p} ===", p.stdout)

            deep_ind = root / "deep_ind.xry"
            deep_ind.write_text(
                "mode induction\nsteps 1\nint x 0..3\nvar lock\n"
                "init x == 0 and not lock\n"
                "action inc:  not lock and x < 2 => next.x == x + 1\n"
                "action stay: true => unchanged(x, lock)\n"
                "forbid x == 3\n"
                "forbid lock\n", encoding="utf-8")
            p = run_native(["meta", deep_ind])
            self.assertIn("UNDECIDED", p.stdout)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # an UNDECIDED mutant: not every mutant caught
            p = run_native(["meta", "--depth", "3", deep_ind])
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("PASS (caught)", p.stdout)


class PetersonTest(unittest.TestCase):
    def test_peterson_safety_verified_and_buggy_violated(self):
        pdir = EXAMPLES / "poc_peterson"
        safety_text = (pdir / "peterson_safety.xry").read_text()
        self.assertEqual(
            assert_matches_reference(self, safety_text, base_dir=pdir, source_name="peterson_safety.xry"),
            "VERIFIED",
        )

        expanded = _expand_includes(pdir / "peterson_safety.xry")
        buggy = expanded.replace("pc0==wait and (not flag1 or turn==0)", "pc0==wait")
        status1, phase1, _, _ = run_product(buggy)
        self.assertEqual((status1, phase1), ("INCONCLUSIVE", "inductive_step"))

        buggy_bmc = "\n".join(
            l for l in buggy.splitlines() if not l.startswith("forbid ")
        ).replace("steps 1", "steps 4") + "\nforbid pc0==crit and pc1==crit\n"
        status, phase, trace, _ = run_product(buggy_bmc)
        self.assertEqual(status, "VIOLATION")
        self.assertEqual(phase, "base_case")
        self.assertTrue(trace is not None and trace[-1]["pc0"] == "crit" and trace[-1]["pc1"] == "crit")

    def test_peterson_liveness_fair_vs_unfair(self):
        pdir = EXAMPLES / "poc_peterson"
        liveness_text = (pdir / "peterson_liveness.xry").read_text()
        rv_fair = ref.verdicts(ref.parse_spec(liveness_text, base_dir=pdir, source_name="peterson_liveness.xry"))
        self.assertFalse(rv_fair["exact"])

        expanded = _expand_includes(pdir / "peterson_liveness.xry")
        unfair_lines = [l for l in expanded.splitlines() if not l.startswith("weak_fair ")]
        unfair_text = "\n".join(unfair_lines).replace("mode ltl_complete", "mode ltl").replace("steps 13", "steps 6") + "\n"
        self.assertEqual(assert_matches_reference(self, unfair_text), "VIOLATION")


def _gen_wave1_dense_spec(rng: random.Random, mode: str) -> str:
    """Generate a `.xry` spec exercising Wave 1 constructs (`assume`, `invariant`,
    top-level `havoc`, `var ==/!= var`, `enum ==/!= enum`, and trailing `#` comments)."""
    bools = ("p", "q", "r")
    enums = {"e1": ("a", "b", "c"), "e2": ("a", "b", "c")}
    ints = {"n": (0, 2), "m": (0, 2)}

    def par(x: str) -> str:
        return f"({x})"

    def comment() -> str:
        return rng.choice(("", "", " # c", " # x == y and =>", "\t# forbid true", " #"))

    def atom(nxt: bool) -> str:
        def v(name: str) -> str:
            return f"next.{name}" if (nxt and rng.random() < 0.5) else name

        k = rng.randrange(9)
        if k == 0:
            return v(rng.choice(bools))
        if k == 1:
            e = rng.choice(tuple(enums))
            return f"{v(e)}=={rng.choice(enums[e])}"
        if k == 2:
            i = rng.choice(tuple(ints))
            lo, hi = ints[i]
            c = rng.randint(lo, hi)
            op = rng.choice(("==", "!=", "<", "<=", ">", ">="))
            return f"{c} {op} {v(i)}" if rng.random() < 0.5 else f"{v(i)} {op} {c}"
        if k == 3:
            return f"{v('n')} + {v('m')} <= 2"
        if k in (4, 5):
            a, b = rng.sample(bools, 2) if rng.random() < 0.8 else [rng.choice(bools)] * 2
            return f"{v(a)} {rng.choice(('==', '!='))} {v(b)}"
        if k in (6, 7):
            a, b = ("e1", "e2") if rng.random() < 0.5 else ("e2", "e1")
            if rng.random() < 0.2:
                b = a
            return f"{v(a)} {rng.choice(('==', '!='))} {v(b)}"
        return "true" if rng.random() < 0.5 else "false"

    def expr(nxt: bool, depth: int = 2) -> str:
        if depth == 0 or rng.random() < 0.3:
            return atom(nxt)
        k = rng.randrange(4)
        if k == 0:
            return f"not {par(expr(nxt, depth - 1))}"
        op = ("and", "or", "->")[k - 1]
        return f"{par(expr(nxt, depth - 1))} {op} {par(expr(nxt, depth - 1))}"

    def effect() -> str:
        parts = []
        for _ in range(rng.randint(1, 3)):
            if rng.random() < 0.35:
                names = rng.sample([*bools, *enums, *ints], rng.randint(1, 2))
                parts.append(f"havoc({', '.join(names)})")
            else:
                parts.append(expr(True, 2))
        return " and ".join(par(p) for p in parts)

    steps = rng.randint(1, 3) if mode.startswith("ltl") else rng.randint(0, 3)
    lines = [f"mode {mode}{comment()}", f"steps {steps}{comment()}"]
    for b in bools:
        lines.append(f"var {b}{comment()}")
    for e, vals in enums.items():
        lines.append(f"enum {e} = {' | '.join(vals)}{comment()}")
    for i, (lo, hi) in ints.items():
        lines.append(f"int {i} {lo}..{hi}{comment()}")
    lines.append(f"init {expr(False, 1)}{comment()}")
    for _ in range(rng.randint(0, 1)):
        kw = rng.choice(("rule", "assume"))
        lines.append(f"{kw} {expr(False, 1)}{comment()}")
    acts = []
    for ai in range(rng.randint(1, 3)):
        lines.append(f"action a{ai}: {expr(False, 1)} => {effect()}{comment()}")
        acts.append(f"a{ai}")
    if mode in ("bmc", "induction"):
        for _ in range(rng.randint(1, 2)):
            p_kw = "invariant" if rng.random() < 0.5 else "forbid"
            lines.append(f"{p_kw} {expr(False, 2)}{comment()}")
    else:
        if rng.random() < 0.5:
            lines.append(f"{rng.choice(('fair', 'weak_fair', 'strong_fair'))} {rng.choice(acts)}{comment()}")
        if rng.random() < 0.5:
            lines.append(f"eventually {expr(False, 1)}{comment()}")
        else:
            lines.append(f"always_eventually {par(expr(False, 0))} -> {par(expr(False, 1))}{comment()}")
    return "\n".join(lines) + "\n"


class CorpusKernelAgreementTest(unittest.TestCase):
    def test_wave1_corpus_end_to_end_kernel_agreement(self):
        """100% agreement between the product pipeline (Rust forge + CaDiCaL + `xiryu-kernel`, through
        `harness.classify`) and `tests/differential/reference.py` across `bmc`, `induction`, `ltl`, and
        `ltl_complete`."""
        runner_mod = harness.setup_env()
        try:
            rng = random.Random(20261207)
            statuses: collections.Counter[tuple[str, str]] = collections.Counter()
            bad: list[tuple] = []

            # 1. Wave-1-dense random corpus (assume, invariant, havoc, var==var, enum==enum, # comments)
            for idx in range(120):
                mode = gen.MODES[idx % len(gen.MODES)]
                text = _gen_wave1_dense_spec(rng, mode)
                cat, why, res = harness.classify(text, runner_mod, ())
                if cat.startswith(("MISMATCH", "GEN")):
                    bad.append(("dense", idx, cat, why, text))
                if res is not None:
                    statuses[(mode, res.status)] += 1

            # 2. General + multi-file include + invalid-probe corpus via gen.gen_spec
            for idx in range(100):
                mode = gen.MODES[idx % len(gen.MODES)]
                text, meta = gen.gen_spec(rng, probes=True, mode=mode)
                cat, why, res = harness.classify(text, runner_mod, meta["tags"], meta.get("files"))
                if cat.startswith(("MISMATCH", "GEN")):
                    bad.append(("gen", idx, cat, why, text))
                if res is not None:
                    statuses[(mode, res.status)] += 1

            self.assertEqual(bad, [], f"{len(bad)} mismatches; first: {bad[:1]}")
            for mode in gen.MODES:
                self.assertGreater(statuses[(mode, "VERIFIED")], 0, (mode, dict(statuses)))
                self.assertGreater(statuses[(mode, "VIOLATION")], 0, (mode, dict(statuses)))
        finally:
            harness.setup_env(None)



if __name__ == "__main__":
    unittest.main()
