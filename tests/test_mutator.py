"""`meta` (mutation meta-verification) on specs with known redundant / necessary rules."""
import json
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel, run_cli

# `a` can never become true, so `rule not (a and b)` is deliberately redundant.
# Both `trans` lines are needed for `forbid b`.
REDUNDANT_SPEC = """mode bmc
steps 2
var a
var b
init not a
init not b
rule not (a and b)
trans next.a -> a
trans next.b -> a
forbid b
"""


@requires_cadical
@requires_kernel
class MutatorTest(unittest.TestCase):
    def meta(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.xry"
            p.write_text(text)
            proc = run_cli("meta", str(p))
            # the mutator must not touch the input file
            self.assertEqual(p.read_text(), text)
        return proc

    def test_redundant_rule_is_warned(self):
        proc = self.meta(REDUNDANT_SPEC)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "[meta] Base spec: VERIFIED",
                "[meta] WARN (redundant or weak check -> VERIFIED): 'spec.xry:7: rule not (a and b)'",
                "[meta] PASS (caught): 'spec.xry:8: trans next.a -> a'",
                "[meta] PASS (caught): 'spec.xry:9: trans next.b -> a'",
            ],
        )

    def test_all_necessary_rules_pass(self):
        proc = self.meta(REDUNDANT_SPEC.replace("rule not (a and b)\n", ""))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("PASS (caught)"), 2)
        self.assertNotIn("WARN", proc.stdout)

    def test_base_violation_fails_before_mutating(self):
        proc = run_cli("meta", "examples/poc_ltl/liveness_approval.xry")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("[meta] Base spec: VIOLATION", proc.stdout)
        self.assertIn("[meta] FAIL: Base spec must be VERIFIED before meta-check.", proc.stdout)
        self.assertNotIn("PASS", proc.stdout)

    def test_phase1_forbid_conjunct_split_int_boundary_and_allow_stronger(self):
        # 1. Reachable components -> strengthening caught as non-trivial (exit 0)
        reachable_spec = """mode bmc
steps 2
var approved
var paid
init not approved and not paid
action approve: true => next.approved and unchanged(paid)
action pay: approved => next.paid and unchanged(approved)
forbid paid and not approved
"""
        with tempfile.TemporaryDirectory() as td:
            p_ok = Path(td) / "ok.xry"
            p_ok.write_text(reachable_spec, encoding="utf-8")
            proc_ok = run_cli("meta", "--strengthen-properties", str(p_ok))
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            self.assertIn("PASS (property non-trivial)", proc_ok.stdout)

            # 2. Unreachable `paid` masked in default mode -> detected by --check-properties,
            #    and suppressed by `# meta:allow-stronger`.
            vacuous_spec = """mode bmc
steps 2
var approved
var paid
init approved and not paid
action stay: true => unchanged(approved, paid)
forbid paid and not approved
"""
            p_vac = Path(td) / "vac.xry"
            p_vac.write_text(vacuous_spec, encoding="utf-8")
            proc_vac = run_cli("meta", "--check-properties", str(p_vac))
            self.assertEqual(proc_vac.returncode, 1, proc_vac.stdout + proc_vac.stderr)
            self.assertIn("WARN (strengthened -> VERIFIED; vacuity/redundancy risk)", proc_vac.stdout)

            p_allow = Path(td) / "allow.xry"
            jp_allow = Path(td) / "allow.json"
            p_allow.write_text(
                vacuous_spec.replace("forbid paid and not approved", "# meta:allow-stronger: intentional impossibility\nforbid paid and not approved"),
                encoding="utf-8",
            )
            proc_allow = run_cli("meta", "--check-properties", "--json-out", str(jp_allow), str(p_allow))
            self.assertEqual(proc_allow.returncode, 0, proc_allow.stdout + proc_allow.stderr)
            self.assertIn("STRONGER (allowed)", proc_allow.stdout)
            allow_data = json.loads(jp_allow.read_text(encoding="utf-8"))
            self.assertIsNone(allow_data["properties"][0]["non_trivial"])
            self.assertEqual(allow_data["properties"][0]["non_trivial_status"], "waived")
            self.assertEqual(allow_data["traceability_scope"], "single_counterexample_witness")

            # 3. Integer boundary strengthening (in-domain & out-of-domain clamping)
            int_spec_vac = """mode bmc
steps 2
int x 0..3
init x==0
action step: x < 2 => next.x==x+1
action hold: x >= 2 => unchanged(x)
forbid x >= 3
"""
            p_int_vac = Path(td) / "int_vac.xry"
            p_int_vac.write_text(int_spec_vac, encoding="utf-8")
            proc_int = run_cli("meta", "--check-properties", str(p_int_vac))
            self.assertEqual(proc_int.returncode, 1, proc_int.stdout + proc_int.stderr)
            self.assertIn("x >= 3 -> x >= 2", proc_int.stdout)

            int_inv = """mode bmc
steps 1
int x 0..5
init x==0
action hold: true => unchanged(x)
invariant x <= 5
"""
            p_int_inv = Path(td) / "int_inv.xry"
            p_int_inv.write_text(int_inv, encoding="utf-8")
            proc_int_inv = run_cli("meta", "--check-properties", str(p_int_inv))
            self.assertEqual(proc_int_inv.returncode, 1, proc_int_inv.stdout + proc_int_inv.stderr)
            self.assertIn("x <= 5 -> x <= 4", proc_int_inv.stdout)

            # 4. Invariant implication split + `invariant not (A and B)` conjunct split
            inv_spec = """mode bmc
steps 2
var p
var q
init not p and q
action go: true => unchanged(p, q)
invariant p -> q
invariant not (p and not q)
"""
            p_inv = Path(td) / "inv_split.xry"
            p_inv.write_text(inv_spec, encoding="utf-8")
            proc_inv = run_cli("meta", "--check-properties", str(p_inv))
            self.assertEqual(proc_inv.returncode, 1, proc_inv.stdout + proc_inv.stderr)
            self.assertIn("[check antecedent reachable: p]", proc_inv.stdout)
            self.assertIn("[strengthen to: invariant q]", proc_inv.stdout)
            self.assertIn("[strengthen conjunct: invariant not (p)]", proc_inv.stdout)

            # Precedence safety: `invariant not p and q` is `(not p) and q`, must NOT mis-split as `not (p and q)`
            inv_prec = """mode bmc
steps 1
var p
var q
var gate
init not p and q and not gate
action go: gate => next.p and not next.q and unchanged(gate)
invariant not p and q
"""
            p_prec = Path(td) / "inv_prec.xry"
            p_prec.write_text(inv_prec, encoding="utf-8")
            proc_prec = run_cli("meta", "--check-properties", str(p_prec))
            self.assertEqual(proc_prec.returncode, 0, proc_prec.stdout + proc_prec.stderr)
            self.assertNotIn("strengthen conjunct: invariant not (p)", proc_prec.stdout)
            self.assertNotIn("strengthen conjunct: invariant not (q)", proc_prec.stdout)

    def test_phase1_always_eventually_antecedent_failure_and_trigger_weaken(self):
        unreached_trig = """mode ltl_complete
steps 4
var trig
var done
init not trig and not done
action idle: true => unchanged(trig, done)
always_eventually trig -> done
"""
        with tempfile.TemporaryDirectory() as td:
            p_ant = Path(td) / "ant.xry"
            p_ant.write_text(unreached_trig, encoding="utf-8")
            proc_ant = run_cli("meta", "--check-properties", str(p_ant))
            self.assertEqual(proc_ant.returncode, 1, proc_ant.stdout + proc_ant.stderr)
            self.assertIn("antecedent failure -> unreachable trigger", proc_ant.stdout)

            p_ant_allow = Path(td) / "ant_allow.xry"
            p_ant_allow.write_text(unreached_trig + "\n", encoding="utf-8")
            p_ant_allow.write_text(
                unreached_trig.replace("always_eventually trig -> done", "always_eventually trig -> done # meta:allow-stronger"),
                encoding="utf-8",
            )
            proc_allow = run_cli("meta", "--check-properties", str(p_ant_allow))
            self.assertEqual(proc_allow.returncode, 0, proc_allow.stdout + proc_allow.stderr)
            self.assertIn("STRONGER (allowed)", proc_allow.stdout)

            # Reachable compound trigger where removing either conjunct exposes non-responding state
            live_trig = """mode ltl_complete
steps 4
var t1
var t2
var done
init not t1 and not t2 and not done
action set_t1: true => next.t1 and unchanged(t2, done)
action set_t2: true => unchanged(t1) and next.t2 and unchanged(done)
action finish: t1 and t2 => unchanged(t1, t2) and next.done
action stay: true => unchanged(t1, t2, done)
weak_fair finish
always_eventually t1 and t2 -> done
"""
            p_live = Path(td) / "live_trig.xry"
            jp_live = Path(td) / "live_trig.json"
            p_live.write_text(live_trig, encoding="utf-8")
            proc_live = run_cli("meta", "--check-properties", "--json-out", str(jp_live), str(p_live))
            self.assertIn("PASS (property non-trivial): 'AE1: always_eventually t1 and t2 -> done [antecedent reachable]'", proc_live.stdout)
            self.assertIn("PASS (property non-trivial): 'AE1 (always_eventually t1 and t2 -> done) [drop trigger conjunct: t1]'", proc_live.stdout)
            self.assertIn("PASS (property non-trivial): 'AE1 (always_eventually t1 and t2 -> done) [drop trigger conjunct: t2]'", proc_live.stdout)
            live_data = json.loads(jp_live.read_text(encoding="utf-8"))
            self.assertTrue(live_data["property_strengthening"])
            self.assertTrue(all(c["status"] in ("NON_TRIVIAL", "REACHABLE") for c in live_data["property_strengthening"]))
            self.assertTrue(live_data["properties"][0]["non_trivial"])

    def test_phase2_bidirectional_traceability_and_json_report(self):
        multi_spec = """mode bmc
steps 2
var a
var b
var ga
var gb
init not a and not b and not ga and not gb
action step_a: ga => next.a and unchanged(b, ga, gb)
action step_b: gb => next.b and unchanged(a, ga, gb)
forbid a
forbid b
"""
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "trace.xry"
            jp = Path(td) / "report.json"
            sp.write_text(multi_spec, encoding="utf-8")
            proc = run_cli("meta", "--check-properties", "--traceability", "--json-out", str(jp), str(sp))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Traceability (Constraint -> Witnessed Violated Requirements):", proc.stdout)
            self.assertIn("Traceability (Requirement -> Witnessed Protecting Constraints & Non-Triviality):", proc.stdout)
            data = json.loads(jp.read_text(encoding="utf-8"))
            self.assertEqual(data["base_status"], "VERIFIED")
            self.assertEqual(data["traceability_scope"], "single_counterexample_witness")
            self.assertEqual([p["id"] for p in data["properties"]], ["F1", "F2"])
            by_id = {p["id"]: p for p in data["properties"]}
            self.assertIsNone(by_id["F1"]["non_trivial"])
            self.assertEqual(by_id["F1"]["non_trivial_status"], "not_checked")
            self.assertTrue(any("step_a" in lbl for lbl in by_id["F1"]["protecting_constraints"]))
            self.assertTrue(any("step_b" in lbl for lbl in by_id["F2"]["protecting_constraints"]))

            # Traceability for E (eventually) and AE (always_eventually)
            ltl_trace = """mode ltl_complete
steps 3
var trig
var goal
init trig and not goal
action idle: true => unchanged(trig, goal) # meta:allow-redundant
action step: true => next.trig and next.goal
weak_fair step
eventually goal
always_eventually trig -> goal
"""
            lp = Path(td) / "ltl_trace.xry"
            ljp = Path(td) / "ltl_trace.json"
            lp.write_text(ltl_trace, encoding="utf-8")
            p_ltl = run_cli("meta", "--traceability", "--json-out", str(ljp), str(lp))
            self.assertEqual(p_ltl.returncode, 0, p_ltl.stdout + p_ltl.stderr)
            ltl_data = json.loads(ljp.read_text(encoding="utf-8"))
            self.assertEqual([p["id"] for p in ltl_data["properties"]], ["E1", "AE1"])
            by_ltl = {p["id"]: p for p in ltl_data["properties"]}
            self.assertTrue(any("weak_fair step" in lbl for lbl in by_ltl["E1"]["protecting_constraints"]))
            self.assertTrue(any("weak_fair step" in lbl for lbl in by_ltl["AE1"]["protecting_constraints"]))

    def test_phase3_liveness_support_and_raw_action_reachability(self):
        ltl_spec = """mode ltl_complete
steps 4
var done
init not done
action idle: true => unchanged(done) # meta:allow-redundant
action go: true => next.done
action dead_branch: done and not done => next.done
weak_fair go
eventually done
"""
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "live.xry"
            sp.write_text(ltl_spec, encoding="utf-8")

            # Action reachability detects dead_branch
            p_reach = run_cli("meta", "--check-reachability", str(sp))
            self.assertEqual(p_reach.returncode, 1, p_reach.stdout + p_reach.stderr)
            self.assertIn("WARN: DEAD ACTION (within 4 steps): dead_branch never fires", p_reach.stdout)

            # Removing dead_branch makes --check-reachability and --check-liveness-support pass (with allow-redundant on idle)
            sp_clean = Path(td) / "live_clean.xry"
            clean_txt = ltl_spec.replace("action dead_branch: done and not done => next.done\n", "")
            sp_clean.write_text(clean_txt, encoding="utf-8")
            p_clean = run_cli("meta", "--check-reachability", "--check-liveness-support", str(sp_clean))
            self.assertEqual(p_clean.returncode, 0, p_clean.stdout + p_clean.stderr)
            self.assertIn("Reachability: all 2 action(s) reachable within 4 steps", p_clean.stdout)
            self.assertIn("PASS (liveness-supporting action -> VIOLATION)", p_clean.stdout)
            self.assertIn("REDUNDANT (allowed):", p_clean.stdout)

            # Stripping `# meta:allow-redundant` warns on liveness-redundant `idle` (exit 1)
            sp_red = Path(td) / "live_red.xry"
            sp_red.write_text(clean_txt.replace(" # meta:allow-redundant", ""), encoding="utf-8")
            p_red = run_cli("meta", "--check-reachability", "--check-liveness-support", str(sp_red))
            self.assertEqual(p_red.returncode, 1, p_red.stdout + p_red.stderr)
            self.assertIn("WARN (liveness-redundant action -> VERIFIED)", p_red.stdout)

            # VACUOUS liveness-support (`fair tick` stutter only) is NOT counted as PASS
            vac_live = """mode ltl_complete
steps 2
var s
init not s
action tick: true => next.s != s
fair tick
eventually s
"""
            sp_vl = Path(td) / "vac_live.xry"
            sp_vl.write_text(vac_live, encoding="utf-8")
            p_vl = run_cli("meta", "--check-liveness-support", str(sp_vl))
            self.assertEqual(p_vl.returncode, 1, p_vl.stdout + p_vl.stderr)
            self.assertIn("UNDECIDED (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting)", p_vl.stdout)

            # AE trigger-creating action detected as liveness-supporting even when AE still VERIFIED via vacuity
            ae_trig_live = """mode ltl_complete
steps 3
var trig
var done
init not trig and not done
action raise_trig: true => next.trig and unchanged(done)
action do_done: trig => unchanged(trig) and next.done
action idle: true => unchanged(trig, done) # meta:allow-redundant
weak_fair do_done
always_eventually trig -> done
"""
            sp_ae = Path(td) / "ae_trig_live.xry"
            jp_ae = Path(td) / "ae_trig_live.json"
            sp_ae.write_text(ae_trig_live, encoding="utf-8")
            p_ae = run_cli("meta", "--check-liveness-support", "--traceability", "--json-out", str(jp_ae), str(sp_ae))
            self.assertIn("PASS (liveness-supporting action -> trigger unreachable): 'ae_trig_live.xry:6: action raise_trig", p_ae.stdout)
            ae_data = json.loads(jp_ae.read_text(encoding="utf-8"))
            self.assertTrue(any(r["status"] == "LIVENESS_TRIGGER_REQUIRED" and r["violated_properties"] == ["AE1"] for r in ae_data["liveness_support"]))

            # Nothing-checked guard even when --check-properties --check-reachability are passed
            # (with both 0-action specs and true-guard action specs)
            sp_zero = Path(td) / "zero.xry"
            sp_zero.write_text("var x\ninit x\nforbid not x\n", encoding="utf-8")
            p_zero = run_cli("meta", "--check-properties", "--check-reachability", str(sp_zero))
            self.assertEqual(p_zero.returncode, 1, p_zero.stdout + p_zero.stderr)
            self.assertIn("FAIL:", p_zero.stdout)

            sp_reach_only = Path(td) / "reach_only.xry"
            sp_reach_only.write_text("var x\ninit x\naction stay: true => unchanged(x)\nforbid not x\n", encoding="utf-8")
            for extra_flags in (("--check-reachability",), ("--check-properties", "--check-reachability")):
                p_ro = run_cli("meta", *extra_flags, str(sp_reach_only))
                self.assertEqual(p_ro.returncode, 1, p_ro.stdout + p_ro.stderr)
                self.assertIn("FAIL:", p_ro.stdout)

            # `--check-liveness-support` on safety spec rejects with exit 2
            sp_safe = Path(td) / "safe.xry"
            sp_safe.write_text("var x\ninit x\ntrans next.x==x\nforbid not x\n", encoding="utf-8")
            p_err = run_cli("meta", "--check-liveness-support", str(sp_safe))
            self.assertEqual(p_err.returncode, 2, p_err.stdout + p_err.stderr)
            self.assertIn("--check-liveness-support requires mode ltl or ltl_complete", p_err.stderr)

    def test_mutator_helpers_unit(self):
        import sys
        forge_dir = str(Path(__file__).resolve().parent.parent / "xiryu-forge")
        if forge_dir not in sys.path:
            sys.path.insert(0, forge_dir)
        import mutator

        self.assertEqual(mutator.split_top_level_and("(a and b) and (c or d)"), ["(a and b)", "(c or d)"])
        self.assertEqual(mutator.split_top_level_and("((a and b))"), ["a", "b"])
        self.assertEqual(mutator.split_top_level_imp("p and q -> (r and s)"), ("p and q", "(r and s)"))
        self.assertIsNone(mutator.split_top_level_imp("not (p -> q)"))

        self.assertTrue(mutator.has_allow_stronger("# meta:allow-stronger"))
        self.assertTrue(mutator.has_allow_stronger("# meta:allow-stronger: intentional impossibility"))
        self.assertFalse(mutator.has_allow_stronger("# meta:allow-stronger2"))

        dom = {"x": (0, 1, 2, 3, 4, 5)}
        self.assertEqual(mutator.strengthen_int_comparisons("x >= 7", dom, is_invariant=False), [("x >= 7 -> x >= 5", "x >= 5")])
        self.assertEqual(mutator.strengthen_int_comparisons("x <= 7", dom, is_invariant=True), [("x <= 7 -> x <= 4", "x <= 4")])
        self.assertEqual(mutator.strengthen_int_comparisons("not (x >= 3)", dom, is_invariant=False), [])
        self.assertEqual(mutator.strengthen_int_comparisons("x > 0", dom, is_invariant=False), [])
        self.assertEqual(mutator.strengthen_int_comparisons("x < 5", dom, is_invariant=False), [])
        self.assertEqual(mutator.strengthen_int_comparisons("x < 1", dom, is_invariant=True), [])
        self.assertEqual(mutator.strengthen_int_comparisons("x > 4", dom, is_invariant=True), [])

        self.assertEqual(mutator.extract_negated_group("not (a and b)"), "a and b")
        self.assertIsNone(mutator.extract_negated_group("not x and y"))
        self.assertIsNone(mutator.extract_negated_group("not (x) and (y)"))
        self.assertIsNone(mutator.extract_negated_group("not_x and y"))

        O = mutator.PropertyCheckOutcome
        self.assertEqual(mutator.summarize_property_non_triviality([]), (None, "not_checked"))
        self.assertEqual(mutator.summarize_property_non_triviality([O("F1", "l", "conjunct_split", "STRONGER_ALLOWED", "VERIFIED", True)]), (None, "waived"))
        self.assertEqual(mutator.summarize_property_non_triviality([O("F1", "l", "conjunct_split", "INCONCLUSIVE", "INCONCLUSIVE", False)]), (None, "inconclusive"))
        self.assertEqual(mutator.summarize_property_non_triviality([O("F1", "l", "conjunct_split", "STRENGTHENED_SURVIVED", "VERIFIED", False)]), (False, "vacuity_risk"))
        self.assertEqual(mutator.summarize_property_non_triviality([O("AE1", "l", "antecedent_reachability", "REACHABLE", "VIOLATION", False), O("AE1", "l", "trigger_weaken", "NON_TRIVIAL", "VIOLATION", False)]), (True, "non_trivial"))


if __name__ == "__main__":
    unittest.main()
