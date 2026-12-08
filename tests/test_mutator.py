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
            p_allow.write_text(
                vacuous_spec.replace("forbid paid and not approved", "# meta:allow-stronger\nforbid paid and not approved"),
                encoding="utf-8",
            )
            proc_allow = run_cli("meta", "--check-properties", str(p_allow))
            self.assertEqual(proc_allow.returncode, 0, proc_allow.stdout + proc_allow.stderr)
            self.assertIn("STRONGER (allowed)", proc_allow.stdout)

            # 3. Integer boundary strengthening: `x >= 3` -> `x >= 2`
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
            self.assertIn("Traceability (Constraint -> Protected Requirements):", proc.stdout)
            self.assertIn("Traceability (Requirement -> Protecting Constraints & Non-Triviality):", proc.stdout)
            data = json.loads(jp.read_text(encoding="utf-8"))
            self.assertEqual(data["base_status"], "VERIFIED")
            self.assertEqual([p["id"] for p in data["properties"]], ["F1", "F2"])
            by_id = {p["id"]: p for p in data["properties"]}
            self.assertTrue(any("step_a" in lbl for lbl in by_id["F1"]["protecting_constraints"]))
            self.assertTrue(any("step_b" in lbl for lbl in by_id["F2"]["protecting_constraints"]))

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

            # `--check-liveness-support` on safety spec rejects with exit 2
            sp_safe = Path(td) / "safe.xry"
            sp_safe.write_text("var x\ninit x\ntrans next.x==x\nforbid not x\n", encoding="utf-8")
            p_err = run_cli("meta", "--check-liveness-support", str(sp_safe))
            self.assertEqual(p_err.returncode, 2, p_err.stdout + p_err.stderr)
            self.assertIn("--check-liveness-support requires mode ltl or ltl_complete", p_err.stderr)


if __name__ == "__main__":
    unittest.main()
