"""Quantifiers in the reference oracle (issue #119, Phase 1b; design 3.4 rule 1 and 3.8), and the
comparison of the product's expansion and pipeline with it on generated quantified specs.

  python3 -m unittest discover -s tests/differential -p test_reference_quantifiers.py -v

The oracle evaluates `forall` / `exists` / `count` directly over the keys (all / any / number of true
copies); it never builds the product's combinatorial formula. Expected values in the self-tests are
computed by hand.
"""
from __future__ import annotations

import collections
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gen  # noqa: E402
import harness  # noqa: E402
import product_enum  # noqa: E402
import reference as ref  # noqa: E402

HDR = "mode bmc\nsteps 1\n"

# Design 3.4 example: from all-false, `count(k in m: next.m[k]) >= 0` leaves every cell free.
REVIEW = HDR + "map m : a | b -> bool = false\naction t: true => count(k in m: next.m[k]) >= 0\nforbid m[a]\n"
LOCKS = ("mode bmc\nsteps 3\nmap locked : alice | bob | carol -> bool = false\n"
         "action lock(k in locked): count(j in locked: locked[j]) == 0 => next.locked[k]\n"
         "action unlock(k in locked): locked[k] => not next.locked[k]\n"
         "action reset: exists(j in locked: locked[j]) => forall(j in locked: not next.locked[j])\n"
         "invariant count(j in locked: locked[j]) <= 1\n")
CORPUS = [
    REVIEW, LOCKS, LOCKS.replace("== 0 =>", "<= 1 =>"),
    HDR + "map m : 0..2 -> 0..2 = 0\naction inc(j in m): forall(k in m: m[k] <= m[j]) and m[j] < 2 => "
          "next.m[j] == m[j] + 1\nforbid exists(k in m: m[k] == 1) and count(k in m: m[k] == 0) < 2\n",
    HDR + "set s : a | b = {}\nmap t : a | b -> bool\naction x: true => forall(k in s: next.s[k] != s[k]) and "
          "exists(u in t: unchanged(t[u]))\nforbid forall(k in s: forall(u in t: s[k] or t[u]))\n",
    "mode bmc\nsteps 3\nset s : 0..3 = {}\naction x(j in s): count(k in s: s[k]) != 2 => next.s[j]\n"
    "forbid count(k in s: s[k]) > 2\n",
    HDR + "map m : a | b -> bool\nvar count\ninit not count\naction t: not count => next.count and "
          "not forall(k in m: unchanged(m[k]))\nforbid count and m[a] == m[b]\n",
    "mode ltl\nsteps 3\nset s : a | b = {}\naction add(k in s): not s[k] => next.s[k]\naction idle: true => true\n"
    "fair count(k in s: s[k]) >= 1 or exists(k in s: not s[k])\neventually forall(k in s: s[k])\n",
]


def verdict(text: str) -> bool:
    return ref.verdicts(ref.parse_spec(text))["bmc_prefix"]


