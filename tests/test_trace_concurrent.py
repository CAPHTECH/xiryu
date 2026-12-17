"""Tests for concurrent trace refinement / linearizability (`xiryu-forge/delegate.py trace refine --concurrent`, #29 Phase 3)."""
from __future__ import annotations

import itertools
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, KERNEL_BIN, REPO, requires_cadical, requires_kernel, speaks_protocol

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import runner
import trace_concurrent as tc
import trace_refine as tr

EX = REPO / "examples" / "trace_refine"
SPEC = (EX / "counter.xry").read_text(encoding="utf-8").replace("\r\n", "\n")
OBS = (EX / "obs_counter.toml").read_text(encoding="utf-8").replace("\r\n", "\n")
GOOD = (EX / "counter_linearizable.jsonl").read_text(encoding="utf-8")
LOST = (EX / "counter_lost_update.jsonl").read_text(encoding="utf-8")
# Snapshots only, no response projection.
OBS_PLAIN = 'schema = "xiryu-obs/v1"\n[map]\nctr = "$.counter"\nclosed = "$.closed"\n'


def snap(seq, ctr, closed=False):
    return {"seq": seq, "state": {"counter": ctr, "closed": closed}}


def op(oid, action, start, end, outcome=None, value=None, **extra):
    rec = {"id": oid, "action": action, "start_seq": start, "end_seq": end}
    if outcome is not None:
        rec["outcome"] = outcome
    if value is not None:
        rec["response"] = {"value": value}
    rec.update(extra)
    return rec


def hist(*recs) -> str:
    return json.dumps({"history": list(recs)})


def run(*histories: str, spec=SPEC, obs=OBS, jsonl=False, **kw) -> dict:
    return tc.check_concurrent_traces(spec, obs, [(f"h{i}", h) for i, h in enumerate(histories)], jsonl=jsonl, **kw)


def one(rep: dict) -> dict:
    assert len(rep["traces"]) == 1
    return rep["traces"][0]


def cli(*args: str, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(CLI), "trace", "refine", *args], cwd=str(REPO),
                          capture_output=True, text=True, timeout=120, env=env)


class ExampleTest(unittest.TestCase):
    def test_linearizable_example_conforms_with_replayed_witness(self):
        rep = run(GOOD, jsonl=True)
        self.assertEqual((rep["status"], rep["exit_code"], rep["linearizability"]), ("CONFORMS", 0, "linearized"))
        r = one(rep)
        self.assertEqual([o["id"] for o in r["linearization"]], ["b", "a", "c", "d"])
        self.assertTrue(r["linearized"])
        self.assertIn("independent replay", r["replay"])
        self.assertEqual([s["ctr"] for s in r["linearization_states"]], [0, 1, 2, 2, 2])
        self.assertEqual(r["max_concurrency"], 2)
        self.assertEqual(rep["coverage"]["actions_covered"], ["inc", "close"])
        self.assertEqual(rep["coverage"]["actions_rejected"], ["inc"])
        self.assertEqual(rep["coverage"]["overlapping_action_pairs"], ["close || inc", "inc || inc"])

    def test_lost_update_is_non_linearizable(self):
        rep = run(LOST, jsonl=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("NON_LINEARIZABLE", 1))
        r = one(rep)
        self.assertEqual(r["reason_code"], "NO_LINEARIZATION")
        self.assertEqual(r["failed_event"]["kind"], "segment")
        self.assertIsNone(r["linearization"])

    def test_lost_update_seen_only_in_the_final_snapshot(self):
        h = hist(snap(0, 0), op("a", "inc", 1, 4), op("b", "inc", 2, 3), snap(5, 1))
        r = one(run(h, obs=OBS_PLAIN))
        self.assertEqual((r["status"], r["failed_event"]["kind"]), ("NON_LINEARIZABLE", "snapshot"))
        self.assertEqual(one(run(hist(snap(0, 0), op("a", "inc", 1, 4), op("b", "inc", 2, 3), snap(5, 2)),
                                 obs=OBS_PLAIN))["status"], "CONFORMS")

    def test_cli_exit_codes_and_text(self):
        args = ["--concurrent", "--jsonl", str(EX / "counter.xry"), str(EX / "obs_counter.toml")]
        good = cli(*args, str(EX / "counter_linearizable.jsonl"))
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertIn("[trace] Result: CONFORMS (linearized)", good.stdout)
        self.assertIn("b < a < c < d", good.stdout)
        bad = cli(*args, str(EX / "counter_lost_update.jsonl"))
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("NON_LINEARIZABLE (NO_LINEARIZATION)", bad.stdout)
        js = cli("--json", *args, str(EX / "counter_lost_update.jsonl"))
        self.assertEqual(js.returncode, 1)
        self.assertEqual(len(js.stdout.strip().splitlines()), 1)
        self.assertEqual(json.loads(js.stdout)["status"], "NON_LINEARIZABLE")
        cov = cli("--require-action-coverage", *args, str(EX / "counter_linearizable.jsonl"))
        self.assertEqual(cov.returncode, 0)

    def test_require_action_coverage(self):
        h = hist(snap(0, 0), op("a", "inc", 1, 2, value=1))
        rep = run(h, require_action_coverage=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("COVERAGE_INSUFFICIENT", 3))
        self.assertEqual(rep["coverage"]["actions_uncovered"], ["close"])


