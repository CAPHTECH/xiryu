"""Native declarative capability and must_enable checks (Issue #160)."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, cadical_path, requires_cadical, requires_kernel, run_xiryu

API = EXAMPLES / "api"
PAYMENT = API / "payment_v2_design.dsl"
PAYMENT_CAPS = API / "payment_v2_capabilities.txt"


@requires_cadical
@requires_kernel
class CapabilityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def check_cap(self, spec_path, expected_status, *opts, domain="protocol", env=None):
        proc = run_xiryu("capability", "--domain", domain, "--json", *opts, str(spec_path), env=env)
        code = {
            "SATISFIED": 0,
            "UNSATISFIED": 1,
            "ERROR": 2,
            "UNREACHABLE": 3,
            "INCOMPLETE": 3,
            "REJECTED": 4,
        }[expected_status]
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        if code == 2:
            self.assertEqual(proc.stdout, "")
            self.assertIn("ERROR", proc.stderr)
            return proc.stderr
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-capability/v1")
        self.assertEqual(doc["status"], expected_status)
        self.assertIn("sequence existence does not guarantee completion", doc["scope"])
        self.assertIn("1-step DRAT translation validation", doc["evidence"])
        return doc

    def test_payment_v2_original_guard_shrink_and_simultaneous_change(self):
        # 1. Original payment_v2_design.dsl (2 retries) satisfies both fixed requirements.
        ok = self.check_cap(PAYMENT, "SATISFIED", "--req", str(PAYMENT_CAPS), domain="workflow")
        self.assertTrue(ok["complete"])
        self.assertEqual(ok["explored_states"], 23)
        self.assertEqual([c["name"] for c in ok["checks"]], ["second_retry_path", "retry_available_before_limit"])
        cap_c, me_c = ok["checks"]
        self.assertEqual(cap_c["status"], "SATISFIED")
        self.assertIsNone(cap_c["counterexample"])
        self.assertIsNone(cap_c["ground"])
        self.assertEqual(
            [s.get("action") for s in cap_c["witness"]],
            [None, "submit_payment", "dispatch_async_checks", "retry_gateway_timeout", "retry_gateway_timeout"],
        )
        self.assertEqual(cap_c["witness"][-1]["state"]["auth_retries"], 2)
        self.assertEqual(me_c["status"], "SATISFIED")
        self.assertEqual(me_c["matched_states"], 8)
        self.assertIsNotNone(me_c["witness"])
        self.assertEqual(me_c["witness"][-1]["action"], "retry_gateway_timeout")
        self.assertIsNone(me_c["counterexample"])
        self.assertIsNone(me_c["ground"])

        # Human output prints witnesses, scope, and evidence clearly.
        human = run_xiryu("capability", "--domain", "workflow", "--req", str(PAYMENT_CAPS), str(PAYMENT))
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("[xiryu] Result: SATISFIED", human.stdout)
        self.assertIn("witness step 4:", human.stdout)

        # 2. Shrinking ONLY the guard (auth_retries < 2 -> < 1) fails both checks.
        src = PAYMENT.read_text(encoding="utf-8")
        guard_only = self.write("guard.dsl", src.replace("auth_retries < 2", "auth_retries < 1"))
        bad_g = self.check_cap(guard_only, "UNSATISFIED", "--req", str(PAYMENT_CAPS), domain="workflow")
        g_cap, g_me = bad_g["checks"]
        self.assertEqual(g_cap["status"], "UNSATISFIED")
        self.assertIsNone(g_cap["witness"])
        self.assertEqual(g_cap["ground"]["kind"], "drat_unsat")
        self.assertEqual(g_cap["ground"]["failing_step"], 4)
        self.assertEqual(g_cap["ground"]["failing_action"], "retry_gateway_timeout")
        self.assertEqual(g_cap["ground"]["realizable_prefix_steps"], 3)
        self.assertEqual(len(g_cap["ground"]["prefix_witness"]), 4)
        self.assertEqual(g_me["status"], "UNSATISFIED")
        self.assertIsNone(g_me["witness"])
        self.assertEqual(g_me["counterexample"][-1]["state"]["state"], "gateway_retry")
        self.assertEqual(g_me["counterexample"][-1]["state"]["auth_retries"], 1)
        self.assertEqual(g_me["ground"]["kind"], "guard_false")
        self.assertFalse(g_me["ground"]["guard_held"])

        # 3. Simultaneous guard + forbid change (passes meta --strict and refine, caught standalone by capability!).
        both = self.write(
            "both.dsl",
            src.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1"),
        )
        audit = run_xiryu(
            "meta", "--domain", "workflow", "--check-properties", "--strict", "--depth", "10", both
        )
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
        refined = run_xiryu(
            "refine", "--design-domain", "workflow", "--req-domain", "state_machine",
            both, str(API / "payment_v1_req.dsl"), str(API / "payment_v1_v2_map.txt"),
        )
        self.assertEqual(refined.returncode, 0, refined.stderr)
        bad_both = self.check_cap(both, "UNSATISFIED", "--req", str(PAYMENT_CAPS), domain="workflow")
        self.assertEqual([c["status"] for c in bad_both["checks"]], ["UNSATISFIED", "UNSATISFIED"])
        # Human output clearly distinguishes counterexample / ground / realizable prefix.
        human_bad = run_xiryu("capability", "--domain", "workflow", "--req", str(PAYMENT_CAPS), both)
        self.assertEqual(human_bad.returncode, 1)
        self.assertIn("[xiryu] Result: UNSATISFIED", human_bad.stdout)
        self.assertIn("realizable prefix step 3:", human_bad.stdout)
        self.assertIn("counterexample step 3:", human_bad.stdout)
        self.assertIn("ground:", human_bad.stdout)

        # Witness from original capability is directly replayable via trace refine.
        trace = self.write("cap.jsonl", "".join(json.dumps(s) + "\n" for s in cap_c["witness"]))
        r_ok = run_xiryu(
            "trace", "refine", "--domain", "workflow", "--jsonl",
            str(PAYMENT), str(API / "payment_diff_obs.toml"), trace,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        r_bad = run_xiryu(
            "trace", "refine", "--domain", "workflow", "--jsonl",
            both, str(API / "payment_diff_obs.toml"), trace,
        )
        self.assertEqual(r_bad.returncode, 1, r_bad.stdout + r_bad.stderr)
        self.assertIn("GUARD_FALSE) at step 4", r_bad.stdout)

    def test_only_another_action_is_possible(self):
        # Not a deadlock (alt is enabled), yet target is NOT enabled at ready.
        spec = self.write(
            "other_action.dsl",
            """mode bmc
