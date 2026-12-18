"""Native observational ambiguity pair search (`xiryu ambiguity`, Issue #162)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, requires_cadical, requires_kernel, run_xiryu

API = EXAMPLES / "api"
WEBHOOK = API / "payment_webhook_ambiguity.dsl"


@requires_cadical
@requires_kernel
class AmbiguityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_amb(self, spec_path, expected_status, *opts, domain=None):
        argv = ["ambiguity"]
        if domain is not None:
            argv.extend(["--domain", domain])
        argv.extend(["--json", *opts, spec_path])
        proc = run_xiryu(*argv)
        code = {
            "NO_DIVERGENCE": 0,
            "DIVERGENT": 1,
            "ERROR": 2,
            "UNEXECUTABLE": 3,
            "INCOMPLETE": 3,
        }[expected_status]
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        if code == 2:
            self.assertEqual(proc.stdout, "")
            self.assertIn("ERROR", proc.stderr)
            return proc.stderr
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-ambiguity/v1")
        self.assertEqual(doc["status"], expected_status)
        self.assertIn("outside the model", doc["scope"])
        if domain is not None:
            self.assertIn("1-step DRAT translation validation", doc["evidence"])
        if expected_status == "DIVERGENT":
            self.assertIn("decision material", doc["advisory"])
            self.assertIsNotNone(doc["initial_state"])
            self.assertIsNotNone(doc["common_inputs"])
            self.assertIsNotNone(doc["observation_a"])
            self.assertIsNotNone(doc["observation_b"])
            self.assertNotEqual(doc["observation_a"], doc["observation_b"])
            self.assertEqual(doc["trace_a"][0]["state"], doc["initial_state"])
            self.assertEqual(doc["trace_b"][0]["state"], doc["initial_state"])
        else:
            self.assertIsNone(doc["advisory"])
            self.assertIsNone(doc["initial_state"])
            self.assertIsNone(doc["common_inputs"])
            self.assertIsNone(doc["observation_a"])
            self.assertIsNone(doc["observation_b"])
            self.assertIsNone(doc["trace_a"])
            self.assertIsNone(doc["trace_b"])
        return doc

    def test_case_a_in_progress_vs_completed_no_false_positive(self):
        """Criterion 5(a): never compare an in-progress internal step against a completed step."""
        spec = self.write(
            "in_progress.xry",
            """mode bmc
steps 3
enum phase = idle | processing | done
int shipped 0..2
var pinged
init phase == idle and shipped == 0 and not pinged
action pay: phase == idle => next.phase == processing
action do_ship: phase == processing => next.phase == done and next.shipped == 1
action env_ping: true => (next.pinged <-> not pinged)
forbid shipped > 2
""",
        )
        # Default internal quiescence ignores always-enabled env_ping and waits for do_ship.
        doc = self.run_amb(
            spec,
            "NO_DIVERGENCE",
            "--input-actions",
            "pay",
            "--env-actions",
            "env_ping",
            "--internal-actions",
            "do_ship",
            "--observe",
            "shipped",
        )
        self.assertEqual(doc["comparison_point"], "internal_quiescence")

        # Explicit comparison point also avoids comparing processing vs done.
        doc_exp = self.run_amb(
            spec,
            "NO_DIVERGENCE",
            "--input-actions",
            "pay",
            "--env-actions",
            "env_ping",
            "--internal-actions",
            "do_ship",
            "--observe",
            "shipped",
            "--compare-when",
            "phase == done",
        )
        self.assertIn("phase == done", doc_exp["comparison_point"])

    def test_case_b_different_internal_step_counts_and_ordering_same_observation(self):
        """Criterion 5(b) & 3: different internal step counts / orderings with identical observation are excluded."""
        spec = self.write(
            "steps_and_order.xry",
            """mode bmc
