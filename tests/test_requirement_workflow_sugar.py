"""Requirement-first workflow integration (`ambiguity --max-findings` -> `judgment`) and DSFL sugar (#367)."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import REPO
from native_cli import native_xiryu

CRASH_EXAMPLE = REPO / "examples/api/crash_between_decision.dsl"
REC1_AFTER = REPO / "research/requirement-first/records/01-overwrite/after.dsl"
REC4_AFTER = REPO / "research/requirement-first/records/04-trace-check-domain/after.dsl"

MULTI_AMBIGUITY_SPEC = """mode bmc
steps 3
enum phase = ready | deciding | done
int shipments 0..2
var refunded
init phase == ready and shipments == 0 and not refunded
action request_ship: phase == ready and shipments == 0 => next.phase == deciding
action ship_once: phase == deciding => next.phase == done and next.shipments == 1
action ship_twice: phase == deciding => next.phase == done and next.shipments == 2
action request_refund: phase == ready and not refunded => next.phase == done and next.refunded
action request_refund_noop: phase == ready and not refunded => next.phase == done
forbid shipments > 2
"""


def run(*args, env=None, **kw):
    kw = {**dict(capture_output=True, text=True, encoding="utf-8", timeout=60), **kw}
    return subprocess.run([str(native_xiryu()), *map(str, args)], env={**os.environ, **(env or {})}, cwd=REPO, **kw)


class RequirementWorkflowSugarTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def write(self, name: str, text: str) -> Path:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_shipped_crash_between_decision_example(self):
        proc = run("check", "--domain", "protocol", CRASH_EXAMPLE)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("[xiryu] Result: VERIFIED", proc.stdout)
        self.assertIn("1-step TV passed", proc.stdout)

    def test_record1_grouped_actions_equivalent_to_original(self):
        if not REC1_AFTER.is_file():
            self.fail(f"missing {REC1_AFTER}")
        grouped = self.write(
            "rec1_grouped.dsl",
            """mode bmc
steps 2
enum target = fresh | old_report | spec | linked_spec | hard_linked_spec | included | included_deeper | included_by_a_broken_spec
enum file = absent | old | own | input
enum exit = none | done | refused
init target == fresh and file == absent and exit == none
action to_old: target == fresh and exit == none => next.target == old_report and next.file == old
action to_spec: target == fresh and exit == none => next.target == spec and next.file == input
action to_link: target == fresh and exit == none => next.target == linked_spec and next.file == input
action to_hard_link: target == fresh and exit == none => next.target == hard_linked_spec and next.file == input
action to_included: target == fresh and exit == none => next.target == included and next.file == input
action to_deeper: target == fresh and exit == none => next.target == included_deeper and next.file == input
action to_broken: target == fresh and exit == none => next.target == included_by_a_broken_spec and next.file == input
action conformance, contracts, distinguish, replay_log, check, meta, trace_check, guard, refine_trace, extract, sql_extract, forge: exit == none => (file == input and next.exit == refused and next.file == input) or (file != input and next.exit == done and next.file == own)
action failing_run: exit == none => next.exit == refused
forbid target != fresh and target != old_report and file != input
forbid exit == refused and file == own
""",
        )
        chk = run("check", "--domain", "protocol", grouped)
        self.assertEqual(chk.returncode, 0, chk.stderr + chk.stdout)
        self.assertIn("[xiryu] Result: VERIFIED", chk.stdout)

        diff = run("diff", "--domain", "protocol", "--json", REC1_AFTER, grouped)
        self.assertEqual(diff.returncode, 0, diff.stderr + diff.stdout)
        self.assertEqual(json.loads(diff.stdout)["status"], "MATCH")

    def test_first_match_decision_table_matches_handwritten_guards(self):
        if not REC4_AFTER.is_file():
            self.fail(f"missing {REC4_AFTER}")
        rec4_compact = self.write(
            "rec4_compact.dsl",
            """mode induction