horizon 3
states init_s, ready, done
initial init_s
roles u
transition enter: init_s -> ready by u
transition target: ready -> done by u when false
transition alt: ready -> done by u
forbid false
""",
        )
        bad = self.check_cap(spec, "UNSATISFIED", "--must-enable", "target when state == ready", domain="workflow")
        c = bad["checks"][0]
        self.assertEqual(c["ground"]["kind"], "guard_false")
        self.assertEqual(c["counterexample"][-1]["state"]["state"], "ready")
        ok = self.check_cap(spec, "SATISFIED", "--must-enable", "alt when state == ready", domain="workflow")
        self.assertEqual(ok["checks"][0]["witness"][-1]["action"], "alt")

    def test_guard_true_but_no_legal_successor(self):
        # (a) Post-state assume blocks the only post-state of `target` even though guard is literally true.
        spec_assume = self.write(
            "post_assume.dsl",
            """mode bmc
steps 2
var bad
init not bad
assume not bad
action target: true => next.bad
action stay: true => not next.bad
forbid false
""",
        )
        doc_a = self.check_cap(
            spec_assume,
            "UNSATISFIED",
            "--must-enable", "target when not bad",
            "--capability", "target",
        )
        me_a, cap_a = doc_a["checks"]
        self.assertEqual(me_a["status"], "UNSATISFIED")
        self.assertEqual(me_a["ground"]["kind"], "no_legal_successor")
        self.assertTrue(me_a["ground"]["guard_held"])
        self.assertEqual(cap_a["status"], "UNSATISFIED")
        self.assertEqual(cap_a["ground"]["kind"], "drat_unsat")
        self.assertEqual(cap_a["ground"]["failing_step"], 1)

        # (b) Raw `trans` constraint conflicts with the action's effect even though guard is true.
        spec_trans = self.write(
            "trans_block.dsl",
            """mode bmc