steps 3
enum phase = idle | pending | mid_slow | done
enum route = none | fast | slow
int result 0..1
init phase == idle and route == none and result == 0
action req: phase == idle => next.phase == pending
action fast_finish: phase == pending => next.phase == done and next.route == fast and next.result == 1
action slow_step1: phase == pending => next.phase == mid_slow and next.route == slow
action slow_step2: phase == mid_slow => next.phase == done and next.result == 1
forbid false
""",
        )
        # Observing only `result`: 1 internal step and 2 internal steps agree on result=1 -> NO_DIVERGENCE.
        self.run_amb(
            spec,
            "NO_DIVERGENCE",
            "--input-actions",
            "req",
            "--internal-actions",
            "fast_finish,slow_step1,slow_step2",
            "--observe",
            "result",
        )
        # If internal `route` is explicitly added to observations, the divergence surfaces.
        doc = self.run_amb(
            spec,
            "DIVERGENT",
            "--input-actions",
            "req",
            "--internal-actions",
            "fast_finish,slow_step1,slow_step2",
            "--observe",
            "result,route",
        )
        self.assertEqual(doc["common_inputs"], [{"action": "req", "kind": "input"}])
        self.assertEqual({doc["observation_a"]["route"], doc["observation_b"]["route"]}, {"fast", "slow"})
        # Trace lengths differ (1 internal step vs 2 internal steps) yet both end at comparison points.
        self.assertEqual(sorted([len(doc["trace_a"]), len(doc["trace_b"])]), [3, 4])

        # Internal ordering difference (a then b vs b then a) producing the same observation -> NO_DIVERGENCE.
        order_spec = self.write(
            "ordering.xry",
            """mode bmc
steps 2
var a
var b
var first_a
init not a and not b and not first_a
action start: not a and not b => unchanged(a, b, first_a)
action do_a: not a => next.a and (next.first_a <-> (not b or first_a))
action do_b: not b => next.b
forbid false
""",
        )
        self.run_amb(
            order_spec,
            "NO_DIVERGENCE",
            "--input-actions",
            "start",
            "--internal-actions",
            "do_a,do_b",
            "--observe",
            "a,b",
        )

    def test_case_c_only_one_branch_can_complete(self):
        """Criterion 5(c): non-completing branches (deadlock outside compare-when, internal cycle, safety violation) do not diverge."""
        # (c1) One branch deadlocks at `aborted` (does not satisfy --compare-when phase == done).
        dead_branch = self.write(
            "dead_branch.xry",
            """mode bmc
steps 2
enum phase = idle | pending | aborted | done
int out 0..2
init phase == idle and out == 0
action start: phase == idle => next.phase == pending
action fail_deadlock: phase == pending => next.phase == aborted and next.out == 2
action succeed: phase == pending => next.phase == done and next.out == 1
forbid false
""",
        )
        self.run_amb(
            dead_branch,
            "NO_DIVERGENCE",
            "--input-actions",
            "start",
            "--internal-actions",
            "fail_deadlock,succeed",
            "--observe",
            "out",
            "--compare-when",
            "phase == done",
        )

        # (c2) One branch loops internally forever (never internally quiescent); only the other completes.
        loop_branch = self.write(
            "loop_branch.xry",
            """mode bmc
steps 2
enum phase = idle | pending | loop1 | loop2 | done
int out 0..2
init phase == idle and out == 0
action start: phase == idle => next.phase == pending
action enter_loop: phase == pending => next.phase == loop1 and next.out == 2
action spin_a: phase == loop1 => next.phase == loop2
action spin_b: phase == loop2 => next.phase == loop1
action succeed: phase == pending => next.phase == done and next.out == 1
forbid false
""",
        )
        self.run_amb(
            loop_branch,
            "NO_DIVERGENCE",
            "--input-actions",
            "start",
            "--internal-actions",
            "enter_loop,spin_a,spin_b,succeed",
            "--observe",
            "out",
        )

        # (c3) One branch violates safety (`forbid out == 2`); only the safe branch completes.
        unsafe_branch = self.write(
            "unsafe_branch.xry",
            """mode bmc