class ReferenceSelfTest(unittest.TestCase):
    def test_review_example(self):
        self.assertTrue(verdict(REVIEW))  # violable: m[a] becomes true
        self.assertFalse(verdict(REVIEW.replace("count(k in m: next.m[k]) >= 0", "true")))

    def test_count_operators(self):
        # From s = {} the action may set any subset; count(...) <op> c forbids exactly the sizes c satisfies.
        for op, c, sizes in (("==", 2, {2}), ("!=", 0, {1, 2, 3}), ("<", 1, {0}), ("<=", 1, {0, 1}),
                             (">", 2, {3}), (">=", 3, {3}), (">=", 0, {0, 1, 2, 3}), ("<", 0, set())):
            text = HDR + f"set s : 0..2 = {{}}\naction t: true => havoc(s)\nforbid count(k in s: s[k]) {op} {c}\n"
            sp = ref.parse_spec(text)
            model = ref.Model(sp)
            bad = ref._bad_mask(model, sp)
            got = {sum(st["s"].values()) for i, st in enumerate(model.states) if bad >> i & 1}
            self.assertEqual(got, sizes, (op, c))

    def test_rejections(self):
        base = HDR + "map m : a | b -> bool\nmap n : 0..1 -> bool\nenum e = idle | busy\nvar x\nforbid {}\n"
        for expr in ("forall(k in x: true)", "forall(a in m: true)", "forall(x in m: true)", "forall(m in m: true)",
                     "forall(idle in m: true)", "forall(not in m: true)", "forall(k in m: exists(k in n: true))",
                     "forall(k in m: k)", "forall(k in m: n[k])", "count(k in m: m[k])", "1 <= count(k in m: m[k])",
                     "count(k in m: m[k]) >= x", "forall(k in m: m[k]"):
            with self.subTest(expr=expr), self.assertRaises(ref.SpecError):
                ref.parse_spec(base.format(expr))
        with self.assertRaises(ref.SpecError):
            ref.parse_spec(HDR + "set m : a\naction t: true => forall(k in m: havoc(m[k]))\nforbid false\n")
        with self.assertRaises(ref.SpecError):  # C(20, 10) > 50000
            ref.parse_spec(HDR + "set s : 0..19\nforbid count(k in s: s[k]) == 10\n")
        ref.parse_spec(HDR + "set s : 0..19\nforbid count(k in s: s[k]) == 19\n")  # an AND, no disjunction
        with self.assertRaises(ref.SpecError):  # 1024 * 1024 > 4096
            ref.parse_spec(HDR + "set s : 0..1023\nforbid forall(k in s: exists(j in s: s[k] and s[j]))\n")


# Constant copies inside `count` (Q5): the 50000-term limit applies to the non-constant copies only.
FOLDING = [
    # The review's case: the inner count is always true, so the outer one has 20 constant copies.
    "set s : 0..19\nforbid count(i in s: count(j in s: s[j]) >= 0) >= 10\n",
    "set s : 0..19\nforbid count(i in s: not (count(j in s: s[j]) < 0)) == 10\n",
    "set s : 0..19\nset u : a\nforbid count(i in s: forall(j in u: count(k in s: s[k]) <= 20)) != 10\n",
    "set s : 0..19\nforbid count(i in s: count(j in s: s[j]) >= 0 or s[i]) >= 10\n",  # an `or`: not folded
    "set s : 0..19\nset u : a | b\nforbid count(i in s: forall(j in u: true)) >= 10\n",  # two keys: not folded
    "set s : 0..19\nforbid count(i in s: count(j in s: s[j]) == 3) >= 10\n",  # inner count not constant
    "set s : 0..19\nforbid count(i in s: count(j in s: s[j]) >= 21) < 11\n",
    # Integer comparisons (review 2): no variable, or one variable constant over its domain.
    "set s : 0..19\nforbid count(i in s: 1 == 1) >= 10\n",
    "set s : 0..19\nforbid count(i in s: count(j in s: 1 == 1) >= 1) >= 10\n",
    "set s : 0..19\nint n 0..3\nforbid count(i in s: n >= 0) >= 10\n",
    "set s : 0..19\nmap c : 0..19 -> 0..2\nforbid count(i in s: not (c[i] > 2)) == 10\n",
    "set s : 0..19\nint n 0..3\nforbid count(i in s: n >= 1) >= 10\n",  # not constant
]