steps 2
var x
init not x
trans not next.x
action set_x: true => next.x
action stay: true => not next.x
forbid false
""",
        )
        doc_t = self.check_cap(spec_trans, "UNSATISFIED", "--must-enable", "set_x when not x")
        self.assertEqual(doc_t["checks"][0]["ground"]["kind"], "no_legal_successor")
        self.assertTrue(doc_t["checks"][0]["ground"]["guard_held"])

        # (c) Out-of-range effect arithmetic: guard holds at c == 1, but `do next.c == c + 1`
        # has no legal value in 0..1 (so no legal successor exists even though guard holds).
        spec_sat = self.write(
            "counter_sat.dsl",
            """mode bmc
horizon 3
states s0, s1
initial s0
roles u
counter c 1
transition bump: s0 -> s0 by u when true do next.c == c + 1
forbid false
""",
        )
        doc_c = self.check_cap(spec_sat, "UNSATISFIED", "--must-enable", "bump when state == s0", domain="workflow")
        self.assertEqual(doc_c["checks"][0]["ground"]["kind"], "no_legal_successor")
        self.assertTrue(doc_c["checks"][0]["ground"]["guard_held"])
        self.assertEqual(doc_c["checks"][0]["counterexample"][-1]["state"]["c"], 1)

    def test_multiple_successors_where_at_least_one_is_legal(self):
        # Nondeterministic `pick`: one successor (x=true, done=true) violates `assume`,
        # while the other (x=false, done=true) is legal.
        spec = self.write(
            "nondet.dsl",
            """mode bmc
steps 3
var x
var done
var finished
init not x and not done and not finished
assume not (done and x)
action pick: not done => (next.x or not next.x) and next.done
action finish: done and not x and not finished => next.finished
forbid false
""",
        )
        doc = self.check_cap(
            spec,
            "SATISFIED",
            "--must-enable", "pick_ok: pick when not done",
            "--capability", "pick_then_finish: pick -> finish",
        )
        me_c, cap_c = doc["checks"]
        self.assertEqual(me_c["status"], "SATISFIED")
        self.assertTrue(me_c["witness"][-1]["state"]["done"])
        self.assertFalse(me_c["witness"][-1]["state"]["x"])
        self.assertEqual(cap_c["status"], "SATISFIED")
        self.assertTrue(cap_c["witness"][-1]["state"]["finished"])

        # Nondeterministic branching where successor 1 dead-ends and successor 2 continues the sequence.
        branch_spec = self.write(
            "nondet_branch.dsl",
            """mode bmc
steps 3
var good
var stepped
var done
init not good and not stepped and not done
action fork: not stepped => next.stepped and (next.good or not next.good)
action proceed: stepped and good and not done => next.done
forbid false
""",
        )
        bdoc = self.check_cap(branch_spec, "SATISFIED", "--capability", "fork -> proceed")
        self.assertTrue(bdoc["checks"][0]["witness"][-1]["state"]["done"])

    def test_possible_only_along_some_path(self):
        # Two paths reach `ready`: choose_a enables `act`, choose_b disables `act`.
        # capability (existential) succeeds; must_enable (universal over reachable states) fails.
        spec = self.write(
            "some_path.dsl",
            """mode bmc
horizon 4
states start, ready, done
initial start
roles u
flags token
transition choose_a: start -> ready by u set token
transition choose_b: start -> ready by u
transition act: ready -> done by u when token
forbid false
""",
        )
        cap_ok = self.check_cap(spec, "SATISFIED", "--capability", "choose_a -> act", domain="workflow")
        self.assertEqual(cap_ok["checks"][0]["witness"][-1]["state"]["state"], "done")

        me_bad = self.check_cap(spec, "UNSATISFIED", "--must-enable", "act when state == ready", domain="workflow")
        c = me_bad["checks"][0]
        self.assertEqual([s.get("action") for s in c["counterexample"]], [None, "choose_b"])
        self.assertEqual(c["counterexample"][-1]["state"]["state"], "ready")
        self.assertFalse(c["counterexample"][-1]["state"]["token"])
        self.assertEqual(c["ground"]["kind"], "guard_false")

    def test_unreachable_condition_and_search_cutoffs(self):
        spec = self.write(
            "chain.dsl",
            """mode bmc