steps 2
enum phase = idle | pending | done
int out 0..2
init phase == idle and out == 0
action start: phase == idle => next.phase == pending
action bad_finish: phase == pending => next.phase == done and next.out == 2
action safe_finish: phase == pending => next.phase == done and next.out == 1
forbid out == 2
""",
        )
        self.run_amb(
            unsafe_branch,
            "NO_DIVERGENCE",
            "--input-actions",
            "start",
            "--internal-actions",
            "bad_finish,safe_finish",
            "--observe",
            "out",
        )

    def test_case_d_duplicate_payment_webhook_ambiguity_and_resolution(self):
        """Criterion 5(d) & 2: duplicate payment-success webhook allows both 1 and 2 shipments under current safety specs."""
        # First verify the shipped example passes `xiryu check` (k-induction VERIFIED!).
        chk = run_xiryu("check", "--domain", "workflow", str(WEBHOOK))
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertIn("[xiryu] Result: VERIFIED", chk.stdout)
        self.assertIn("INFINITE-STEP VERIFIED (k-Induction)", chk.stdout)

        # Search mode finds shortest diverging external input sequence: [recv_payment_ok, recv_payment_ok].
        doc = self.run_amb(
            str(WEBHOOK),
            "DIVERGENT",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            domain="workflow",
        )
        self.assertEqual(
            doc["common_inputs"],
            [
                {"action": "recv_payment_ok", "kind": "input"},
                {"action": "recv_payment_ok", "kind": "input"},
            ],
        )
        self.assertEqual(
            {doc["observation_a"]["shipments"], doc["observation_b"]["shipments"]},
            {1, 2},
        )
        self.assertEqual(
            doc["action_partition"],
            {
                "input": ["recv_payment_ok"],
                "env": [],
                "internal": ["dedup_ignore", "ship_order"],
            },
        )

        # Human output frames divergence as decision material and prints both executions.
        human = run_xiryu(
            "ambiguity",
            "--domain",
            "workflow",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            str(WEBHOOK),
        )
        self.assertEqual(human.returncode, 1, human.stderr)
        self.assertIn("[xiryu] Result: DIVERGENT", human.stdout)
        self.assertIn("[xiryu] Advisory: observational divergence is decision material", human.stdout)
        self.assertIn("execution A step 0:", human.stdout)
        self.assertIn("execution B step 0:", human.stdout)

        # Horizon 1 (at most 1 webhook) has NO_DIVERGENCE and explicitly warns longer sequences are unchecked.
        short = self.run_amb(
            str(WEBHOOK),
            "NO_DIVERGENCE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--depth",
            "1",
            domain="workflow",
        )
        self.assertTrue(short["horizon"]["beyond_horizon_unchecked"])
        self.assertIn("longer external sequences unchecked", short["detail"])

        # Fixed inputs: 1 webhook -> NO_DIVERGENCE; 2 webhooks -> DIVERGENT.
        self.run_amb(
            str(WEBHOOK),
            "NO_DIVERGENCE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--inputs",
            "recv_payment_ok",
            domain="workflow",
        )
        self.run_amb(
            str(WEBHOOK),
            "DIVERGENT",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--inputs",
            "recv_payment_ok,recv_payment_ok",
            domain="workflow",
        )

        # Tightening the requirement (`forbid shipments > 1`) excludes the 2-shipment execution -> NO_DIVERGENCE.
        tightened = self.write(
            "webhook_tight.dsl",
            WEBHOOK.read_text(encoding="utf-8") + "forbid shipments > 1\n",
        )
        self.run_amb(
            tightened,
            "NO_DIVERGENCE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            domain="workflow",
        )

    def test_initial_states_env_separation_and_intra_action_nondeterminism(self):
        """Criteria 1, 3, 5: different initial states and different env traces are never paired; intra-action havoc works."""
        # Different initial states must NOT be paired together.
        multi_init = self.write(
            "multi_init.xry",
            """mode bmc
steps 2
int x 0..1
int y 0..1
init (x == 0 or x == 1) and y == 0
action copy: true => next.y == x
forbid false
""",
        )
        self.run_amb(
            multi_init,
            "NO_DIVERGENCE",
            "--input-actions",
            "copy",
            "--observe",
            "y",
        )

        # Env event causes outcome difference: excluded when classified as --env-actions, surfaced only if internal.
        env_spec = self.write(
            "env_sep.xry",
            """mode bmc