class FoldingAcceptance(unittest.TestCase):
    """The reference and the product accept / reject the same specs (no exploration: 2**20 states)."""

    def test_reference_alone(self):
        ref.parse_spec(HDR + FOLDING[0])
        with self.assertRaises(ref.SpecError):
            ref.parse_spec(HDR + FOLDING[3])

    def test_same_acceptance_as_product(self):
        bc = _product()
        accepted = []
        for body in FOLDING:
            with self.subTest(body=body):
                try:
                    ref.parse_spec(HDR + body)
                    want = True
                except ref.SpecError:
                    want = False
                try:
                    bc.parse_spec(HDR + body)
                    got = True
                except ValueError:
                    got = False
                self.assertEqual(got, want)
                accepted.append(want)
        self.assertEqual(accepted, [True, True, True, False, False, False, True, True, True, True, True, False])

    def test_quantifier_depth(self):
        def nested(d):
            return HDR + "set s : a\nforbid " + "".join(f"forall(i{i} in s: " for i in range(d)) + "s[a]" + ")" * d + "\n"

        ref.parse_spec(nested(16))
        with self.assertRaises(ref.SpecError):
            ref.parse_spec(nested(17))


class Generator(unittest.TestCase):
    def test_quantified_specs_valid_and_probes_rejected(self):
        cats = collections.Counter()
        tags = collections.Counter()
        for text, meta in gen.gen_many(5, 150, includes=False, maps=True, quants=True):
            tags.update(meta["tags"])
            try:
                ref.verdicts(ref.parse_spec(text))
                cats["accepted-invalid" if "invalid" in meta["tags"] else "ok"] += 1
            except ref.SpecError:
                cats["rejected" if "invalid" in meta["tags"] else "GEN-invalid"] += 1
        self.assertEqual(cats["GEN-invalid"], 0, cats)
        self.assertEqual(cats["accepted-invalid"], 0, cats)
        self.assertGreater(cats["ok"], 70)
        for t in ("quant", "quant-frame", "invalid"):
            self.assertGreater(tags[t], 0, t)

    def test_map_generation_without_quants_is_unchanged(self):
        for (a, _), (b, _) in zip(gen.gen_many(9, 40, maps=True), gen.gen_many(9, 40, maps=True, quants=False)):
            self.assertEqual(a, b)
            self.assertNotIn(" in ", "".join(l for l in a.splitlines() if not l.startswith("action ")))


def _product():
    harness.setup_env()
    import bmc_compiler

    return bmc_compiler


class ProductExpansion(unittest.TestCase):
    """Design 7.2 item 1 for quantifiers: the product's expansion has exactly the initial states,
    labelled transitions, property states and verdicts of the reference; a spec the reference rejects
    is rejected by the product."""

    @classmethod
    def setUpClass(cls):
        cls.bc = _product()

    def _check(self, text):
        try:
            exp = ref.explore(text)
        except ref.SpecError:
            with self.assertRaises(ValueError, msg=f"product accepts a spec the reference rejects:\n{text}"):
                self.bc.parse_spec(text)
            return
        diffs = product_enum.compare(exp, product_enum.explore_product(text, self.bc))
        self.assertEqual(diffs, [], text)

    def test_corpus(self):
        for text in CORPUS:
            with self.subTest(text=text):
                self._check(text)

    def test_generated(self):
        for text, meta in gen.gen_many(12, 120, probes=True, includes=False, maps=True, quants=True):
            with self.subTest(index=meta["index"]):
                self._check(text)


class ProductPipeline(unittest.TestCase):
    """Full pipeline (CaDiCaL + kernel) vs the reference on generated quantified specs."""

    @classmethod
    def setUpClass(cls):
        _product()
        cls.runner = harness.setup_env()

    def test_random_quantified_maps(self):
        bad = []
        cats = collections.Counter()
        for text, meta in gen.gen_many(20261215, 80, maps=True, quants=True):
            cat, why, _ = harness.classify(text, self.runner, meta["tags"], meta.get("files"))
            cats[cat] += 1
            if cat.startswith("MISMATCH") or cat.startswith("GEN"):
                bad.append((meta["index"], cat, why, text))
        print(f"\n  quants seed=20261215 count=80 {dict(cats)}", file=sys.stderr)
        self.assertEqual(bad, [], f"{len(bad)} mismatches; first: {bad[:1]}")


if __name__ == "__main__":
    unittest.main()