class SemanticsTest(unittest.TestCase):
    def test_real_time_order_is_respected(self):
        # Sequential operations cannot be reordered: responses 2 then 1 are not linearizable...
        seq = hist(snap(0, 0), op("a", "inc", 1, 2, value=2), op("b", "inc", 3, 4, value=1))
        self.assertEqual(one(run(seq))["status"], "NON_LINEARIZABLE")
        # ...but the same responses on overlapping intervals are.
        par = hist(snap(0, 0), op("a", "inc", 1, 3, value=2), op("b", "inc", 2, 4, value=1))
        r = one(run(par))
        self.assertEqual(r["status"], "CONFORMS")
        self.assertEqual([o["id"] for o in r["linearization"]], ["b", "a"])

    def test_snapshot_splits_the_history(self):
        # `b` started after the snapshot at seq 3, so it cannot be linearized before it.
        h = hist(snap(0, 0), op("a", "inc", 1, 2, value=1), snap(3, 0), op("b", "inc", 4, 5, value=1))
        self.assertEqual(one(run(h))["failed_event"]["kind"], "snapshot")

    def test_rejection_needs_a_false_guard(self):
        h = hist(snap(0, 0), op("d", "inc", 1, 2, outcome="rejected", response={"error": "closed"}))
        self.assertEqual(one(run(h))["status"], "NON_LINEARIZABLE")
        # Without a `rejected` projection the guard alone decides.
        bare = hist(snap(0, 0), op("d", "inc", 1, 2, outcome="rejected"))
        self.assertEqual(one(run(bare, obs=OBS_PLAIN))["status"], "NON_LINEARIZABLE")
        self.assertEqual(one(run(bare.replace('"closed": false', '"closed": true'), obs=OBS_PLAIN,
                                 check_init=False))["status"], "CONFORMS")
        # The concurrent `close` makes the rejection admissible (close first).
        h2 = hist(snap(0, 0), op("c", "close", 1, 3),
                  op("d", "inc", 2, 4, outcome="rejected", response={"error": "closed"}), snap(5, 0, True))
        r = one(run(h2))
        self.assertEqual([o["id"] for o in r["linearization"]], ["c", "d"])
        # A rejected operation must not change the state.
        h3 = hist(snap(0, 0, True), op("d", "inc", 1, 2, outcome="rejected", response={"error": "closed"}), snap(3, 1, True))
        self.assertEqual(one(run(h3, check_init=False))["status"], "NON_LINEARIZABLE")
        self.assertEqual(one(run(h3.replace('"counter": 1', '"counter": 0'), check_init=False))["status"], "CONFORMS")

    def test_error_outcome_is_a_violation(self):
        h = hist(snap(0, 0), op("a", "inc", 1, 2, outcome="error"))
        rep = run(h)
        self.assertEqual((rep["status"], rep["exit_code"], one(rep)["reason_code"]), ("REFINEMENT_VIOLATED", 1, "OUTCOME_ERROR"))

    def test_init_and_no_check_init(self):
        h = hist(snap(0, 1), op("a", "inc", 1, 2, value=2))
        self.assertEqual(one(run(h))["reason_code"], "INIT_VIOLATED")
        rep = run(h, check_init=False)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertTrue(any(w.startswith("UNCHECKED_START") for w in rep["assurance_warnings"]))

    def test_pre_projection_from_arguments(self):
        obs = OBS_PLAIN + '[op.inc]\npre = { ctr = "$.args.expected" }\n'
        both0 = hist(snap(0, 0), {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 3, "args": {"expected": 0}},
                     {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 4, "args": {"expected": 0}})
        self.assertEqual(one(run(both0, obs=obs))["status"], "NON_LINEARIZABLE")
        ok = hist(snap(0, 0), {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 3, "args": {"expected": 1}},
                  {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 4, "args": {"expected": 0}})
        self.assertEqual([o["id"] for o in one(run(ok, obs=obs))["linearization"]], ["b", "a"])

    def test_hidden_state_is_carried_across_segments(self):
        spec = ("mode bmc\nsteps 4\nvar armed\nvar fired\ninit not armed and not fired\n"
                "action arm: not armed => next.armed\naction fire: armed and not fired => next.fired\nforbid false\n")
        obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        good = hist({"seq": 0, "state": {"fired": False}}, op("x", "arm", 1, 2), {"seq": 3, "state": {"fired": False}},
                    op("y", "fire", 4, 5), {"seq": 6, "state": {"fired": True}})
        r = one(run(good, spec=spec, obs=obs))
        self.assertEqual(r["status"], "CONFORMS")
        self.assertEqual([s["armed"] for s in r["linearization_states"]], [False, True, True])
        bad = hist({"seq": 0, "state": {"fired": False}}, {"seq": 3, "state": {"fired": False}},
                   op("y", "fire", 4, 5), {"seq": 6, "state": {"fired": True}})
        self.assertEqual(one(run(bad, spec=spec, obs=obs))["status"], "NON_LINEARIZABLE")

    def test_state_change_between_snapshots_without_operations(self):
        h = hist(snap(0, 0), snap(1, 1))
        r = one(run(h))
        self.assertEqual((r["status"], r["failed_event"]["kind"]), ("NON_LINEARIZABLE", "snapshot"))

    def test_bmc_bound_warning(self):
        recs = [snap(0, 0)] + [op(f"o{i}", "inc", 2 * i + 1, 2 * i + 2, value=i + 1) for i in range(3)]
        spec = SPEC.replace("steps 6", "steps 2")
        rep = run(hist(*recs), spec=spec)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertTrue(any(w.startswith("BMC_BOUND_EXCEEDED") for w in rep["assurance_warnings"]))