steps 2
enum phase = idle | pending | done
enum outcome = none | ok | failed
init phase == idle and outcome == none
action submit: phase == idle => next.phase == pending
action gateway_drop: phase == pending => next.phase == done and next.outcome == failed
action complete: phase == pending => next.phase == done and next.outcome == ok
forbid false
""",
        )
        self.run_amb(
            env_spec,
            "NO_DIVERGENCE",
            "--input-actions",
            "submit",
            "--env-actions",
            "gateway_drop",
            "--internal-actions",
            "complete",
            "--observe",
            "outcome",
        )
        # If gateway_drop were misclassified as internal, divergence appears.
        self.run_amb(
            env_spec,
            "DIVERGENT",
            "--input-actions",
            "submit",
            "--internal-actions",
            "gateway_drop,complete",
            "--observe",
            "outcome",
        )

        # Intra-action nondeterminism via havoc.
        havoc_spec = self.write(
            "havoc.xry",
            """mode bmc
steps 2
enum phase = ready | done
int out 0..2
init phase == ready and out == 0
action run: phase == ready => next.phase == done and (next.out == 1 or next.out == 2)
forbid false
""",
        )
        doc = self.run_amb(
            havoc_spec,
            "DIVERGENT",
            "--input-actions",
            "run",
            "--observe",
            "out",
        )
        self.assertEqual(doc["common_inputs"], [{"action": "run", "kind": "input"}])
        self.assertEqual({doc["observation_a"]["out"], doc["observation_b"]["out"]}, {1, 2})

        # Common external sequence mixing input + env actions where internal choice diverges after env.
        mixed_env = self.write(
            "mixed_env.xry",
            """mode bmc
steps 3
enum phase = idle | sent | timed_out | done
int retries 0..2
init phase == idle and retries == 0
action send: phase == idle => next.phase == sent
action net_timeout: phase == sent => next.phase == timed_out
action give_up: phase == timed_out => next.phase == done and next.retries == 0
action retry_once: phase == timed_out => next.phase == done and next.retries == 1
forbid retries > 1
""",
        )
        doc_env = self.run_amb(
            mixed_env,
            "DIVERGENT",
            "--input-actions",
            "send",
            "--env-actions",
            "net_timeout",
            "--internal-actions",
            "give_up,retry_once",
            "--observe",
            "retries",
        )
        self.assertEqual(
            doc_env["common_inputs"],
            [
                {"action": "send", "kind": "input"},
                {"action": "net_timeout", "kind": "env"},
            ],
        )
        self.assertEqual({doc_env["observation_a"]["retries"], doc_env["observation_b"]["retries"]}, {0, 1})

        # Empty fixed external sequence (`--inputs ""`) checks 0-input internal ambiguity.
        zero_in = self.write(
            "zero_in.xry",
            """mode bmc
steps 2
enum phase = start | done
int choice 0..2
init phase == start and choice == 0
action pick1: phase == start => next.phase == done and next.choice == 1
action pick2: phase == start => next.phase == done and next.choice == 2
forbid false
""",
        )
        doc_zero = self.run_amb(
            zero_in,
            "DIVERGENT",
            "--internal-actions",
            "pick1,pick2",
            "--observe",
            "choice",
            "--inputs",
            "",
        )
        self.assertEqual(doc_zero["common_inputs"], [])
        self.assertEqual({doc_zero["observation_a"]["choice"], doc_zero["observation_b"]["choice"]}, {1, 2})

        # Criterion 1: passing `check` + `meta` (all mutants caught, exit 0) does NOT prove observational uniqueness!
        meta_caught = self.write(
            "meta_caught.xry",
            """mode bmc
steps 2
var paid
var done
int shipments 0..1
init not paid and not done and shipments == 0
action pay: true => next.paid
action ship: paid and not done => next.shipments == 1 and next.done
action skip: paid and not done => next.done
forbid done and not paid
""",
        )
        m_proc = run_xiryu("meta", meta_caught)
        self.assertEqual(m_proc.returncode, 0, m_proc.stdout + m_proc.stderr)
        self.assertEqual(m_proc.stdout.count("[meta] PASS (caught):"), 2, m_proc.stdout)
        self.assertNotIn("WARN", m_proc.stdout)
        doc_meta = self.run_amb(
            meta_caught,
            "DIVERGENT",
            "--input-actions",
            "pay",
            "--internal-actions",
            "ship,skip",
            "--observe",
            "shipments",
        )
        self.assertEqual({doc_meta["observation_a"]["shipments"], doc_meta["observation_b"]["shipments"]}, {0, 1})

    def test_unexecutable_and_incomplete_distinguished(self):
        """Criterion 4: cleanly distinguish UNEXECUTABLE, NO_DIVERGENCE, and INCOMPLETE (cutoffs)."""
        # Fixed --inputs cannot execute safely (guard false).
        self.run_amb(
            str(WEBHOOK),
            "UNEXECUTABLE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--inputs",
            "recv_payment_ok,recv_payment_ok,recv_payment_ok",
            domain="workflow",
        )
        # Fixed --inputs executes safely, but never reaches --compare-when.
        self.run_amb(
            str(WEBHOOK),
            "UNEXECUTABLE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--inputs",
            "recv_payment_ok",
            "--compare-when",
            "shipments == 2",
            domain="workflow",
        )
        # Empty initial set -> UNEXECUTABLE (exit 3).
        vac = self.write(
            "vac.xry",
            """mode bmc