horizon 5
states s0, s1, s2, s3, s4
initial s0
roles u
flags never_set
transition step1: s0 -> s1 by u
transition step2: s1 -> s2 by u
transition step3: s2 -> s3 by u
transition step4: s3 -> s4 by u when false
forbid false
""",
        )
        # Complete exploration finds condition unreachable -> UNREACHABLE (exit 3), distinct from UNSATISFIED/INCOMPLETE.
        unreach = self.check_cap(
            spec, "UNREACHABLE", "--must-enable", "step1 when never_set", domain="workflow"
        )
        self.assertTrue(unreach["complete"])
        u = unreach["checks"][0]
        self.assertEqual(u["status"], "UNREACHABLE")
        self.assertEqual(u["matched_states"], 0)
        self.assertIsNone(u["witness"])
        self.assertIsNone(u["counterexample"])
        self.assertEqual(u["ground"]["kind"], "condition_unreachable")

        # Depth cutoff before s3 is reached: MUST report INCOMPLETE (exit 3), never UNREACHABLE or SATISFIED!
        cutoff_unseen = self.check_cap(
            spec, "INCOMPLETE", "--depth", "1", "--must-enable", "step4 when state == s3", domain="workflow"
        )
        self.assertFalse(cutoff_unseen["complete"])
        self.assertEqual(cutoff_unseen["checks"][0]["status"], "INCOMPLETE")
        self.assertEqual(cutoff_unseen["checks"][0]["ground"]["kind"], "search_cutoff")

        # State budget cutoff: MUST report INCOMPLETE (exit 3), never UNREACHABLE or SATISFIED!
        cutoff_states = self.check_cap(
            spec, "INCOMPLETE", "--max-states", "2", "--must-enable", "step4 when state == s3", domain="workflow"
        )
        self.assertFalse(cutoff_states["complete"])
        self.assertEqual(cutoff_states["checks"][0]["status"], "INCOMPLETE")
        self.assertEqual(cutoff_states["checks"][0]["ground"]["kind"], "search_cutoff")

        # Depth 3 reaches s3 where step4 is disabled -> real counterexample UNSATISFIED (exit 1).
        reached = self.check_cap(
            spec, "UNSATISFIED", "--depth", "3", "--must-enable", "step4 when state == s3", domain="workflow"
        )
        self.assertEqual(reached["checks"][0]["status"], "UNSATISFIED")
        self.assertEqual(reached["checks"][0]["counterexample"][-1]["state"]["state"], "s3")

    def test_user_qualified_action_labels(self):
        bola = API / "multitenant_bola_safe.dsl"
        ok = self.check_cap(
            bola,
            "SATISFIED",
            "--capability",
            "owner_flow: create_doc by tenant_a -> get_doc_authorized by tenant_a -> reject_bola_attempt by tenant_b",
            "--must-enable",
            "owner_can_read: get_doc_authorized by tenant_a when state == active and doc_owner == tenant_a",
            domain="workflow",
        )
        cap_c, me_c = ok["checks"]
        self.assertEqual(
            [s.get("action") for s in cap_c["witness"]],
            [None, "create_doc by tenant_a", "get_doc_authorized by tenant_a", "reject_bola_attempt by tenant_b"],
        )
        self.assertEqual(me_c["witness"][-1]["action"], "get_doc_authorized by tenant_a")

        # Cross-tenant read must NOT be possible for tenant_b on tenant_a's document.
        bad = self.check_cap(
            bola,
            "UNSATISFIED",
            "--capability",
            "cross_read: create_doc by tenant_a -> get_doc_authorized by tenant_b",
            "--must-enable",
            "tenant_b_read_when_a_owns: get_doc_authorized by tenant_b when state == active and doc_owner == tenant_a",
            domain="workflow",
        )
        b_cap, b_me = bad["checks"]
        self.assertEqual(b_cap["ground"]["failing_step"], 2)
        self.assertEqual(b_cap["ground"]["failing_action"], "get_doc_authorized by tenant_b")
        self.assertEqual(b_me["ground"]["kind"], "guard_false")
        self.assertEqual(b_me["counterexample"][-1]["state"]["doc_owner"], "tenant_a")

    def test_zero_bmc_horizon_still_validates_and_checks_transitions(self):
        spec = self.write(
            "zero.dsl",
            """mode bmc