class ProjectionTest(unittest.TestCase):
    def test_unmapped_response_field_is_invalid_trace(self):
        h = hist(snap(0, 0), op("a", "inc", 1, 2, response={"value": 1, "extra": 5}))
        rep = run(h)
        self.assertEqual((rep["status"], rep["exit_code"], one(rep)["reason_code"]), ("INVALID_TRACE", 5, "UNMAPPED_FIELD"))
        ok = run(h, obs=OBS.replace("[op.close]", 'ignore = ["$.response.extra"]\n[op.close]'))
        self.assertEqual(ok["status"], "CONFORMS")

    def test_response_outside_the_domain_is_map_not_total(self):
        h = hist(snap(0, 0), op("a", "inc", 1, 2, value=7))
        self.assertEqual(one(run(h))["reason_code"], "MAP_NOT_TOTAL")

    def test_ignored_operation_json_counts_for_excessive_ignore(self):
        obs = OBS_PLAIN + '[op.inc]\nignore = ["$.response"]\n'
        h = hist(snap(0, 0), op("a", "inc", 1, 2, response={"value": 1, "a": 1, "b": 2, "c": 3}),
                 op("b", "inc", 3, 4, response={"value": 2, "a": 1, "b": 2, "c": 3}))
        rep = run(h, obs=obs)
        self.assertEqual(rep["obs_audit"]["leaf_values"], {"read": 2, "ignored": 8, "unmapped": 0})
        self.assertIn("EXCESSIVE_IGNORE", " ".join(rep["assurance_warnings"]))
        with self.assertRaisesRegex(runner.XiryuError, "EXCESSIVE_IGNORE"):
            run(h, obs=obs, strict_obs=True)

    def test_missing_response_is_an_error(self):
        h = hist(snap(0, 0), op("a", "inc", 1, 2))
        with self.assertRaisesRegex(runner.XiryuError, "undefined"):
            run(h)

    def test_constant_op_projection_is_audited_and_strict_rejects(self):
        obs = OBS_PLAIN + "[op.inc]\npost = { ctr = \"1\" }\n"
        h = hist(snap(0, 0), op("a", "inc", 1, 2))
        rep = run(h, obs=obs)
        self.assertIn("CONSTANT_PROJECTION", " ".join(rep["assurance_warnings"]))
        with self.assertRaisesRegex(runner.XiryuError, "strict-obs"):
            run(h, obs=obs, strict_obs=True)