steps 1
var x
init x and not x
action go: true => next.x
forbid false
""",
        )
        doc_vac = self.run_amb(vac, "UNEXECUTABLE", "--input-actions", "go", "--observe", "x")
        self.assertIn("no legal initial state", doc_vac["detail"])

        # All initial states violate safety -> UNEXECUTABLE (exit 3).
        bad_init = self.write(
            "bad_init.xry",
            """mode bmc
steps 1
var x
init x
action go: true => not next.x
forbid x
""",
        )
        doc_bad = self.run_amb(bad_init, "UNEXECUTABLE", "--input-actions", "go", "--observe", "x")
        self.assertIn("violates safety", doc_bad["detail"])

        # Cutoff by --max-internal-steps -> INCOMPLETE (exit 3), NOT UNEXECUTABLE or NO_DIVERGENCE!
        doc_int = self.run_amb(
            str(WEBHOOK),
            "INCOMPLETE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--max-internal-steps",
            "0",
            domain="workflow",
        )
        self.assertIn("max-internal-steps", doc_int["detail"])

        # Cutoff by --max-states -> INCOMPLETE (exit 3).
        self.run_amb(
            str(WEBHOOK),
            "INCOMPLETE",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--max-states",
            "1",
            domain="workflow",
        )

    def test_validation_and_error_handling(self):
        """Invalid flags, unclassified actions, LTL specs, Python DSFLs, and alias collisions exit 2."""
        # Missing --observe
        self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            domain="workflow",
        )
        # Unclassified action
        err = self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order",
            "--observe",
            "shipments",
            domain="workflow",
        )
        self.assertIn("unclassified action", err)
        self.assertIn("dedup_ignore", err)

        # Overlapping classification
        err = self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok,ship_order",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            domain="workflow",
        )
        self.assertIn("classified as both", err)

        # Internal action passed to --inputs
        err = self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--inputs",
            "ship_order",
            domain="workflow",
        )
        self.assertIn("classified as internal", err)

        # Mutually exclusive --inputs and --depth
        self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--inputs",
            "recv_payment_ok",
            "--depth",
            "2",
            domain="workflow",
        )

        # Python DSFL rejected
        err = self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok",
            "--observe",
            "shipments",
            domain="approval_flow",
        )
        self.assertIn("Python DSFL", err)

        # LTL spec rejected
        ltl = self.write(
            "ltl.xry",
            """mode ltl
steps 2
var x
init not x
action go: true => next.x
eventually x
""",
        )
        err = self.run_amb(ltl, "ERROR", "--input-actions", "go", "--observe", "x")
        self.assertIn("finite-length safety", err)

        # --max-states 0 rejected
        self.run_amb(
            str(WEBHOOK),
            "ERROR",
            "--input-actions",
            "recv_payment_ok",
            "--internal-actions",
            "ship_order,dedup_ignore",
            "--observe",
            "shipments",
            "--max-states",
            "0",
            domain="workflow",
        )

        # Replay alias collisions rejected on declarative domains.
        alias_model = self.write(
            "alias.dsl",
            """mode bmc
steps 2
var x
init not x
action go: not x => next.x
action act_go: false => next.x
forbid false
""",
        )
        err = self.run_amb(
            alias_model,
            "ERROR",
            "--input-actions",
            "go,act_go",
            "--observe",
            "x",
            domain="protocol",
        )
        self.assertIn("ambiguous action", err)


if __name__ == "__main__":
    unittest.main()