steps 1
enum translation = passed | differs | incomplete | proof_refused
enum log = full_states | core_counterexample | domain_counterexample
enum names = exact | missing | unknown | short
var no_step_checked
var takes_steps
var starts_right
var keeps_assumptions
var follows_steps
var keeps_properties
var broken_before
var skip_init
var expect_violation
enum phase = waiting | asked | answered
enum answer = none | conforms | violated | invalid | no_verdict
enum cause = nothing | mismatch | not_completed | uncovered_step | input
int code 0..5
var earlier_shown
init phase == waiting and answer == none and cause == nothing and code == 0 and not earlier_shown
init broken_before -> not keeps_properties and (starts_right or skip_init) and not (keeps_assumptions and follows_steps)
init not takes_steps -> names != short and follows_steps and not broken_before
action ask: phase == waiting => next.phase == asked
action first_match phase == asked {
  stop_on_mismatch: translation == differs => next.phase == answered and next.answer == no_verdict and next.cause == mismatch and next.code == 2
  stop_on_no_proof: translation == incomplete or translation == proof_refused => next.phase == answered and next.answer == no_verdict and next.cause == not_completed and next.code == 2
  stop_on_uncovered_step: no_step_checked and takes_steps => next.phase == answered and next.answer == no_verdict and next.cause == uncovered_step and next.code == 2
  stop_on_input: names != exact or log == core_counterexample => next.phase == answered and next.answer == no_verdict and next.cause == input and next.code == 2
  say_invalid: not keeps_assumptions or not follows_steps or (not starts_right and not skip_init) => next.phase == answered and next.answer == invalid and next.code == 5 and (next.earlier_shown <-> broken_before)
  say_violated: not keeps_properties => next.phase == answered and next.answer == violated and ((expect_violation and next.code == 0) or (not expect_violation and next.code == 1))
  say_conforms: true => next.phase == answered and next.answer == conforms and ((expect_violation and next.code == 1) or (not expect_violation and next.code == 0))
}
forbid answer != none and answer != no_verdict and (translation != passed or (no_step_checked and takes_steps) or names != exact)
forbid (answer == conforms or answer == violated) and not (keeps_assumptions and follows_steps)
forbid answer == conforms and not keeps_properties
forbid answer == invalid and code != 5
forbid answer == no_verdict and code != 2
forbid code == 0 and phase == answered and not ((answer == conforms and not expect_violation) or (answer == violated and expect_violation))
forbid cause == mismatch and translation != differs
forbid cause == uncovered_step and not (no_step_checked and takes_steps)
forbid answer == no_verdict and cause == nothing
forbid answer == invalid and broken_before and not earlier_shown
""",
        )
        chk = run("check", "--domain", "protocol", rec4_compact)
        self.assertEqual(chk.returncode, 0, chk.stderr + chk.stdout)
        self.assertIn("[xiryu] Result: VERIFIED", chk.stdout)

        st = run("structure", "--domain", "protocol", "--checks", "determinism", rec4_compact)
        self.assertEqual(st.returncode, 0, st.stderr + st.stdout)
        self.assertIn("DETERMINISTIC & CONFLICT-FREE", st.stdout)
        self.assertIn("conflicts=0", st.stdout)

        # Exact equivalence check for a small prioritized decision table vs explicit negated guards.
        small_manual = self.write(
            "small_manual.dsl",
            """mode bmc
steps 2
var a
var b
enum out = none | first | second | fallback
init out == none
action p1: out == none and a => next.out == first
action p2: out == none and not a and b => next.out == second
action p3: out == none and not a and not b => next.out == fallback
forbid false
""",
        )
        small_sugar = self.write(
            "small_sugar.dsl",
            """mode bmc
steps 2
var a
var b
enum out = none | first | second | fallback
init out == none
action first_match out == none {
  p1: a => next.out == first
  p2: b => next.out == second
  p3: true => next.out == fallback
}
forbid false
""",
        )
        diff = run("diff", "--domain", "protocol", "--json", small_manual, small_sugar)
        self.assertEqual(diff.returncode, 0, diff.stderr + diff.stdout)
        self.assertEqual(json.loads(diff.stdout)["status"], "MATCH")

    def test_batch_ambiguity_to_multi_judgment_and_present(self):
        spec = self.write("multi.dsl", MULTI_AMBIGUITY_SPEC)

        # Default (no --max-findings) stays backward-compatible without `findings` key.
        single = run(
            "ambiguity",
            "--domain",
            "protocol",
            "--input-actions",
            "request_ship,request_refund,request_refund_noop",
            "--internal-actions",
            "ship_once,ship_twice",
            "--observe",
            "shipments,refunded",
            "--json",
            spec,
        )
        self.assertEqual(single.returncode, 1, single.stderr + single.stdout)
        single_doc = json.loads(single.stdout)
        self.assertEqual(single_doc["status"], "DIVERGENT")
        self.assertNotIn("findings", single_doc)

        # Batch mode with --max-findings collects distinct divergences.
        batch_spec = self.write(
            "multi2.dsl",
            """mode bmc