class FailClosedTest(unittest.TestCase):
    def assert_error(self, text: str, pattern: str, **kw):
        with self.assertRaisesRegex(runner.XiryuError, pattern):
            run(text, **kw)

    def test_malformed_histories_exit_2(self):
        cases = {
            "duplicate seq": (hist(snap(0, 0), op("a", "inc", 0, 2, value=1)), "sequence number 0"),
            "end before start": (hist(snap(0, 0), op("a", "inc", 3, 2, value=1)), "greater than"),
            "equal start/end": (hist(snap(0, 0), op("a", "inc", 2, 2, value=1)), "greater than"),
            "missing end": (hist(snap(0, 0), {"action": "inc", "start_seq": 1}), "end_seq"),
            "missing start": (hist(snap(0, 0), {"action": "inc", "end_seq": 1}), "start_seq"),
            "unknown action": (hist(snap(0, 0), op("a", "dec", 1, 2)), "undeclared action"),
            "no snapshot": (hist(op("a", "inc", 1, 2, value=1)), "initial snapshot"),
            "op before first snapshot": (hist(op("a", "inc", 1, 2, value=1), snap(3, 1)), "before the first snapshot"),
            "non-quiescent snapshot": (hist(snap(0, 0), op("a", "inc", 1, 3, value=1), snap(2, 0)), "not quiescent"),
            "unknown key": (hist(snap(0, 0), op("a", "inc", 1, 2, value=1, when="x")), "unknown key"),
            "duplicate id": (hist(snap(0, 0), op("a", "inc", 1, 2, value=1), op("a", "inc", 3, 4, value=2)), "id 'a'"),
            "bool seq": (hist({"seq": True, "state": {"counter": 0, "closed": False}}), "non-negative integer"),
            "decimal seq": ('{"history": [{"seq": 0.5, "state": {"counter": 0, "closed": false}}]}', "non-negative integer"),
            "negative seq": (hist({"seq": -1, "state": {"counter": 0, "closed": False}}), "non-negative integer"),
            "bad outcome": (hist(snap(0, 0), op("a", "inc", 1, 2, outcome="maybe")), "outcome"),
            "neither kind": (hist(snap(0, 0), {"start_seq": 1, "end_seq": 2}), "neither a snapshot"),
            "serial input": (json.dumps({"steps": [{"state": {"counter": 0, "closed": False}}]}), "history"),
            "empty": (hist(), "at least one record"),
        }
        for name, (text, pattern) in cases.items():
            with self.subTest(name):
                self.assert_error(text, pattern)

    def test_unsupported_obs_features_exit_2(self):
        h = hist(snap(0, 0))
        for extra, pattern in (('partition_by = "$.id"\n', "partition_by"),
                               ('rank = "0"\n', "rank"),):
            with self.subTest(extra):
                self.assert_error(h, pattern, obs=extra + OBS_PLAIN)
        ghost = OBS_PLAIN + '[ghost.g]\ntype = "bool"\ninit = "false"\nnext = "false"\n'
        self.assert_error(h, "ghost", obs=ghost)
        self.assert_error(h, "undeclared action", obs=OBS_PLAIN + "[op.dec]\n")
        self.assert_error(h, "unknown key", obs=OBS_PLAIN + "[op.inc]\nresult = {}\n")

    def test_concurrency_width_is_bounded(self):
        n = tc.MAX_CONCURRENCY + 1
        recs = [snap(0, 0)] + [op(f"o{i}", "close", 1 + i, 1000 + i) for i in range(n)]
        self.assert_error(hist(*recs), "pending at once", obs=OBS_PLAIN)

    def test_budget_overrun_is_no_verdict(self):
        recs = [snap(0, 0)] + [op(f"o{i}", "close", 1 + i, 100 + i) for i in range(10)]
        self.assert_error(hist(*recs), "exceeded 50 steps", obs=OBS_PLAIN, work_budget=50)

    def test_unexpected_exception_is_no_verdict(self):
        from unittest import mock

        with mock.patch.object(tc, "_check_history", side_effect=KeyError("boom")):
            with self.assertRaisesRegex(runner.XiryuError, "internal error"):
                tr.run_trace_refine_cli(str(EX / "counter.xry"), str(EX / "obs_counter.toml"),
                                        [str(EX / "counter_linearizable.jsonl")], jsonl=True, concurrent=True)

    def test_cli_option_combinations(self):
        base = [str(EX / "counter.xry"), str(EX / "obs_counter.toml"), str(EX / "counter_linearizable.jsonl")]
        for extra in (["--check-properties"], ["--domain", "state_machine"]):
            with self.subTest(extra):
                p = cli("--concurrent", "--jsonl", *extra, *base)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertEqual(p.stdout, "")
        # A concurrent history or an `[op.*]` table without --concurrent stays an error (unchanged serial path).
        p = cli("--jsonl", *base)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        with tempfile.TemporaryDirectory() as td:
            t = Path(td) / "t.json"
            t.write_text(json.dumps({"steps": [{"state": {"counter": 0, "closed": False}}]}), encoding="utf-8")
            p = cli(str(EX / "counter.xry"), str(EX / "obs_counter.toml"), str(t))
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("unknown top-level key(s) op", p.stderr)


