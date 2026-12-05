"""Fast deterministic differential suite.

  python3 -m unittest discover -s tests/differential -v

Requires `cadical` on PATH (or XIRYU_CADICAL_DIR) and a built xiryu-kernel
(`cd xiryu-kernel && cargo build`). Missing tools are a failure, not a skip.
"""
from __future__ import annotations

import collections
import copy
import itertools
import random
import shutil
import sys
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
        harness.setup_env()
        self.assertIsNotNone(shutil.which("cadical"), "cadical not on PATH (set XIRYU_CADICAL_DIR)")
        import runner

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
            self.bc.compile_xry(text)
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
        self.assertTrue(issubclass(self.bc.XrySpecError, ValueError))

    def test_sanity_check_detects_contradictory_constraints(self):
        import subprocess
        import tempfile

        def sat(text):
            cnf = self.bc.compile_sanity_check(text)
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "s.cnf"
                p.write_text(f"p cnf {cnf.num_vars} {len(cnf.clauses)}\n" +
                             "".join(" ".join(map(str, c)) + " 0\n" for c in cnf.clauses))
                return subprocess.run(["cadical", "-q", str(p)], capture_output=True).returncode == 10

        self.assertFalse(sat("var a\nrule a\nrule not a\nforbid a\n"))
        self.assertFalse(sat("var a\ninit a\nrule not a\nforbid a\n"))
        for p in EXAMPLES:
            if "self_verify" in p.name or p.name == "xiryu_arch.xry":
                continue
            with self.subTest(example=p.name):
                self.assertTrue(sat(p.read_text()))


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
                ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start)
                self.assertTrue(ok, why)
                # 1. break one-hot / drop a variable
                t = copy.deepcopy(res.trace)
                key = next(iter(t[0]))
                del t[0][key]
                self.assertFalse(ref.validate_trace(spec, res.phase, t, res.loop_start)[0])
                rejected["missing-var"] += 1
                # 2. replace each step by an arbitrary state: some corruption must be rejected
                model = ref.Model(spec)
                any_rejected = False
                for pos in range(len(res.trace)):
                    for st in model.states:
                        t = copy.deepcopy(res.trace)
                        for k in t[pos]:
                            t[pos][k] = False
                        for n, v in st.items():
                            t[pos][n if spec.kinds[n] == "bool" else f"{n}__{v}"] = v if spec.kinds[n] == "bool" else True
                        if not ref.validate_trace(spec, res.phase, t, res.loop_start)[0]:
                            any_rejected = True
                            break
                    if any_rejected:
                        break
                if any_rejected:
                    rejected["state-swap"] += 1
                if mode == "ltl":
                    self.assertFalse(ref.validate_trace(spec, res.phase, res.trace, None)[0])
                    rejected["no-loop"] += 1
        self.assertGreater(rejected["state-swap"], 50, rejected)
        self.assertGreater(rejected["no-loop"], 10, rejected)

    def test_handmade(self):
        spec = ref.parse_spec("mode bmc\nsteps 2\nvar a\nvar b\ninit not a\ntrans a -> next.a\n"
                              "trans not a -> next.a\nforbid a and not b\n")
        good = [{"a": False, "b": True}, {"a": True, "b": False}, {"a": True, "b": True}]
        self.assertTrue(ref.validate_trace(spec, "bmc", good, None)[0])
        bad_init = [{"a": True, "b": False}] + good[1:]
        self.assertFalse(ref.validate_trace(spec, "bmc", bad_init, None)[0])
        bad_trans = [good[0], {"a": False, "b": False}, good[2]]
        self.assertFalse(ref.validate_trace(spec, "bmc", bad_trans, None)[0])
        no_bad = [good[0], {"a": True, "b": True}, good[2]]
        self.assertFalse(ref.validate_trace(spec, "bmc", no_bad, None)[0])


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
                    states = [m.states[s] for s in p]
                    trace = [{**{n: st[n] for n in spec.order if spec.kinds[n] == "bool"},
                              **{f"{n}__{st[n]}": True for n in spec.order if spec.kinds[n] != "bool"}}
                             for st in states]
                    for l in range(N + 1):
                        if conv_eq and not (l < N and p[N] == p[l]):
                            continue
                        if not conv_eq and not (m.succ[p[N]] >> p[l] & 1):
                            continue
                        ok, why = ref.validate_trace(spec, "ltl_lasso", trace, l)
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