steps 0
var x
init not x
action go: not x => next.x
forbid false
""",
        )
        doc = self.check_cap(spec, "SATISFIED", "--capability", "go", "--must-enable", "go when not x")
        self.assertEqual([c["status"] for c in doc["checks"]], ["SATISFIED", "SATISFIED"])

    def test_proof_rejection_never_reported_as_impossible(self):
        # Wrapper around real CaDiCaL: let TV (UNSAT) + initial sanity (SAT, exit 10) pass,
        # then write a bogus DRAT proof on the post-sanity UNSAT query so xiryu-kernel genuinely
        # refuses it -> REJECTED (exit 4).
        real_cadical = cadical_path()
        self.assertTrue(real_cadical)
        seen_sat = self.root / "seen_sat.flag"
        wrapper = self.root / "fake_cadical.py"
        wrapper.write_text(
            f"""#!{sys.executable}
import subprocess, sys
from pathlib import Path

seen_sat = Path({str(seen_sat)!r})
pos = [a for a in sys.argv[1:] if not a.startswith("-")]
proc = subprocess.run([{real_cadical!r}, *sys.argv[1:]])
if proc.returncode == 10:
    seen_sat.write_text("1", encoding="utf-8")
elif proc.returncode == 20 and seen_sat.exists() and len(pos) >= 2:
    Path(pos[1]).write_text("", encoding="utf-8")
sys.exit(proc.returncode)
""",
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
        spec = self.write(
            "impossible.dsl",
            """mode bmc
steps 1
var x
init not x
action nope: x => next.x
forbid false
""",
        )
        env = {**os.environ, "XIRYU_CADICAL": str(wrapper)}
        # Test REJECTED on capability UNSAT:
        seen_sat.unlink(missing_ok=True)
        doc_cap = self.check_cap(spec, "REJECTED", "--capability", "nope", env=env)
        self.assertEqual(doc_cap["checks"][0]["status"], "REJECTED")
        self.assertEqual(doc_cap["checks"][0]["ground"]["kind"], "proof_rejected")
        # Test REJECTED on must_enable no-successor UNSAT:
        seen_sat.unlink(missing_ok=True)
        doc_me = self.check_cap(spec, "REJECTED", "--must-enable", "nope when not x", env=env)
        self.assertEqual(doc_me["checks"][0]["status"], "REJECTED")
        self.assertEqual(doc_me["checks"][0]["ground"]["kind"], "proof_rejected")

    def test_errors_and_validation(self):
        spec = self.write(
            "ok.dsl",
            """mode bmc