class ReplayTest(unittest.TestCase):
    """The independent replay rejects witnesses the search must never produce."""

    def setUp(self):
        spec = tr._load_spec(SPEC, None, None)
        obs = tr.load_obs(OBS, spec, extra_keys=frozenset({"op"}))
        self.tables, _ = tc.load_op_tables(obs.extra["op"], spec, "obs")
        self.model = tc._Model(spec, 10_000)
        self.h = tc.build_history(tc.parse_history(GOOD, "g", jsonl=True), "g", spec)
        for o in self.h.ops:
            tc._project_op(o, self.tables, True, "g")
        self.images = {0: {"ctr": 0, "closed": False}, 1: {"ctr": 2, "closed": False}, 2: {"ctr": 2, "closed": True}}
        self.ids = [o.id for o in self.h.ops]

    def replay(self, order_ids, ctrs, closed):
        order = [self.ids.index(x) for x in order_ids]
        states = [{"ctr": c, "closed": d} for c, d in zip(ctrs, closed)]
        return tc.replay_linearization(self.model, self.h, len(self.h.events), self.images, order, states, check_init=True)

    def test_good_witness_replays(self):
        self.assertIsNone(self.replay(["b", "a", "c", "d"], [0, 1, 2, 2, 2], [False, False, False, True, True]))

    def test_bad_witnesses_are_refused(self):
        self.assertIn("is not admissible", self.replay(["a", "b", "c", "d"], [0, 1, 2, 2, 2], [False, False, False, True, True]))
        self.assertIn("not admissible", self.replay(["b", "a", "d", "c"], [0, 1, 2, 2, 2], [False, False, False, False, True]))
        self.assertIn("ended before it started",
                      self.replay(["b", "c", "a", "d"], [0, 1, 1, 2, 2], [False, False, True, True, True]))
        self.assertIn("disagrees with the snapshot",
                      self.replay(["b", "a", "c", "d"], [0, 1, 1, 1, 1], [False, False, False, True, True]))
        self.assertIn("init", self.replay(["b", "a", "c", "d"], [1, 1, 2, 2, 2], [False, False, False, True, True]))