steps 2
enum phase = ready | deciding | done
int out 0..3
init phase == ready and out == 0
action ask: phase == ready => next.phase == deciding
action c1: phase == deciding => next.phase == done and next.out == 1
action c2: phase == deciding => next.phase == done and next.out == 2
action c3: phase == deciding => next.phase == done and next.out == 3
forbid false
""",
        )
        amb = run(
            "ambiguity",
            "--domain",
            "protocol",
            "--input-actions",
            "ask",
            "--internal-actions",
            "c1,c2,c3",
            "--observe",
            "out",
            "--max-findings",
            "5",
            "--json",
            batch_spec,
        )
        self.assertEqual(amb.returncode, 1, amb.stderr + amb.stdout)
        amb_doc = json.loads(amb.stdout)
        self.assertEqual(amb_doc["status"], "DIVERGENT")
        self.assertEqual(amb_doc["finding_count"], 3)
        self.assertFalse(amb_doc["findings_capped"])
        self.assertEqual(len(amb_doc["findings"]), 3)
        self.assertTrue(all(f["question"].startswith("After [") for f in amb_doc["findings"]))

        amb_file = self.write("amb.json", amb.stdout)
        store = self.root / "judgments.json"
        rec = run(
            "judgment",
            "--domain",
            "protocol",
            "--store",
            store,
            "--from-ambiguity",
            amb_file,
            "--spec",
            batch_spec,
            "--json",
        )
        self.assertEqual(rec.returncode, 0, rec.stderr + rec.stdout)
        rec_doc = json.loads(rec.stdout)
        self.assertEqual(rec_doc["status"], "RECORDED")
        self.assertEqual(rec_doc["recorded_count"], 3)
        self.assertEqual(rec_doc["undecided_count"], 3)
        self.assertEqual([e["id"] for e in rec_doc["entries"]], ["J1", "J2", "J3"])

        pres = run("judgment", "--domain", "protocol", "--store", store, "--present")
        self.assertEqual(pres.returncode, 0, pres.stderr + pres.stdout)
        for jid in ("J1", "J2", "J3"):
            self.assertIn(jid, pres.stdout)

    def test_sugar_and_max_findings_errors_and_literal_action_name(self):
        # Plain action literally named `first_match:` must still work.
        literal = self.write(
            "literal_fm.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\naction first_match: not x => next.x\nforbid false\n",
        )
        ok = run("check", "--domain", "protocol", literal)
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)

        bad_specs = [
            ("empty_group", "mode bmc\nsteps 1\nvar x\ninit not x\naction a, : not x => next.x\nforbid false\n"),
            ("dup_group", "mode bmc\nsteps 1\nvar x\ninit not x\naction a, a: not x => next.x\nforbid false\n"),
            ("empty_fm", "mode bmc\nsteps 1\nvar x\ninit not x\naction first_match {\n}\nforbid false\n"),
            ("no_arrow_fm", "mode bmc\nsteps 1\nvar x\ninit not x\naction first_match {\n  a: not x\n}\nforbid false\n"),
            ("unclosed_fm", "mode bmc\nsteps 1\nvar x\ninit not x\naction first_match {\n  a: not x => next.x\nforbid false\n"),
        ]
        for label, body in bad_specs:
            with self.subTest(label=label):
                p = self.write(f"{label}.dsl", body)
                res = run("check", "--domain", "protocol", p)
                self.assertEqual(res.returncode, 2, res.stderr + res.stdout)

        for bad_n in ("0", "65"):
            res = run(
                "ambiguity",
                "--domain",
                "protocol",
                "--input-actions",
                "first_match",
                "--observe",
                "x",
                "--max-findings",
                bad_n,
                literal,
            )
            self.assertEqual(res.returncode, 2, res.stderr + res.stdout)


if __name__ == "__main__":
    unittest.main()