steps 1
var x
init not x
action go: not x => next.x
forbid false
""",
        )
        # Missing requirements
        self.assertIn("at least one", self.check_cap(spec, "ERROR"))
        # Unknown action
        self.assertIn("unknown action", self.check_cap(spec, "ERROR", "--capability", "missing"))
        self.assertIn("unknown action", self.check_cap(spec, "ERROR", "--must-enable", "missing when not x"))
        # Malformed requirement
        self.assertIn("expected", self.check_cap(spec, "ERROR", "--must-enable", "go"))
        self.assertIn("empty action", self.check_cap(spec, "ERROR", "--capability", "go ->"))
        # Duplicate explicit name
        self.assertIn(
            "duplicate",
            self.check_cap(spec, "ERROR", "--capability", "dup: go", "--must-enable", "dup: go when not x"),
        )
        # Invalid domain (Python DSFL)
        self.check_cap(spec, "ERROR", "--capability", "go", domain="approval_flow")
        # Invalid numeric options
        self.check_cap(spec, "ERROR", "--max-states", "0", "--capability", "go")
        self.check_cap(spec, "ERROR", "--depth", "-1", "--capability", "go")
        # Vacuous initial state
        vac = self.write("vac.dsl", Path(spec).read_text(encoding="utf-8").replace("init not x", "init false"))
        self.assertIn("vacuous", self.check_cap(vac, "ERROR", "--capability", "go"))
        # Actionless spec
        no_act = self.write("noact.dsl", "mode bmc\nsteps 0\nvar x\ninit not x\nforbid false\n")
        self.assertIn("named transitions", self.check_cap(no_act, "ERROR", "--capability", "go"))
        # Unknown directive in --req file
        bad_req = self.write("bad.txt", "forbid x\n")
        self.assertIn("unknown directive", self.check_cap(spec, "ERROR", "--req", bad_req))

    def test_tv_kernel_rejection_exits_4_rejected(self):
        # Regression #63.9: xiryu-kernel rejecting 1-step TV proof must exit 4 with status REJECTED.
        script = self.root / "fake_kernel.py"
        script.write_text(
            "import subprocess, sys\n"
            f"REAL = {str(KERNEL_BIN)!r}\n"
            "if len(sys.argv) >= 2 and sys.argv[1].startswith('--'):\n"
            "    sys.exit(subprocess.call([REAL, *sys.argv[1:]]))\n"
            "sys.stderr.write('simulated kernel rejection\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            wrapper = self.root / "fake_kernel.cmd"
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            wrapper = self.root / "fake_kernel.sh"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        spec = self.write(
            "tv_rej.dsl",
            """mode bmc
horizon 2
states s0, s1
initial s0
transition go: s0 -> s1
forbid false
""",
        )
        env = {**os.environ, "XIRYU_KERNEL": str(wrapper)}
        doc = self.check_cap(spec, "REJECTED", "--capability", "go", domain="workflow", env=env)
        self.assertEqual(doc["status"], "REJECTED")

    def test_phase2_multi_param_action_labels_with_spaces(self):
        # Regression #64.4: Phase 2 multi-param labels like `grant(alice, doc1)` (and `... by ops`) are accepted.
        schema = self.write(
            "p2_maps.toml",
            """[domain]
name = "p2_maps_cap"
extends = "workflow"

[features]
maps = true
""",
        )
        spec = self.write(
            "p2_mp.dsl",
            """mode bmc
horizon 3
states s0, s1
initial s0
roles ops
user u1: ops
set users : alice | bob
set docs : doc1 | doc2
map perm : alice | bob, doc1 | doc2 -> bool = false
transition grant(u in users, d in docs): s0 -> s0 by ops when not perm[u, d] set perm[u, d]
forbid false
""",
        )
        doc = self.check_cap(
            spec,
            "SATISFIED",
            "--capability",
            "grant(alice, doc1) by u1 -> grant(bob, doc2) by u1",
            "--must-enable",
            "grant(alice, doc1) by u1 when not perm[alice, doc1]",
            domain=schema,
        )
        self.assertEqual([c["status"] for c in doc["checks"]], ["SATISFIED", "SATISFIED"])

        # Also test non-role multi-param action label `grant(alice, doc1)` without `by <user>`.
        spec_plain = self.write(
            "p2_mp_plain.dsl",
            """mode bmc
horizon 3
states s0, s1
initial s0
set users : alice | bob
set docs : doc1 | doc2
map perm : alice | bob, doc1 | doc2 -> bool = false
transition grant(u in users, d in docs): s0 -> s0 when not perm[u, d] set perm[u, d]
forbid false
""",
        )
        doc2 = self.check_cap(
            spec_plain,
            "SATISFIED",
            "--capability",
            "grant(alice, doc1) -> grant(bob, doc2)",
            "--must-enable",
            "grant(alice, doc1) when not perm[alice, doc1]",
            domain=schema,
        )
        self.assertEqual([c["status"] for c in doc2["checks"]], ["SATISFIED", "SATISFIED"])

        # Arbitrary unparenthesized multi-word junk still fails closed (exit 2).
        self.check_cap(spec_plain, "ERROR", "--capability", "grant (alice, doc1)", domain=schema)
        self.check_cap(spec_plain, "ERROR", "--capability", "grant(alice, doc1) extra", domain=schema)


if __name__ == "__main__":
    unittest.main()
