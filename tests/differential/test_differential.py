"""Fast deterministic differential suite.

  python3 -m unittest discover -s tests/differential -v

Requires CaDiCaL, selected exactly like the product (XIRYU_CADICAL, then `cadical` on
PATH), and a built xiryu-kernel (`cd xiryu-kernel && cargo build`). Missing tools are a
failure, not a skip.
"""
from __future__ import annotations

import collections
import copy
import itertools
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import calibrate  # noqa: E402
import gen  # noqa: E402
import harness  # noqa: E402
import reference as ref  # noqa: E402

SEED = 20261205
COUNT = 200
EXAMPLES = sorted((HERE.parent.parent / "examples").glob("*/*.xry"))


def _bad_category(cat: str) -> bool:
    return cat.startswith("MISMATCH") or cat.startswith("GEN")


class ToolsAvailable(unittest.TestCase):
    def test_tools(self):
        runner = harness.setup_env()
        runner.find_cadical()  # raises ToolNotFoundError: set XIRYU_CADICAL or put cadical on PATH

        self.assertTrue(Path(runner.KERNEL_BIN).exists(), f"kernel not built: {runner.KERNEL_BIN}")


class Differential(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = harness.setup_env()

    def test_examples(self):
        for p in EXAMPLES:
            with self.subTest(example=p.name):
                text = p.read_text()
                try:
                    ref.parse_spec(text)
                except ref.SpecError:
                    # e.g. self_verify/xiryu_arch.xry uses undocumented `next.not x`:
                    # the compiler must reject it too, with a ValueError.
                    with self.assertRaises(ValueError):
                        harness.run_pipeline_text(self.runner, text)
                    continue
                cat, why, _ = harness.classify(text, self.runner)
                self.assertFalse(_bad_category(cat), f"{p}: {cat} {why}")

    def test_repros(self):
        files = sorted((HERE / "repros").glob("*.xry"))
        self.assertTrue(files)
        for p in files:
            with self.subTest(repro=p.name):
                text, tags = harness.load_repro(p)
                cat, why, _ = harness.classify(text, self.runner, tags)
                self.assertFalse(_bad_category(cat), f"{p.name}: {cat} {why}")

    def test_random_subset(self):
        cats = collections.defaultdict(collections.Counter)
        statuses = collections.Counter()
        bad = []
        for text, meta in gen.gen_many(SEED, COUNT):
            cat, why, res = harness.classify(text, self.runner, meta["tags"])
            cats[meta["mode"]][cat] += 1
            if res is not None:
                statuses[(meta["mode"], res.status)] += 1
            if _bad_category(cat):
                bad.append((meta["index"], cat, why, text))
        print(f"\n  seed={SEED} count={COUNT} " + "; ".join(
            f"{m}: {dict(c)}" for m, c in sorted(cats.items())), file=sys.stderr)
        self.assertEqual(bad, [], f"{len(bad)} mismatches; first: {bad[:1]}")
        # non-vacuity: every mode produced both verdicts on documented forms
        for mode in gen.MODES:
            self.assertGreater(statuses[(mode, "VERIFIED")], 0, mode)
            self.assertGreater(statuses[(mode, "VIOLATION")], 0, mode)


class CompilerFrontEnd(unittest.TestCase):
    """Rejections and the vacuity hook added after the skill-audit triage."""

    @classmethod
    def setUpClass(cls):
        harness.setup_env()
        import bmc_compiler

        cls.bc = bmc_compiler

    def _rejects(self, text, fragment):
        with self.assertRaises(self.bc.XrySpecError) as cm:
            self.bc.parse_spec(text)
        self.assertIn(fragment, str(cm.exception))

    def test_rejections(self):
        self._rejects("", "needs at least one `forbid`")
        self._rejects("var a\nvar b\nrule a -> b\n", "needs at least one `forbid`")
        self._rejects("mode BMC\nvar a\nforbid a\n", "Unknown mode")
        self._rejects("var a\nrule a -> next.a\nforbid a\n", "only allowed in `trans`")
        self._rejects("steps 1\nvar a\nforbid next.a\n", "only allowed in `trans`")
        self._rejects("var c\nvar d\nrule c==d\nforbid c\n", "comparing two variables is not supported")
        self._rejects("enum e = x | y\nrule e==z\nforbid e==x\n", "not a declared value")
        self._rejects("var a\nrule b\nforbid a\n", "Undeclared variable 'b'")
        self._rejects("enum e = p | q | p\nforbid e==p\n", "duplicate value 'p'")
        self._rejects("var a\nint a 0..1\nforbid a\n", "already declared")
        self._rejects("int n 1..0\nforbid n==1\n", "lo <= hi")
        self.assertTrue(issubclass(self.bc.XrySpecError, ValueError))

    def test_sanity_check_detects_contradictory_constraints(self):
        import runner

        def sat(text):
            cnf = self.bc.sanity_cnf(self.bc.parse_spec(text))
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "s.cnf"
                p.write_text(f"p cnf {cnf.num_vars} {len(cnf.clauses)}\n" +
                             "".join(" ".join(map(str, c)) + " 0\n" for c in cnf.clauses))
                # same solver selection as the product (XIRYU_CADICAL, then PATH)
                return subprocess.run([runner.find_cadical(), "-q", str(p)], capture_output=True).returncode == 10

        self.assertFalse(sat("var a\nrule a\nrule not a\nforbid a\n"))
        self.assertFalse(sat("var a\ninit a\nrule not a\nforbid a\n"))
        for p in EXAMPLES:
            if "self_verify" in p.name or p.name == "xiryu_arch.xry":
                continue
            with self.subTest(example=p.name):
                self.assertTrue(sat(p.read_text()))


class DomainLimit(unittest.TestCase):
    """R3-4: the reference enforces the documented 1024-value limit of one enum/int itself
    (docs/dsl-reference.en.md), before it builds a domain. Both front ends are compared at
    1024 and 1025 values by parsing only: no state graph or transition is enumerated."""

    @classmethod
    def setUpClass(cls):
        harness.setup_env()
        import bmc_compiler

        cls.bc = bmc_compiler

    def both(self, text):
        """(reference accepts, compiler accepts)"""
        try:
            ref.parse_spec(text)
            r = True
        except ref.SpecError:
            r = False
        try:
            self.bc.parse_spec(text)
            c = True
        except self.bc.XrySpecError:
            c = False
        return r, c

    def test_boundary_agrees(self):
        cases = {
            "int n 0..1023": True, "int n -5..1018": True, "int n 1..1024": True,
            "int n 0..1024": False, "int n -1..1023": False, "int n 1..1025": False,
            "enum e = " + " | ".join(f"v{i}" for i in range(1024)): True,
            "enum e = " + " | ".join(f"v{i}" for i in range(1025)): False,
        }
        for decl, ok in cases.items():
            first = "v0" if decl.startswith("enum") else "1"
            name = "e" if decl.startswith("enum") else "n"
            with self.subTest(decl=decl[:24]):
                self.assertEqual(self.both(f"mode bmc\nsteps 0\n{decl}\nforbid {name}=={first}\n"), (ok, ok))

    def test_oversized_input_rejected_without_building_a_domain(self):
        # Under a 512 MiB address space, building the 10^9-value range would fail with
        # MemoryError instead of a SpecError; a 4000-digit bound cannot be a range at all.
        code = (
            "import resource, sys\n"
            f"sys.path.insert(0, {str(HERE)!r})\n"
            "import reference as ref\n"
            "resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))\n"
            "for hi in ('1000000000', '9' * 4000):\n"
            "    try:\n"
            "        ref.parse_spec(f'int n 0..{hi}\\nforbid n==0\\n')\n"
            "    except ref.SpecError as e:\n"
            "        print('SPEC ERROR', e)\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("SPEC ERROR"), 2, proc.stdout + proc.stderr)


class TraceValidator(unittest.TestCase):
    """The validator must reject corrupted witnesses (it is not a rubber stamp)."""

    @classmethod
    def setUpClass(cls):
        cls.runner = harness.setup_env()

    def _violations(self, mode, n=40):
        out = []
        for text, meta in gen.gen_many(7, 3000, probes=False, mode=mode):
            spec = ref.parse_spec(text)
            res = harness.run_pipeline_text(self.runner, text)
            if res.status == "VIOLATION" and res.phase != "inductive_step" and len(res.trace) > 1:
                out.append((spec, res))
                if len(out) >= n:
                    break
        return out

    def test_genuine_traces_accepted_and_corruptions_rejected(self):
        rejected = collections.Counter()
        for mode in gen.MODES:
            for spec, res in self._violations(mode):
                rv = ref.verdicts(spec)
                ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start, rv)
                self.assertTrue(ok, why)
                # 1. drop a variable
                t = copy.deepcopy(res.trace)
                key = next(iter(t[0]))
                del t[0][key]
                self.assertFalse(ref.validate_trace(spec, res.phase, t, res.loop_start, rv)[0])
                rejected["missing-var"] += 1
                # 1b. the trace must end exactly at the first reachable bad depth / the bound
                self.assertFalse(ref.validate_trace(spec, res.phase, res.trace + [res.trace[-1]],
                                                    res.loop_start, rv)[0])
                self.assertFalse(ref.validate_trace(spec, res.phase, res.trace[:-1], res.loop_start, rv)[0])
                rejected["length"] += 1
                # 2. replace each step by an arbitrary state: some corruption must be rejected
                model = ref.Model(spec)
                any_rejected = False
                for pos in range(len(res.trace)):
                    for st in model.states:
                        t = copy.deepcopy(res.trace)
                        t[pos] = dict(st)
                        if not ref.validate_trace(spec, res.phase, t, res.loop_start, rv)[0]:
                            any_rejected = True
                            break
                    if any_rejected:
                        break
                if any_rejected:
                    rejected["state-swap"] += 1
                if mode == "ltl":
                    self.assertFalse(ref.validate_trace(spec, res.phase, res.trace, None, rv)[0])
                    rejected["no-loop"] += 1
                    # moving the loop start breaks s_N == s_l (unless the states coincide)
                    for l in range(len(res.trace) - 1):
                        if res.trace[l] != res.trace[-1]:
                            self.assertFalse(ref.validate_trace(spec, res.phase, res.trace, l, rv)[0])
                            rejected["loop-moved"] += 1
        self.assertGreater(rejected["state-swap"], 50, rejected)
        self.assertGreater(rejected["length"], 50, rejected)
        self.assertGreater(rejected["no-loop"], 10, rejected)

    def test_handmade(self):
        spec = ref.parse_spec("mode bmc\nsteps 2\nvar a\nvar b\ninit not a\ntrans a -> next.a\n"
                              "trans not a -> next.a\nforbid a and not b\n")
        good = [{"a": False, "b": True}, {"a": True, "b": False}]
        self.assertTrue(ref.validate_trace(spec, "bmc", good, None)[0])
        # A safety trace that continues past the forbidden state is not the pipeline's
        # witness: it must end at the first reachable bad depth (here 1).
        past = good + [{"a": True, "b": True}]
        self.assertFalse(ref.validate_trace(spec, "bmc", past, None)[0])
        bad_init = [{"a": True, "b": False}] + good[1:]
        self.assertFalse(ref.validate_trace(spec, "bmc", bad_init, None)[0])
        bad_trans = [good[0], {"a": False, "b": False}]
        self.assertFalse(ref.validate_trace(spec, "bmc", bad_trans, None)[0])
        no_bad = [good[0], {"a": True, "b": True}]
        self.assertFalse(ref.validate_trace(spec, "bmc", no_bad, None)[0])
        # wrongly typed values are rejected by the decoder
        self.assertFalse(ref.validate_trace(spec, "bmc", [{"a": 0, "b": True}, good[1]], None)[0])
        # a CTI has exactly steps+2 states
        ind = ref.parse_spec("mode induction\nsteps 1\nvar a\nvar b\ntrans next.b -> a\nforbid b\n")
        cti = [{"a": True, "b": False}, {"a": True, "b": False}, {"a": False, "b": True}]
        self.assertTrue(ref.validate_trace(ind, "inductive_step", cti, None)[0])
        self.assertFalse(ref.validate_trace(ind, "inductive_step", cti[1:], None)[0])
        self.assertFalse(ref.validate_trace(ind, "inductive_step", cti[:1] + cti, None)[0])
        # LTL: the selected convention s_N == s_l is the oracle; a closing transition is not enough
        ltl = ref.parse_spec("mode ltl\nsteps 2\nvar a\nvar g\nrule not g\ntrans a -> not next.a\n"
                             "trans not a -> next.a\neventually g\n")
        lasso = [{"a": False, "g": False}, {"a": True, "g": False}, {"a": False, "g": False}]
        self.assertTrue(ref.validate_trace(ltl, "ltl_lasso", lasso, 0)[0])
        self.assertFalse(ref.validate_trace(ltl, "ltl_lasso", lasso, 1)[0])
        edge = ref.parse_spec("mode ltl\nsteps 1\nvar a\nvar g\nrule not g\n"
                              "trans a -> not next.a\ntrans not a -> next.a\neventually g\n")
        self.assertTrue(ref.validate_trace(edge, "ltl_lasso", lasso[:2], 0, convention="trans")[0])
        self.assertFalse(ref.validate_trace(edge, "ltl_lasso", lasso[:2], 0)[0])


class ReferenceSelfCheck(unittest.TestCase):
    """Cross-check the reference's graph algorithms against naive path enumeration."""

    def _random_spec(self, rng, mode):
        for _ in range(100):
            text, _ = gen.gen_spec(rng, probes=False, mode=mode)
            spec = ref.parse_spec(text)
            if ref.Model(spec).M <= 12 and spec.steps <= 3:
                return spec
        return None

    def test_trigger_only_at_last_loop_state(self):
        # a toggles; b never holds. Only lasso: s0(!a) -> s1(a) -> s0, trigger at the
        # last loop position (exercises the "trigger strictly inside the loop" case).
        base = ("mode ltl\nsteps {n}\nvar a\nvar b\ninit not a\ninit not b\ntrans not next.b\n"
                "trans a -> not next.a\ntrans not a -> next.a\nalways_eventually a -> b\n")
        v1 = ref.verdicts(ref.parse_spec(base.format(n=1)))
        self.assertEqual((v1["exact"], v1["bounded_trans"], v1["bounded_eq"]), (True, True, False))
        v2 = ref.verdicts(ref.parse_spec(base.format(n=2)))
        self.assertEqual((v2["exact"], v2["bounded_trans"], v2["bounded_eq"]), (True, True, True))
        cat, why, res = harness.classify(base.format(n=2), harness.setup_env())
        self.assertEqual((cat, res.status), ("match", "VIOLATION"), why)

    def test_bounded_semantics_bruteforce(self):
        rng = random.Random(4242)
        checked = collections.Counter()
        for i in range(300):
            mode = gen.MODES[i % 3]
            spec = self._random_spec(rng, mode)
            if spec is None:
                continue
            v = ref.verdicts(spec)
            m = v["model"]
            V = [s for s in range(m.M) if m.V >> s & 1]
            N = spec.steps
            inits = [s for s in V if m.I >> s & 1]
            paths = [p for p in itertools.product(V, repeat=N + 1)
                     if p[0] in inits and all(m.succ[p[t]] >> p[t + 1] & 1 for t in range(N))]
            if mode in ("bmc", "induction"):
                bad = v["bad_mask"]
                full = any(any(bad >> s & 1 for s in p) for p in paths)
                self.assertEqual(full, v["bmc_fullpath"], spec)
                prefix = any(
                    any(bad >> p[-1] & 1 for p in itertools.product(V, repeat=d + 1)
                        if p[0] in inits and all(m.succ[p[t]] >> p[t + 1] & 1 for t in range(d)))
                    for d in range(N + 1))
                self.assertEqual(prefix, v["bmc_prefix"], spec)
            else:
                def lasso_violates(p, conv_eq):
                    trace = [dict(m.states[s]) for s in p]
                    for l in range(N + 1):
                        if conv_eq and not (l < N and p[N] == p[l]):
                            continue
                        if not conv_eq and not (m.succ[p[N]] >> p[l] & 1):
                            continue
                        ok, why = ref.validate_trace(spec, "ltl_lasso", trace, l, v,
                                                     convention="eq" if conv_eq else "trans")
                        if ok:
                            return True
                    return False

                self.assertEqual(any(lasso_violates(p, False) for p in paths), v["bounded_trans"], spec)
                self.assertEqual(any(lasso_violates(p, True) for p in paths), v["bounded_eq"], spec)
                # exact == bounded with a bound large enough for any simple lasso
                big = copy.copy(spec)
                big.steps = len(V) + 1
                self.assertEqual(ref.ltl_verdicts(m, big.steps)["bounded_trans"], v["exact"], spec)
            checked[mode] += 1
        for mode in gen.MODES:
            self.assertGreater(checked[mode], 30, checked)


class Calibration(unittest.TestCase):
    """Each injected compiler fault must be detected; the real compiler must be clean."""

    def test_faults_detected(self):
        res = calibrate.calibrate(seed=3, count=600)
        self.assertFalse(any(_bad_category(k) for k in res["baseline"]), res["baseline"])
        for name in calibrate.FAULTS:
            mism = sum(v for k, v in res[name].items() if k.startswith("MISMATCH"))
            self.assertGreater(mism, 0, f"{name} not detected: {dict(res[name])}")


if __name__ == "__main__":
    unittest.main()