def _random_history(rng: random.Random) -> str:
    n = rng.randint(1, 4)
    seqs = rng.sample(range(1, 4 * n + 4), 2 * n + 1)
    seqs.sort()
    final = seqs.pop()
    pts = seqs[:]
    rng.shuffle(pts)
    recs = [snap(0, 0)]
    for i in range(n):
        s, e = sorted((pts[2 * i], pts[2 * i + 1]))
        act = rng.choice(["inc", "inc", "inc", "close"])
        outcome = rng.choice(["applied", "applied", "applied", "rejected"])
        rec = op(f"o{i}", act, s, e, outcome=outcome)
        if act == "inc" and outcome == "applied":
            rec["response"] = {"value": rng.randint(1, min(3, n))}
        if act == "inc" and outcome == "rejected":
            rec["response"] = {"error": rng.choice(["closed", "full"])}
        recs.append(rec)
    if rng.random() < 0.6:
        recs.append(snap(final, rng.randint(0, min(3, n)), rng.random() < 0.3))
    return hist(*recs)


# Counter with a no-op `ping`: long `ping` intervals leave the position ranges of the other operations
# wide, so real-time order is enforced by the CNF's ordering clauses, not by the ranges alone.
PING_SPEC = SPEC.replace("action close:", "action ping: ctr >= 0 => next.ctr == ctr\naction close:")
PING_OBS = OBS + "[op.ping]\n"


def _random_ping_history(rng: random.Random) -> str:
    n = rng.randint(2, 5)
    recs = [snap(0, 0)]
    t = 1
    for i in range(n):
        if rng.random() < 0.4:
            s, e = t, t + 1000 + 10 * i  # long-running ping overlapping later operations
            recs.append(op(f"p{i}", "ping", s, e))
        else:
            s, e = t, t + rng.randint(1, 4)
            recs.append(op(f"i{i}", "inc", s, e, value=rng.randint(1, 3)))
        t = s + rng.randint(1, 3) * 7 + (0 if rng.random() < 0.5 else 5)
    return hist(*recs)


