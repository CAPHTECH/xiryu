"""Core `.xry` normalization tests (Wave 1 unification).

Covers all 6 normalized `.xry` language features across `bmc`, `induction`, `ltl`,
`ltl_complete`, `mutator`, and `domain_tv`:
  1. `assume <expr>` as canonical alias for `rule <expr>` (compiler, mutator, TV)
  2. `invariant <expr>` in safety modes (`bmc`, `induction`), rejected in `ltl*`
  3. Explicit `havoc(v1[, v2, ...])` inside `action` `<effect>`
  4. `enum ==/!= enum` and `var ==/!= var` comparisons
  5. Symmetric out-of-range integer comparison checks (`n < 5`, `5 == n`, `-1 == n`, ...)
  6. Trailing `# ...` comments across all `.xry` directives, `include`, and `mutator`
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_cli  # noqa: E402

sys.path.insert(0, str(REPO / "xiryu-forge"))
import bmc_compiler as bc  # noqa: E402
from bmc_compiler import XrySpecError  # noqa: E402
import domain_tv  # noqa: E402
import mutator  # noqa: E402
import runner  # noqa: E402


def _tv_check(sem_obj: dict, xry_text: str) -> domain_tv.TVResult:
    sem = domain_tv.parse_semantics(json.loads(json.dumps(sem_obj)))
    spec = runner._parse(xry_text)
    return domain_tv.validate_translation(sem, spec)


@requires_cadical
@requires_kernel
class AssumeAliasTest(unittest.TestCase):
    """Item 1: `assume <expr>` is accepted and mutated identically to `rule <expr>`."""

    def test_assume_matches_rule_across_all_modes(self):
        cases = [
            # bmc: VERIFIED thanks to assume, VIOLATION without it, VACUOUS when contradictory
            (
                "mode bmc\nsteps 2\nvar a\nvar b\ninit not a and not b\n"
                "assume a -> not b\naction set_a: true => next.a\naction set_b: a => next.b\nforbid a and b\n",
                "VERIFIED",
            ),
            (
                "mode bmc\nsteps 1\nvar a\ninit a\nassume not a\nforbid a\n",
                "VACUOUS",
            ),
            # induction: invariant holds inductively under assume
            (
                "mode induction\nsteps 1\nvar req\nvar ok\ninit not req and ok\n"
                "assume req -> ok\naction ask: true => next.req\nforbid req and not ok\n",
                "VERIFIED",
            ),
            # ltl: assume constrains reachable lasso states
            (
                "mode ltl\nsteps 2\nenum st = wait | done\nvar blocked\ninit st==wait\n"
                "assume not blocked\naction finish: not blocked => next.st==done\n"
                "action stall: blocked => unchanged(st)\neventually st==done\n",
                "VERIFIED",
            ),
            # ltl_complete: mix `assume` and `rule`
            (
                "mode ltl_complete\nsteps 2\nvar r\nvar g\nvar halt\ninit not r and not g\n"
                "assume not halt\nrule g -> not r\n"
                "action step: not g and not halt => next.g and not next.r\n"
                "action done: g => unchanged(r, g)\n"
                "weak_fair step\neventually g\n",
                "VERIFIED",
            ),
        ]
        for text, expected in cases:
            with self.subTest(expected=expected, spec=text.splitlines()[0]):
                res_assume = runner.verify_text(text)
                res_rule = runner.verify_text(text.replace("\nassume ", "\nrule "))
                self.assertEqual(res_assume.status, expected, res_assume.detail)
                self.assertEqual(res_assume.status, res_rule.status)

    def test_assume_rejects_next_unchanged_havoc_and_empty(self):
        bad_cases = [
            ("var a\nassume next.a\nforbid a\n", "not in `assume`"),
            ("var a\nassume unchanged(a)\nforbid a\n", "not in `assume`"),
            ("var a\nassume havoc(a)\nforbid a\n", "not in `assume`"),
            ("var a\nassume\nforbid a\n", "Unsupported syntax: assume"),
            ("var a\nassume   # empty\nforbid a\n", "Unsupported syntax: assume"),
        ]
        for text, frag in bad_cases:
            with self.subTest(spec=text):
                with self.assertRaises(XrySpecError) as cm:
                    bc.parse_spec(text)
                self.assertIn(frag, str(cm.exception))

    def test_mutator_deletes_assume_identically_to_rule(self):
        necessary = (
            "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\n"
            "assume not b\naction flip: true => havoc(b)\nforbid b\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "nec.xry"
            p.write_text(necessary)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ok = mutator.run_meta_verification(p)
            out = buf.getvalue()
            self.assertTrue(ok, out)
            self.assertIn("PASS (caught): 'nec.xry:6: assume not b'", out)

            redundant = (
                "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\n"
                "assume not (a and b)\ntrans next.a -> a\ntrans next.b -> a\nforbid b\n"
            )
            p_red = Path(td) / "red.xry"
            p_red.write_text(redundant)
            proc = run_cli("meta", str(p_red))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("WARN (redundant or weak check -> VERIFIED): 'red.xry:6: assume not (a and b)'", proc.stdout)

    def test_domain_tv_validates_assume(self):
        sem = {
            "mode": "bmc",
            "horizon": 1,
            "vars": [{"name": "a", "kind": "bool"}, {"name": "b", "kind": "bool"}],
            "init": ["and", ["cur", "a", False], ["cur", "b", False]],
            "assume": ["or", ["not", ["cur", "a", True]], ["cur", "b", False]],
            "transitions": [
                {
                    "name": "go",
                    "rel": ["and", ["next", "a", True], ["==", ["cur", "b"], ["next", "b"]]],
                }
            ],
            "bad": ["and", ["cur", "a", True], ["cur", "b", True]],
        }
        xry_ok = (
            "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\n"
            "assume a -> not b\naction go: true => next.a\nforbid a and b\n"
        )
        tv_ok = _tv_check(sem, xry_ok)
        self.assertEqual(tv_ok.status, domain_tv.TV_PASS, tv_ok.reason)

        xry_bad = xry_ok.replace("assume a -> not b\n", "")
        tv_bad = _tv_check(sem, xry_bad)
        self.assertEqual(tv_bad.status, domain_tv.TV_FAIL)
        self.assertIn("obligation Assume", tv_bad.reason)


@requires_cadical
@requires_kernel
class InvariantDirectiveTest(unittest.TestCase):
    """Item 2: `invariant <expr>` desugars to `forbid not (<expr>)` in safety modes and fails in LTL modes."""

    def test_invariant_bmc_and_induction_verified_violation_and_cti(self):
        bmc_safe = (
            "mode bmc\nsteps 3\nint x 0..3\ninit x == 0\n"
            "action inc: x < 2 => next.x == x + 1\n"
            "action stay: x == 2 => unchanged(x)\n"
            "invariant x <= 2\n"
        )
        self.assertEqual(runner.verify_text(bmc_safe).status, "VERIFIED")

        bmc_viol = bmc_safe.replace("invariant x <= 2", "invariant x < 2")
        res_v = runner.verify_text(bmc_viol)
        self.assertEqual(res_v.status, "VIOLATION")
        self.assertEqual(res_v.trace[-1]["x"], 2)

        # k-induction: non-inductive alone -> INCONCLUSIVE; strengthened with second invariant -> VERIFIED
        ind_weak = (
            "mode induction\nsteps 1\nvar armed\nvar fired\n"
            "init not armed and not fired\n"
            "trans next.armed -> armed\ntrans next.fired -> armed\n"
            "invariant not fired\n"
        )
        self.assertEqual(runner.verify_text(ind_weak).status, "INCONCLUSIVE")
        self.assertEqual(runner.verify_text(ind_weak + "invariant not armed\n").status, "VERIFIED")

        # Mixing `invariant` and `forbid`
        mixed = (
            "mode induction\nsteps 1\nint c 0..2\nvar ok\ninit c == 0 and ok\n"
            "action bump: c < 2 and ok => next.c == c + 1\n"
            "invariant ok\nforbid c == 2 and not ok\n"
        )
        self.assertEqual(runner.verify_text(mixed).status, "VERIFIED")

    def test_invariant_rejected_in_ltl_and_invalid_forms(self):
        for mode in ("ltl", "ltl_complete"):
            with self.subTest(mode=mode):
                with self.assertRaises(XrySpecError) as cm:
                    bc.parse_spec(f"mode {mode}\nsteps 2\nvar a\ninvariant a\neventually a\n")
                self.assertIn("line 4:", str(cm.exception))
                self.assertIn("`invariant` is a safety property", str(cm.exception))

        for bad, frag in (
            ("var a\ninvariant next.a\n", "not in `invariant`"),
            ("var a\ninvariant unchanged(a)\n", "not in `invariant`"),
            ("var a\ninvariant havoc(a)\n", "not in `invariant`"),
            ("var a\ninvariant\n", "Unsupported syntax: invariant"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(XrySpecError) as cm2:
                    bc.parse_spec(bad)
                self.assertIn(frag, str(cm2.exception))

    def test_domain_tv_with_invariant(self):
        sem = {
            "mode": "induction",
            "horizon": 1,
            "vars": [{"name": "a", "kind": "bool"}, {"name": "b", "kind": "bool"}],
            "init": ["and", ["cur", "a", True], ["cur", "b", False]],
            "assume": True,
            "transitions": [
                {
                    "name": "keep",
                    "rel": ["and", ["==", ["cur", "a"], ["next", "a"]], ["==", ["cur", "b"], ["next", "b"]]],
                }
            ],
            "bad": ["not", ["and", ["cur", "a", True], ["not", ["cur", "b", True]]]],
        }
        xry = (
            "mode induction\nsteps 1\nvar a\nvar b\ninit a and not b\n"
            "action keep: true => unchanged(a, b)\ninvariant a and not b\n"
        )
        tv = _tv_check(sem, xry)
        self.assertEqual(tv.status, domain_tv.TV_PASS, tv.reason)


@requires_cadical
@requires_kernel
class HavocActionEffectTest(unittest.TestCase):
    """Item 3: `havoc(v1[, v2, ...])` inside `action` `<effect>`."""

    def test_havoc_framing_across_bmc_induction_and_ltl_complete(self):
        # BMC: havoced bool/enum/int explore full domains while `kept` stays framed
        bmc_base = (
            "mode bmc\nsteps 1\n"
            "var b\nenum st = idle | busy | err\nint c -1..2\nvar kept\n"
            "init not b and st==idle and c==0 and kept\n"
            "action step: true => havoc(b, st, c)\n"
        )
        self.assertEqual(runner.verify_text(bmc_base + "invariant kept\n").status, "VERIFIED")
        viol = runner.verify_text(bmc_base + "forbid b and st==err and c==-1\n")
        self.assertEqual(viol.status, "VIOLATION")
        self.assertEqual(viol.trace[-1], {"b": True, "st": "err", "c": -1, "kept": True})

        # Induction: havocing `c, st` only while `locked` preserves `not locked -> (c==0 and st==idle)`
        ind_safe = (
            "mode induction\nsteps 1\nvar locked\nint c 0..3\nenum st = idle | active\n"
            "init not locked and c == 0 and st == idle\n"
            "action lock: not locked => next.locked and havoc(c, st)\n"
            "action spin: locked => havoc(c, st)\n"
            "action unlock: locked => not next.locked and next.c == 0 and next.st == idle\n"
            "invariant not locked -> (c == 0 and st == idle)\n"
        )
        self.assertEqual(runner.verify_text(ind_safe).status, "VERIFIED")
        ind_bad = ind_safe.replace("action spin: locked => havoc(c, st)", "action spin: true => havoc(c, st)")
        self.assertEqual(runner.verify_text(ind_bad).status, "VIOLATION")

        # ltl_complete: nondeterministic havoc + strong fairness on recovery action
        ltl_safe = (
            "mode ltl_complete\nsteps 8\nvar noisy\nvar done\n"
            "init not noisy and not done\n"
            "action jitter: not done => havoc(noisy)\n"
            "action finish: noisy and not done => next.done and not next.noisy\n"
            "action stay: done => unchanged(noisy, done)\n"
            "fair done or next.noisy\n"
            "strong_fair finish\n"
            "eventually done\n"
        )
        self.assertEqual(runner.verify_text(ltl_safe).status, "VERIFIED")
        ltl_unfair = ltl_safe.replace("strong_fair finish\n", "")
        self.assertEqual(runner.verify_text(ltl_unfair).status, "VIOLATION")

    def test_havoc_errors_outside_action_effect_and_bad_arguments(self):
        header = "mode bmc\nsteps 1\nvar x\nenum e = a | b\nint n 0..1\n"
        bad_cases = [
            (header + "init havoc(x)\nforbid x\n", "only allowed in an `action` effect (not in `init`)"),
            (header + "rule havoc(x)\nforbid x\n", "only allowed in an `action` effect (not in `rule`)"),
            (header + "assume havoc(x)\nforbid x\n", "only allowed in an `action` effect (not in `assume`)"),
            (header + "trans havoc(x)\nforbid x\n", "only allowed in an `action` effect (not in `trans`)"),
            (header + "action a: havoc(x) => next.x\nforbid x\n", "not in `action a guard`"),
            (header + "forbid havoc(x)\n", "only allowed in an `action` effect (not in `forbid`)"),
            (header + "invariant havoc(x)\n", "only allowed in an `action` effect (not in `invariant`)"),
            ("mode ltl\nsteps 1\nvar x\neventually havoc(x)\n", "not in `eventually`"),
            ("mode ltl\nsteps 1\nvar x\nalways_eventually havoc(x) -> x\n", "not in `always_eventually`"),
            ("mode ltl\nsteps 1\nvar x\nfair havoc(x)\neventually x\n", "not in `fair`"),
            ("mode ltl\nsteps 1\nvar x\nweak_fair x -> havoc(x)\neventually x\n", "not in `weak_fair`"),
            ("mode ltl\nsteps 1\nvar x\nstrong_fair x -> havoc(x)\neventually x\n", "not in `strong_fair`"),
            (header + "action a: true => havoc()\nforbid x\n", "`havoc(...)` requires at least one variable name"),
            (header + "action a: true => havoc(next.x)\nforbid x\n", "without `next.` inside `havoc(...)`"),
            (header + "action a: true => havoc(ghost)\nforbid x\n", "Undeclared variable 'ghost' in `havoc(...)`"),
            (header + "action a: true => havoc(true)\nforbid x\n", "Invalid variable name 'true' in `havoc(...)`"),
            (header + "action a: true => havoc(x,)\nforbid x\n", "Trailing comma in `havoc(...)`"),
            (header + "action a: true => unchanged(x) and havoc(x)\nforbid x\n", "Conflicting `unchanged` and `havoc`"),
            (header + "action a: true => havoc(e) and unchanged(e)\nforbid x\n", "Conflicting `unchanged` and `havoc`"),
            ("var havoc\nforbid true\n", "reserved word"),
            ("enum s = a | havoc\nforbid s==a\n", "reserved word"),
            ("var x\naction havoc: true => next.x\nforbid x\n", "reserved word"),
            # Nested/negated/non-conjunctive havoc in action effect must be rejected
            (
                header + "action a: true => not havoc(x)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => not not havoc(x)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => not not not havoc(x)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => next.x and not not havoc(e)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => not not (next.x and havoc(e))\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => next.x or havoc(e)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => havoc(x) or next.x\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => havoc(x) -> next.x\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => next.x -> havoc(e)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => next.x <-> havoc(e)\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => not (next.x and havoc(e))\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (
                header + "action a: true => (next.x and havoc(e)) or next.n == 0\nforbid x\n",
                "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            ),
            (header + "action a: true => x == havoc\nforbid x\n", "Reserved word 'havoc'"),
            (header + "action a: true => havoc == x\nforbid x\n", "Expected `(`, got '=='"),
        ]
        for text, frag in bad_cases:
            with self.subTest(frag=frag, text=text):
                with self.assertRaises(XrySpecError) as cm:
                    bc.parse_spec(text)
                self.assertIn(frag, str(cm.exception))

        # Positive top-level conjunction forms (including parenthesized conjuncts) remain valid,
        # and CLI rejects `not havoc(x)` / `a or havoc(x)` with exit 2.
        valid_conj = (
            "mode bmc\nsteps 1\nvar x\nenum e = a | b\nint n 0..1\n"
            "init not x and e==a and n==0\n"
            "action step: true => (havoc(x)) and ((not not next.e==b) and havoc(n))\n"
            "forbid x and e==b and n==1\n"
        )
        self.assertEqual(runner.verify_text(valid_conj).status, "VIOLATION")

        with tempfile.TemporaryDirectory() as td:
            for idx, bad_eff in enumerate(("not havoc(x)", "not not havoc(x)", "next.x or havoc(x)")):
                p = Path(td) / f"bad_havoc_{idx}.xry"
                p.write_text(f"mode bmc\nsteps 1\nvar x\ninit not x\naction a: true => {bad_eff}\nforbid x\n")
                proc = run_cli("check", str(p))
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("[xiryu] SPEC ERROR:", proc.stderr)

    def test_domain_tv_with_havoc_and_expr_reader(self):
        sem = {
            "mode": "bmc",
            "horizon": 2,
            "vars": [
                {"name": "b", "kind": "bool"},
                {"name": "st", "kind": "enum", "values": ["idle", "busy"]},
                {"name": "c", "kind": "int", "values": [0, 1, 2]},
                {"name": "kept", "kind": "bool"},
            ],
            "init": ["and", ["cur", "b", False], ["cur", "st", "idle"], ["cur", "c", 0], ["cur", "kept", True]],
            "assume": True,
            "transitions": [
                {
                    "name": "scramble",
                    "rel": ["and", ["havoc", "b", "st", "c"], ["==", ["cur", "kept"], ["next", "kept"]]],
                }
            ],
            "bad": ["cur", "kept", False],
        }
        xry_ok = (
            "mode bmc\nsteps 2\nvar b\nenum st = idle | busy\nint c 0..2\nvar kept\n"
            "init not b and st==idle and c==0 and kept\n"
            "action scramble: true => havoc(b, st, c)\n"
            "forbid not kept\n"
        )
        tv_ok = _tv_check(sem, xry_ok)
        self.assertEqual(tv_ok.status, domain_tv.TV_PASS, tv_ok.reason)

        # Forgetting `c` in `.xry` `havoc(...)` frames `c` and fails `Trans(scramble)` obligation
        xry_missing_c = xry_ok.replace("havoc(b, st, c)", "havoc(b, st)")
        tv_fail = _tv_check(sem, xry_missing_c)
        self.assertEqual(tv_fail.status, domain_tv.TV_FAIL)
        self.assertIn("Trans(scramble)", tv_fail.reason)


@requires_cadical
@requires_kernel
class VarAndEnumEqualityTest(unittest.TestCase):
    """Item 4: `enum ==/!= enum` and `var ==/!= var` comparisons."""

    def test_bool_var_equality_inequality_and_framing(self):
        # `a == next.b` modifies `b` while framing `a`!
        spec_copy = (
            "mode induction\nsteps 1\nvar a\nvar b\n"
            "init a and not b\n"
            "action sync: a != b => a == next.b\n"
            "action hold: a == b => unchanged(a, b)\n"
            "invariant a\n"
        )
        self.assertEqual(runner.verify_text(spec_copy).status, "VERIFIED")
        # After 1 step in BMC, `b` becomes True (`a == b`)
        reach = runner.verify_text(spec_copy.replace("mode induction", "mode bmc").replace("invariant a", "forbid a == b"))
        self.assertEqual(reach.status, "VIOLATION")
        self.assertEqual(reach.trace[-1], {"a": True, "b": True})

        # Toggle via `next.a != a` and precedence `not a == b` <-> `a != b`
        prec = (
            "mode bmc\nsteps 2\nvar a\nvar b\ninit a and not b\n"
            "action flip: true => next.a != a and next.b != b\n"
            "invariant (not a == b) and (a != b)\n"
        )
        self.assertEqual(runner.verify_text(prec).status, "VERIFIED")

    def test_enum_equality_inequality_across_modes(self):
        # SoD style: two enum slots over the exact same value tuple
        sod_safe = (
            "mode induction\nsteps 1\n"
            "enum author = alice | bob | carol\n"
            "enum reviewer = alice | bob | carol\n"
            "var approved\n"
            "init author==alice and reviewer==bob and not approved\n"
            "action reassign: not approved => havoc(reviewer)\n"
            "action approve: not approved and reviewer != author => next.approved\n"
            "action stay: approved => unchanged(author, reviewer, approved)\n"
            "invariant approved -> author != reviewer\n"
        )
        self.assertEqual(runner.verify_text(sod_safe).status, "VERIFIED")

        sod_bug = sod_safe.replace("reviewer != author", "true")
        res_bug = runner.verify_text(sod_bug.replace("mode induction\nsteps 1", "mode bmc\nsteps 2"))
        self.assertEqual(res_bug.status, "VIOLATION")
        self.assertEqual(res_bug.trace[-1]["author"], res_bug.trace[-1]["reviewer"])
        self.assertTrue(res_bug.trace[-1]["approved"])

        # Copy enum across step (`e1 == next.e2`) + single-value enum edge case + LTL mode
        ltl_sync = (
            "mode ltl_complete\nsteps 2\n"
            "enum leader = n1 | n2\nenum follower = n1 | n2\nenum unit = solo\n"
            "init leader==n1 and follower==n2\n"
            "assume unit == unit\n"
            "action sync: follower != leader => leader == next.follower\n"
            "action idle: follower == leader => unchanged(leader, follower, unit)\n"
            "weak_fair sync\n"
            "eventually follower == leader\n"
        )
        self.assertEqual(runner.verify_text(ltl_sync).status, "VERIFIED")

    def test_mismatched_enums_and_cross_kind_comparisons_rejected(self):
        bad_cases = [
            # Different enum value sets
            ("enum a = x | y\nenum b = x | z\nforbid a == b\n", "enum value sets do not match"),
            ("enum a = x | y\nenum b = x | y | z\nforbid a != b\n", "enum value sets do not match"),
            # Different tuple order
            ("enum a = x | y\nenum b = y | x\nforbid a == b\n", "enum value sets do not match"),
            # Cross-kind
            ("var a\nenum b = x | y\nforbid a == b\n", "Cannot compare boolean `var` 'a' with enum 'b'"),
            ("enum a = x | y\nvar b\nforbid a == b\n", "Cannot compare enum 'a' with bool 'b'"),
            ("var a\nint b 0..1\nforbid a != b\n", "Cannot compare boolean `var` 'a' with int 'b'"),
            ("enum a = x | y\nint b 0..1\nforbid a == b\n", "Cannot compare enum 'a' with int 'b'"),
            ("int a 0..1\nvar b\nforbid a == b\n", "only supported on `int` variables, not bool 'b'"),
            ("int a 0..1\nenum b = x | y\nforbid a == b\n", "only supported on `int` variables, not enum 'b'"),
            # Boolean compared to literal / undeclared / next outside trans
            ("var a\nforbid a == true\n", "Reserved word 'true'"),
            ("var a\nforbid a == ghost\n", "Undeclared variable 'ghost'"),
            ("var a\nvar b\ninit a == next.b\nforbid a\n", "not in `init`"),
            ("enum a = x | y\nenum b = x | y\nrule a == next.b\nforbid a==x\n", "not in `rule`"),
        ]
        for text, frag in bad_cases:
            with self.subTest(frag=frag, text=text):
                with self.assertRaises(XrySpecError) as cm:
                    bc.parse_spec(text)
                self.assertIn(frag, str(cm.exception))

    def test_domain_tv_with_var_and_enum_comparisons(self):
        sem = {
            "mode": "bmc",
            "horizon": 1,
            "vars": [
                {"name": "p", "kind": "bool"},
                {"name": "q", "kind": "bool"},
                {"name": "e1", "kind": "enum", "values": ["r", "g", "b"]},
                {"name": "e2", "kind": "enum", "values": ["r", "g", "b"]},
            ],
            "init": ["and", ["==", ["cur", "p"], ["cur", "q"]], ["!=", ["cur", "e1"], ["cur", "e2"]]],
            "assume": True,
            "transitions": [
                {
                    "name": "align",
                    "rel": [
                        "and",
                        ["!=", ["next", "p"], ["cur", "p"]],
                        ["==", ["next", "q"], ["cur", "q"]],
                        ["==", ["next", "e1"], ["cur", "e1"]],
                        ["==", ["next", "e2"], ["cur", "e1"]],
                    ],
                }
            ],
            "bad": ["and", ["!=", ["cur", "p"], ["cur", "q"]], ["==", ["cur", "e1"], ["cur", "e2"]]],
        }
        xry = (
            "mode bmc\nsteps 1\nvar p\nvar q\n"
            "enum e1 = r | g | b\nenum e2 = r | g | b\n"
            "init p == q and e1 != e2\n"
            "action align: true => next.p != p and next.e2 == e1\n"
            "forbid p != q and e1 == e2\n"
        )
        tv = _tv_check(sem, xry)
        self.assertEqual(tv.status, domain_tv.TV_PASS, tv.reason)

        # Mismatched Side B `==` raises SemanticsError
        bad_sem = json.loads(json.dumps(sem))
        bad_sem["init"] = ["==", ["cur", "p"], ["cur", "e1"]]
        with self.assertRaises(domain_tv.SemanticsError):
            domain_tv.parse_semantics(bad_sem)


@requires_cadical
@requires_kernel
class SymmetricIntBoundsTest(unittest.TestCase):
    """Item 5: Symmetric out-of-range check for any direct bare-int vs literal comparison."""

    def test_all_ops_lhs_and_rhs_current_and_next_rejected_out_of_range(self):
        ops = ("==", "!=", "<", "<=", ">", ">=")
        # Unsigned 0..4: out-of-range constants -1, -5, 5, 10
        for op in ops:
            for c in (-5, -1, 5, 10):
                for expr in (
                    f"n {op} {c}",
                    f"{c} {op} n",
                    f"({c} {op} n)",
                    f"((n) {op} {c})",
                    f"(({c}) {op} n)",
                ):
                    with self.subTest(decl="0..4", expr=expr):
                        with self.assertRaises(XrySpecError) as cm:
                            bc.parse_spec(f"int n 0..4\nforbid {expr}\n")
                        self.assertIn(f"'{c}' is not a declared value of int 'n'", str(cm.exception))
                for next_expr in (f"next.n {op} {c}", f"{c} {op} next.n"):
                    with self.subTest(decl="0..4", expr=next_expr):
                        with self.assertRaises(XrySpecError) as cm2:
                            bc.parse_spec(f"steps 1\nint n 0..4\ntrans {next_expr}\nforbid n == 0\n")
                        self.assertIn(f"'{c}' is not a declared value of int 'n'", str(cm2.exception))

        # Signed negative -3..-1: out-of-range constants -4, 0, 1
        for op in ops:
            for c in (-4, 0, 1):
                for expr in (f"m {op} {c}", f"{c} {op} m"):
                    with self.subTest(decl="-3..-1", expr=expr):
                        with self.assertRaises(XrySpecError) as cm3:
                            bc.parse_spec(f"int m -3..-1\nforbid {expr}\n")
                        self.assertIn(f"'{c}' is not a declared value of int 'm'", str(cm3.exception))

    def test_in_range_boundaries_and_arithmetic_expressions_accepted(self):
        spec = (
            "mode bmc\nsteps 2\n"
            "int n 0..4\nint m -2..0\n"
            "init 0 == n and m == -2\n"
            "assume 0 <= n and 4 >= n and -2 <= m and 0 >= m\n"
            "action step: 4 > n and m < 0 => next.n == n + 1 and next.m == m + 1\n"
            "action done: 4 == n or 0 == m => unchanged(n, m)\n"
            "forbid n + 1 == 6 or 6 == n + 1 or n + m < -2\n"
        )
        self.assertEqual(runner.verify_text(spec).status, "VERIFIED")


@requires_cadical
@requires_kernel
class TrailingCommentTest(unittest.TestCase):
    """Item 6: Trailing `# ...` comments across `.xry`, `include`, and `mutator`, preserving security checks."""

    def test_trailing_comments_across_all_directives_and_include(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "defs.xry").write_text(
                "var active # boolean state\n"
                "enum phase = init_p | work_p | done_p # lifecycle phases\n"
                "int retries 0..2 # bounded counter\n",
                encoding="utf-8",
            )
            main_safety = (
                "mode induction # unbounded k-induction\n"
                "steps 1 # 1-inductive\n"
                "include defs.xry # shared declarations\n"
                "init not active and phase==init_p and retries==0 # initial state\n"
                "rule phase==done_p -> not active # rule comment\n"
                "assume retries <= 2 # assume comment\n"
                "action start: phase==init_p => next.phase==work_p and next.active # colon: and => in comment!\n"
                "action retry: phase==work_p and retries < 2 => next.retries == retries + 1 # bump\n"
                "action finish: phase==work_p => next.phase==done_p and not next.active # complete\n"
                "action idle: phase==done_p => unchanged(active, phase, retries) # stutter\n"
                "forbid phase==done_p and active # safety 1\n"
                "invariant retries <= 2 # safety 2\n"
            )
            (root / "safety.xry").write_text(main_safety, encoding="utf-8")
            proc = run_cli("check", str(root / "safety.xry"))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout), "VERIFIED")

            main_ltl = (
                "mode ltl_complete # liveness mode\r\n"
                "steps 4\t# tab before comment\r\n"
                "include defs.xry # reuse defs\r\n"
                "init not active and phase==init_p and retries==0 # start\r\n"
                "action start: phase==init_p => next.phase==work_p and next.active # go\r\n"
                "action finish: phase==work_p => next.phase==done_p and not next.active # end\r\n"
                "action stay: phase==done_p => unchanged(active, phase, retries) # loop\r\n"
                "weak_fair start # wf comment\r\n"
                "strong_fair finish # sf comment\r\n"
                "fair true # justice comment\r\n"
                "eventually phase==done_p # goal\r\n"
                "always_eventually phase==work_p -> phase==done_p # response\r\n"
            )
            (root / "live.xry").write_text(main_ltl, encoding="utf-8", newline="")
            proc_ltl = run_cli("check", str(root / "live.xry"))
            self.assertEqual(proc_ltl.returncode, 0, proc_ltl.stdout + proc_ltl.stderr)
            self.assertEqual(result_line(proc_ltl.stdout), "VERIFIED")

    def test_mutator_with_trailing_comments_on_assume_rule_trans_action_and_fair(self):
        crisp_meta = (
            "mode bmc # mode\n"
            "steps 1 # horizon\n"
            "var ok # ok flag\n"
            "var bad # bad flag\n"
            "init not bad # ok unconstrained without assume\n"
            "assume ok # necessary assume with comment\n"
            "action trig: not ok => next.bad # comment with : and => inside\n"
            "action safe: true => unchanged(ok, bad) # guard is true: must not mutate\n"
            "forbid bad # property\n"
        )
        ltl_meta = (
            "mode ltl # liveness\n"
            "steps 2 # bound\n"
            "var done # goal\n"
            "init not done # start\n"
            "action finish: true => next.done # reach goal\n"
            "action idle: true => unchanged(done) # stutter\n"
            "weak_fair finish # fairness with trailing comment\n"
            "eventually done # property\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "commented.xry"
            p.write_text(crisp_meta)
            proc = run_cli("meta", str(p))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("PASS (caught): 'commented.xry:6: assume ok'", proc.stdout)
            self.assertIn("PASS (caught): 'commented.xry:7: action trig: not ok => next.bad  [guard -> true]'", proc.stdout)
            self.assertNotIn("action safe", proc.stdout)

            p_ltl = Path(td) / "ltl_commented.xry"
            p_ltl.write_text(ltl_meta)
            proc_ltl = run_cli("meta", str(p_ltl))
            self.assertEqual(proc_ltl.returncode, 0, proc_ltl.stdout + proc_ltl.stderr)
            self.assertIn("PASS (caught): 'ltl_commented.xry:7: weak_fair finish'", proc_ltl.stdout)

    def test_security_control_chars_inside_trailing_comments_still_rejected(self):
        for sep in ("\u2028", "\u2029", "\x0c", "\x0b", "\x1c", "\x1d", "\x1e", "\x85", "\x00", "\x1b", "\x7f"):
            with self.subTest(sep=hex(ord(sep))):
                text = f"steps 1\nvar a # harmless comment{sep}assume not a\ninit a\nforbid a\n"
                with self.assertRaises(XrySpecError) as cm:
                    bc.parse_spec(text)
                self.assertIn("line 2:", str(cm.exception))
                self.assertIn("is not allowed", str(cm.exception))

        # Empty directive before `#` still errors at exact line
        for bad_line, line_no in (
            ("var a\nrule # missing expr\nforbid a\n", 2),
            ("include # missing path\n", 1),
            ("var # missing name\nforbid true\n", 1),
        ):
            with self.subTest(bad_line=bad_line):
                with self.assertRaises(XrySpecError) as cm2:
                    bc.parse_spec(bad_line)
                self.assertIn(f"line {line_no}:", str(cm2.exception))

    def test_include_requires_whitespace_before_trailing_hash_comment(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Even if a decoy file named `foo` exists on disk, `include foo#bar.xry` MUST fail
            # rather than stripping `#bar.xry` and silently loading `foo`!
            (root / "foo").write_text("var a\ninit not a\n")
            (root / "foo.xry").write_text("var a\ninit not a\n")

            for bad_inc in (
                "include foo#bar.xry\nforbid a\n",
                "include foo#bar.xry # trailing comment\nforbid a\n",
                "include#foo.xry\nforbid a\n",
            ):
                with self.subTest(bad_inc=bad_inc):
                    p_bad = root / "main_bad.xry"
                    p_bad.write_text(bad_inc)
                    with self.assertRaises(XrySpecError) as cm:
                        bc.parse_spec(bad_inc, base_dir=root, source_name="main_bad.xry")
                    self.assertIn("invalid '#' in include path; separate trailing comments with whitespace", str(cm.exception))
                    proc = run_cli("check", str(p_bad))
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIn("[xiryu] SPEC ERROR:", proc.stderr)

            # Whitespace before `#` works (` ` or `\t`)
            for sep in (" ", "\t"):
                p_ok = root / "main_ok.xry"
                p_ok.write_text(f"mode bmc\nsteps 0\ninclude foo.xry{sep}# trailing#comment\nforbid a\n")
                proc_ok = run_cli("check", str(p_ok))
                self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
                self.assertEqual(result_line(proc_ok.stdout), "VERIFIED")


if __name__ == "__main__":
    unittest.main()
