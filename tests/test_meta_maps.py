"""`xiryu meta` on `.xry` specs with finite maps and sets (Issue #119 PR-B; design
docs/proposals/finite-data-structures.md §5 rows `meta` and `派生 Spec`, §3.6).

Mutations are made from the source lines (before expansion): one `[guard -> true]` per indexed-action
declaration, none on a `map` / `set` line. Action reachability is checked per instance. Every name
in the output is public (`m[key]`, `a(key)`). The expected values below are enumerated by hand from
the unexpanded specs, not taken from the product's tables.

These tests go through `xiryu.py`, so they run the Python path under `XIRYU_NO_RUST_FORGE=1` and the
Rust path under `XIRYU_REQUIRE_RUST_FORGE=1`; tests/test_rust_meta_parity.py compares the two.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel, run_cli

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "xiryu-forge"))
import bmc_compiler as bc  # noqa: E402
import mutator  # noqa: E402
import runner  # noqa: E402

# Line numbers are 1-based and written next to each line, so the expectations can be read off the text.
LOCKS = (
    "mode bmc\n"  # 1
    "steps 3\n"  # 2
    "map locked : alice | bob | carol -> bool = false\n"  # 3  declaration with a default: no mutation
    "set seen : alice | bob | carol = {alice}\n"  # 4  declaration with a default: no mutation
    "var busy\n"  # 5
    "init not busy\n"  # 6
    "rule not locked[carol]\n"  # 7  deleted -> lock(carol) fires -> F2
    "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy and next.seen[k]\n"  # 8
    "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"  # 9
    "forbid locked[alice] and locked[bob]\n"  # 10 F1
    "forbid locked[carol]\n"  # 11 F2
)
LOCKS_ACTION_8 = "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy and next.seen[k]"
LOCKS_ACTION_9 = "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy"
# (label, status, violated properties). Line 7: without the rule, lock(carol) reaches `locked[carol]`.
# Line 8: guard true lets lock(bob) fire while alice holds the lock. Line 9: guard true lets unlock(bob)
# clear `busy` while alice holds it, then lock(bob) fires (3 steps).
LOCKS_WEAKENING = [
    ("locks.xry:7: rule not locked[carol]", "CAUGHT", ["F2"]),
    (f"locks.xry:8: {LOCKS_ACTION_8}  [guard -> true]", "CAUGHT", ["F1"]),
    (f"locks.xry:9: {LOCKS_ACTION_9}  [guard -> true]", "CAUGHT", ["F1"]),
]
# Per instance: the rule forbids `locked[carol]` in every state, so lock(carol) never fires and
# unlock(carol) is never enabled; the alice / bob instances fire within 3 steps.
LOCKS_DEAD = ["lock(carol)", "unlock(carol)"]
LOCKS_REACHABLE = ["lock(alice)", "lock(bob)", "unlock(alice)", "unlock(bob)"]
LOCKS_PUBLIC_ACTIONS = {f"{a}({k})" for a in ("lock", "unlock") for k in ("alice", "bob", "carol")}

# State-formula fairness on a set cell (design §3.6): `fair not req[a]` is what makes AE1 hold,
# so deleting it is caught; the guard mutations keep the fairness line and survive.
REQ = (
    "mode ltl\n"  # 1
    "steps 4\n"  # 2
    "set req : a | b = {}\n"  # 3
    "action raise(k in req): not req[k] => next.req[k]\n"  # 4
    "action serve(k in req): req[k] => not next.req[k]\n"  # 5
    "fair not req[a]\n"  # 6
    "always_eventually req[a] -> not req[a]\n"  # 7 AE1
)
REQ_WEAKENING = [
    ("req.xry:4: action raise(k in req): not req[k] => next.req[k]  [guard -> true]", "SURVIVED", []),
    ("req.xry:5: action serve(k in req): req[k] => not next.req[k]  [guard -> true]", "SURVIVED", []),
    ("req.xry:6: fair not req[a]", "CAUGHT", ["AE1"]),
]
# guard -> false: without raise nothing is ever enabled; without serve the run stops after raising
# both cells. Either way no infinite run is left, so the mutant is VACUOUS (not counted as support).
REQ_LIVENESS = [
    ("req.xry:4: action raise(k in req): not req[k] => next.req[k]  [guard -> false]", "VACUOUS"),
    ("req.xry:5: action serve(k in req): req[k] => not next.req[k]  [guard -> false]", "VACUOUS"),
]


def _meta(spec_name: str, text: str, *flags: str):
    with tempfile.TemporaryDirectory() as tmp:
        spec = Path(tmp) / spec_name
        spec.write_text(text, encoding="utf-8")
        out = Path(tmp) / "meta.json"
        r = run_cli("meta", *flags, "--json-out", str(out), str(spec))
        report = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
        return r, report


@requires_cadical
@requires_kernel
class MetaMapsTest(unittest.TestCase):
    def test_mutation_list_and_per_instance_reachability(self):
        r, rep = _meta("locks.xry", LOCKS, "--check-reachability", "--traceability")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # dead instances are warnings
        self.assertIsNotNone(rep, r.stdout + r.stderr)
        rows = [(w["label"], w["status"], w["violated_properties"]) for w in rep["weakening_mutants"]]
        self.assertEqual(rows, LOCKS_WEAKENING)
        labels = [w["label"] for w in rep["weakening_mutants"]]
        # One guard -> true per indexed-action declaration, not one per instance.
        self.assertEqual(sum(lb.startswith("locks.xry:8: ") for lb in labels), 1)
        self.assertEqual(sum(lb.startswith("locks.xry:9: ") for lb in labels), 1)
        # The map / set declaration lines (with their defaults) are never mutated.
        for lb in labels:
            self.assertFalse(lb.startswith(("locks.xry:3:", "locks.xry:4:")), lb)
        reach = rep["reachability"]
        self.assertEqual((reach["checked"], reach["steps"]), (True, 3))
        self.assertEqual(reach["dead_actions"], LOCKS_DEAD)
        self.assertEqual(reach["reachable_actions"], LOCKS_REACHABLE)
        self.assertTrue(set(reach["dead_actions"] + reach["reachable_actions"]) <= LOCKS_PUBLIC_ACTIONS)
        self.assertEqual(
            [ln for ln in r.stdout.splitlines() if "DEAD ACTION" in ln],
            [f"[meta]   WARN: DEAD ACTION (within 3 steps): {a} never fires" for a in LOCKS_DEAD],
        )
        self.assertEqual(
            [ln for ln in r.stdout.splitlines() if ln.startswith("[meta] PASS (caught): ")],
            [f"[meta] PASS (caught): '{lb}'" for lb, _, _ in LOCKS_WEAKENING],
        )

    def test_without_reachability_all_mutants_caught(self):
        r, rep = _meta("locks.xry", LOCKS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "[meta] Base spec: VERIFIED")

    def test_state_fairness_line_is_mutated_and_matters(self):
        r, rep = _meta("req.xry", REQ, "--check-properties", "--check-liveness-support", "--check-reachability")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        rows = [(w["label"], w["status"], w["violated_properties"]) for w in rep["weakening_mutants"]]
        self.assertEqual(rows, REQ_WEAKENING)
        self.assertEqual([(lv["label"], lv["status"]) for lv in rep["liveness_support"]], REQ_LIVENESS)
        # AE1's trigger `req[a]` is reached by raise(a) (the derived probe Spec of the antecedent check).
        self.assertEqual(
            [(s["label"], s["status"]) for s in rep["property_strengthening"]],
            [("AE1: always_eventually req[a] -> not req[a] [antecedent]", "REACHABLE")],
        )
        self.assertEqual(rep["reachability"]["reachable_actions"], ["raise(a)", "raise(b)", "serve(a)", "serve(b)"])
        self.assertEqual(rep["reachability"]["dead_actions"], [])

    def test_fairness_naming_an_indexed_action_is_a_spec_error(self):
        r, rep = _meta("req.xry", REQ.replace("fair not req[a]\n", "fair raise\n"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("SPEC ERROR", r.stdout + r.stderr)
        self.assertIsNone(rep)

    def test_oversized_base_spec_is_a_spec_error(self):
        big = "mode bmc\nsteps 1\nmap m : 0..1023 -> bool\nmap u : 0..1023 -> bool\naction set(k in m): not m[k] => next.m[k]\nforbid false\n"
        r, rep = _meta("big.xry", big)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("more than 4000000 CNF clauses", r.stdout + r.stderr)
        self.assertNotIn("@", r.stdout + r.stderr)
        self.assertIsNone(rep)


class DerivedSpecTest(unittest.TestCase):
    """The probe Spec of `check_antecedent_reachability` keeps the tables of the spec it was derived from."""

    def test_antecedent_probe_inherits_tables(self):
        base = bc.parse_spec(REQ)
        trig, _goal = base.always_eventuallies[0]
        seen = []

        class _Stop(Exception):
            pass

        def capture(spec):
            seen.append(spec)
            raise _Stop

        saved = runner.verify_spec
        runner.verify_spec = capture
        try:
            with self.assertRaises(_Stop):
                mutator.check_antecedent_reachability(base, trig)
        finally:
            runner.verify_spec = saved
        (probe,) = seen
        self.assertEqual(sorted(probe.public_names.values()),
                         sorted(["req[a]", "req[b]", "raise(a)", "raise(b)", "serve(a)", "serve(b)"]))
        self.assertEqual(probe.public_names, base.public_names)
        self.assertEqual(probe.maps, base.maps)
        self.assertEqual(probe.action_origins, base.action_origins)
        self.assertEqual(probe.init_origins, base.init_origins)
        self.assertEqual(probe.forbids, [trig])


class MutantSizeEstimateTest(unittest.TestCase):
    """A mutant over the size estimate is a SPEC ERROR status (classified UNDECIDED by meta), in public names."""

    def test_over_estimate_mutant_is_a_spec_error_status(self):
        big = "mode bmc\nsteps 1\nmap m : 0..1023 -> bool\nmap u : 0..1023 -> bool\naction set(k in m): true => next.m[k]\nforbid false\n"
        status, trace, loop = mutator._run_xry_text_with_depth(big, None)
        self.assertTrue(status.startswith("SPEC ERROR: "), status)
        self.assertIn("more than 4000000 CNF clauses", status)
        self.assertNotIn("@", status)
        self.assertEqual((trace, loop), (None, None))


if __name__ == "__main__":
    unittest.main()