@requires_cadical
class EncodingDifferentialTest(unittest.TestCase):
    """The certificate CNF is satisfiable exactly when the explicit search finds a linearization."""

    def _agree(self, spec_text: str, obs_text: str, texts: list[str]) -> dict[str, int]:
        spec = tr._load_spec(spec_text, None, None)
        obs = tr.load_obs(obs_text, spec, extra_keys=frozenset({"op"}))
        tables, _ = tc.load_op_tables(obs.extra["op"], spec, "obs")
        seen = {"CONFORMS": 0, "NON_LINEARIZABLE": 0}
        for case, text in enumerate(texts):
            rep = run(text, spec=spec_text, obs=obs_text)  # generated histories are well formed: no error expected
            status = one(rep)["status"]
            if status not in seen:
                continue
            seen[status] += 1
            h = tc.build_history(tc.parse_history(text, "r", jsonl=False), "r", spec)
            model = tc._Model(spec, 100_000)
            images = {}
            for i, sn in enumerate(h.snaps):
                images[i], _g, _r = tr._project(obs, sn.raw, None, None, "r")
            for o in h.ops:
                tc._project_op(o, tables, True, "r")
            compiled, _x, _o = tc.history_cnf(model, h, len(h.events), images, check_init=True)
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "c.cnf"
                p.write_bytes(runner._dimacs(compiled))
                code = subprocess.run([runner.find_cadical(), "-q", str(p)], capture_output=True).returncode
            with self.subTest(case=case, history=text):
                self.assertEqual(code, 10 if status == "CONFORMS" else 20)
        return seen

    def test_random_histories_agree(self):
        rng = random.Random(2929)
        seen = self._agree(SPEC, OBS, [_random_history(rng) for _ in range(200)])
        self.assertGreater(seen["CONFORMS"], 10)
        self.assertGreater(seen["NON_LINEARIZABLE"], 10)

    def test_random_histories_with_hidden_rules_trans_and_projections_agree(self):
        spec = ("mode bmc\nsteps 6\nenum ph = idle | busy | done\nvar lock\nint n 0..2\n"
                "init ph == idle and not lock and n == 0\nrule not (ph == done and lock)\n"
                "trans lock -> next.n >= n\n"
                "action take: not lock and ph != done => next.lock and next.ph == busy\n"
                "action give: lock => not next.lock\n"
                "action bump: n < 2 => next.n == n + 1\n"
                "action finish: ph == busy and not lock => next.ph == done\nforbid false\n")
        obs = ('schema = "xiryu-obs/v1"\nhidden = ["lock"]\n[map]\nph = "$.ph"\nn = "$.n"\n'
               '[op.take]\npost = { lock = "$.response.locked" }\n'
               '[op.bump]\npre = { n = "$.args.n" }\n'
               '[op.give]\nrejected = { lock = "$.response.held" }\n[op.finish]\n')

        def gen(rng: random.Random) -> str:
            k = rng.randint(1, 4)
            pts = sorted(rng.sample(range(1, 40), 2 * k + 2))
            mid, last = pts[k], pts[-1]
            body = pts[:k] + pts[k + 1:-1]
            rng.shuffle(body)
            recs = [{"seq": 0, "state": {"ph": "idle", "n": 0}}]
            for i in range(k):
                s_, e_ = sorted((body[2 * i], body[2 * i + 1]))
                act = rng.choice(["take", "give", "bump", "finish"])
                outcome = rng.choice(["applied", "applied", "rejected"])
                rec = {"id": f"o{i}", "action": act, "start_seq": s_, "end_seq": e_, "outcome": outcome}
                if act == "take" and outcome == "applied":
                    rec["response"] = {"locked": rng.random() < 0.8}
                if act == "bump" and outcome == "applied":
                    rec["args"] = {"n": rng.randint(0, 2)}
                if act == "give" and outcome == "rejected":
                    rec["response"] = {"held": rng.random() < 0.3}
                recs.append(rec)
            if not any(r.get("start_seq", 0) < mid < r.get("end_seq", 0) for r in recs[1:]) and rng.random() < 0.5:
                recs.append({"seq": mid, "state": {"ph": rng.choice(["idle", "busy", "done"]), "n": rng.randint(0, 2)}})
            recs.append({"seq": last, "state": {"ph": rng.choice(["idle", "busy", "done"]), "n": rng.randint(0, 2)}})
            return hist(*recs)

        rng = random.Random(3131)
        seen = self._agree(spec, obs, [gen(rng) for _ in range(400)])
        self.assertGreater(seen["CONFORMS"], 5)
        self.assertGreater(seen["NON_LINEARIZABLE"], 20)

    def test_real_time_order_beyond_position_ranges(self):
        # a < b in real time; the pings overlap both, so a's and b's position ranges overlap.
        h = hist(snap(0, 0), op("a", "inc", 10, 30, value=2), op("c", "ping", 20, 90), op("d", "ping", 25, 95),
                 op("b", "inc", 40, 50, value=1))
        self.assertEqual(one(run(h, spec=PING_SPEC, obs=PING_OBS))["status"], "NON_LINEARIZABLE")
        swapped = h.replace('"value": 2', '"value": 9').replace('"value": 1', '"value": 2').replace('"value": 9', '"value": 1')
        self.assertEqual(one(run(swapped, spec=PING_SPEC, obs=PING_OBS))["status"], "CONFORMS")
        self._agree(PING_SPEC, PING_OBS, [h, swapped])
        rng = random.Random(4646)
        seen = self._agree(PING_SPEC, PING_OBS, [_random_ping_history(rng) for _ in range(150)])
        self.assertGreater(seen["CONFORMS"], 5)
        self.assertGreater(seen["NON_LINEARIZABLE"], 5)


@requires_cadical
@requires_kernel
class CertificateTest(unittest.TestCase):
    def test_lost_update_certificate_is_kernel_checked_and_tamper_evident(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "certs"
            rep = run(LOST, jsonl=True, certificate_dir=d)
            cert = one(rep)["certificate"]
            self.assertEqual(cert["status"], "KERNEL_ACCEPTED", cert)
            self.assertIn("replays as a linearization", cert["cross_check"])
            cnf, drat = d / "trace0.cnf", d / "trace0.drat"
            ok = subprocess.run([str(KERNEL_BIN), str(cnf), str(drat)], capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("VERIFIED (UNSAT)", ok.stdout)
            # The proof does not certify the CNF of the linearizable history.
            spec = tr._load_spec(SPEC, None, None)
            obs = tr.load_obs(OBS, spec, extra_keys=frozenset({"op"}))
            tables, _ = tc.load_op_tables(obs.extra["op"], spec, "obs")
            h = tc.build_history(tc.parse_history(GOOD, "g", jsonl=True), "g", spec)
            for o in h.ops:
                tc._project_op(o, tables, True, "g")
            images = {i: tr._project(obs, sn.raw, None, None, "g")[0] for i, sn in enumerate(h.snaps)}
            other, _x, _o = tc.history_cnf(tc._Model(spec, 10_000), h, len(h.events), images, check_init=True)
            swapped = Path(td) / "other.cnf"
            swapped.write_bytes(runner._dimacs(other))
            bad = subprocess.run([str(KERNEL_BIN), str(swapped), str(drat)], capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0, bad.stdout)
            # Dropping the response clauses (the lost update's evidence) makes the CNF satisfiable: refused.
            lines = cnf.read_text().splitlines()
            header, body = lines[0], lines[1:]
            kept = [c for c in body if len(c.split()) != 3]  # remove every binary clause
            weakened = Path(td) / "weak.cnf"
            weakened.write_text(f"p cnf {header.split()[2]} {len(kept)}\n" + "\n".join(kept) + "\n")
            bad2 = subprocess.run([str(KERNEL_BIN), str(weakened), str(drat)], capture_output=True, text=True)
            self.assertNotEqual(bad2.returncode, 0, bad2.stdout)
            # A truncated proof is refused.
            drat.write_bytes(drat.read_bytes()[: max(0, len(drat.read_bytes()) // 3)])
            bad3 = subprocess.run([str(KERNEL_BIN), str(cnf), str(drat)], capture_output=True, text=True)
            self.assertNotEqual(bad3.returncode, 0, bad3.stdout)

    def test_kernel_refusal_writes_no_certificate(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "fake-kernel"
            fake.write_text(speaks_protocol("#!/bin/sh\necho 'REJECTED' >&2\nexit 1\n"), encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            d = Path(td) / "certs"
            env = dict(os.environ, XIRYU_KERNEL=str(fake))
            p = cli("--concurrent", "--jsonl", "--emit-certificate", str(d), str(EX / "counter.xry"),
                    str(EX / "obs_counter.toml"), str(EX / "counter_lost_update.jsonl"), env=env)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertFalse((d / "trace0.cnf").exists())
            self.assertEqual(p.stdout, "")

    def test_certificate_for_snapshot_failure_and_not_applicable(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            h = hist(snap(0, 0), op("a", "inc", 1, 4), op("b", "inc", 2, 3), snap(5, 1))
            cert = one(run(h, obs=OBS_PLAIN, certificate_dir=d))["certificate"]
            self.assertEqual((cert["status"], cert["prefix_events"]), ("KERNEL_ACCEPTED", 3))
            err = hist(snap(0, 0), op("a", "inc", 1, 2, outcome="error"))
            self.assertEqual(one(run(err, certificate_dir=d))["certificate"]["status"], "NOT_APPLICABLE")
            init = hist(snap(0, 2))
            self.assertEqual(one(run(init, certificate_dir=d))["certificate"]["status"], "KERNEL_ACCEPTED")


@requires_cadical
@requires_kernel
class ExampleSpecVerifiedTest(unittest.TestCase):
    def test_counter_spec_checks(self):
        p = subprocess.run([sys.executable, str(CLI), "check", str(EX / "counter.xry")], cwd=str(REPO),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[xiryu] Result: VERIFIED", p.stdout)


if __name__ == "__main__":
    unittest.main()
