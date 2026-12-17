"""Tests for serial trace refinement with a JSON observation projection (`xiryu-forge/delegate.py trace refine`, #29 Phase 1)."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, REPO

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import runner
import trace_refine as tr

EX = REPO / "examples" / "trace_refine"
APPROVAL_SPEC = (EX / "approval.xry").read_text(encoding="utf-8").replace("\r\n", "\n")
APPROVAL_OBS = (EX / "obs.toml").read_text(encoding="utf-8").replace("\r\n", "\n")
GOOD = json.loads((EX / "good.json").read_text(encoding="utf-8"))


def _run(spec: str, obs: str, *traces: dict | str, **kw) -> dict:
    items = []
    for i, t in enumerate(traces):
        items.append((f"t{i}", t if isinstance(t, str) else json.dumps(t)))
    return tr.check_traces(spec, obs, items, **kw)


def _one(rep: dict) -> dict:
    assert len(rep["traces"]) == 1
    return rep["traces"][0]


def _steps(*states, actions=None) -> dict:
    out = []
    for i, st in enumerate(states):
        rec = {"state": st}
        if actions is not None and i > 0 and actions[i - 1] is not None:
            rec["action"] = actions[i - 1]
        out.append(rec)
    return {"steps": out}


def _cli(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI), "trace", "refine", *args],
        cwd=str(REPO),
        input=stdin.decode() if stdin is not None else None,
        capture_output=True,
        text=True,
        timeout=60,
    )


# Small spec used by the projection-language tests: every variable kind.
KIND_SPEC = """\
mode bmc
steps 2
enum st = idle | busy
var flag
int n 0..3
init st == idle
action go: st == idle => next.st == busy
forbid false
"""


def _kind_obs(st="'$.s'", flag="'$.f'", n="'$.n'", extra="") -> str:
    return f'schema = "xiryu-obs/v1"\n{extra}\n[map]\nst = {st}\nflag = {flag}\nn = {n}\n'


ALLOW = 'unmapped_fields = "allow"'


def _kind_state(**kw):
    base = {"s": "idle", "f": False, "n": 0}
    base.update(kw)
    return base


class ExampleTest(unittest.TestCase):
    """The shipped reference example (examples/trace_refine) through the CLI."""

    def test_good_trace_conforms_with_hidden_ghost_rank_and_coverage(self):
        proc = _cli(str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "good.json"), "--json-out", "-")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)
        self.assertEqual(rep["schema"], "xiryu-trace-refine/v1")
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertIn("not a proof", rep["assurance"])
        steps = _one(rep)["steps"]
        # Ghost history survives the overwritten `status`.
        self.assertEqual([s["ghost"]["was_rejected"] for s in steps], [False] * 3 + [True] * 6)
        # Step 2 has no label and is inferred as `submit`.
        self.assertEqual(steps[2]["certain_label"], "submit")
        # Steps 6/7 are ambiguous (stutter or hidden `audit`), but backward pruning fixes `audited` at 7.
        self.assertEqual(steps[6]["explanations"], ["<stutter>", "audit"])
        self.assertIsNone(steps[6]["abstract"])
        self.assertTrue(steps[7]["abstract"]["audited"])
        self.assertEqual([s["rank"] for s in steps], [0, 0, 0, 0, 0, 2, 1, 0, 0])
        cov = rep["coverage"]
        self.assertEqual(cov["actions_covered"], ["add_line", "submit", "reject", "approve", "pay"])
        self.assertEqual(cov["actions_possibly_covered"], ["audit"])
        self.assertEqual(cov["actions_uncovered"], ["audit"])

        text = _cli(str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "good.json"))
        self.assertEqual(text.returncode, 0)
        self.assertIn("[trace] Result: CONFORMS", text.stdout)
        self.assertIn("not a proof", text.stdout)
        self.assertIn("Action coverage: 5/6 (uncovered: audit)", text.stdout)

    def test_require_action_coverage_exit_3(self):
        proc = _cli(str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "good.json"), "--require-action-coverage")
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("[trace] Result: COVERAGE_INSUFFICIENT", proc.stdout)

    def test_self_approval_is_refinement_violation(self):
        proc = _cli(str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "self_approval.json"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("REFINEMENT_VIOLATED (EFFECT_MISMATCH) at step 5", proc.stdout)

    def test_unknown_status_is_map_not_total(self):
        proc = _cli("--jsonl", str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "unknown_status.jsonl"))
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("INVALID_TRACE (MAP_NOT_TOTAL) at step 2", proc.stdout)


class FaultInjectionTest(unittest.TestCase):
    """Deliberately broken traces / projections of the conforming example must never CONFORM."""

    def _mutated(self, fn) -> dict:
        doc = copy.deepcopy(GOOD)
        fn(doc["steps"])
        return doc

    def test_trace_mutations_are_rejected(self):
        def self_approve(s):
            for st in s[5:]:
                st["state"]["approved_by"] = st["state"]["requester_id"]

        def drop_reject(s):
            del s[3]

        def skip_audit(s):
            del s[6:8]
            s[5]["state"]["jobs"] = s[6]["state"]["jobs"]

        def too_many_lines(s):
            s[1]["state"]["lines"] = [{"sku": "x"}] * 4

        def extra_field(s):
            s[4]["state"]["debug"] = {"trace_id": "abc"}

        def lowercase_status(s):
            s[2]["state"]["status"] = "pending"

        def stuck_jobs(s):
            # The internal steps no longer make progress: the second stutter cannot decrease rank.
            for st in s[6:8]:
                st["state"]["jobs"] = copy.deepcopy(s[5]["state"]["jobs"])

        def pay_without_approval(s):
            s[5]["state"]["status"] = "PAID"
            del s[5]["action"]

        def reopened(s):
            s[8]["state"]["status"] = "DRAFT"

        cases = {
            "self_approve": (self_approve, "REFINEMENT_VIOLATED", "EFFECT_MISMATCH", 5),
            "drop_reject": (drop_reject, "REFINEMENT_VIOLATED", "GUARD_FALSE", 3),
            "skip_audit": (skip_audit, "REFINEMENT_VIOLATED", "GUARD_FALSE", 6),
            "too_many_lines": (too_many_lines, "INVALID_TRACE", "MAP_NOT_TOTAL", 1),
            "extra_field": (extra_field, "INVALID_TRACE", "UNMAPPED_FIELD", 4),
            "lowercase_status": (lowercase_status, "INVALID_TRACE", "MAP_NOT_TOTAL", 2),
            "stuck_jobs": (stuck_jobs, "REFINEMENT_VIOLATED", "STUTTER_NOT_DECREASING", 7),
            "pay_without_approval": (pay_without_approval, "REFINEMENT_VIOLATED", "NO_MATCHING_TRANSITION", 5),
            "reopened": (reopened, "REFINEMENT_VIOLATED", "EFFECT_MISMATCH", 8),
        }
        for name, (fn, status, reason, step) in cases.items():
            with self.subTest(mutation=name):
                rep = _run(APPROVAL_SPEC, APPROVAL_OBS, self._mutated(fn))
                res = _one(rep)
                self.assertEqual((rep["status"], res["reason_code"], res["failed_step"]), (status, reason, step))
                self.assertEqual(res["failing_prefix_length"], step + 1)
                self.assertNotEqual(rep["exit_code"], 0)

    def test_missing_json_key_is_exit_2(self):
        doc = copy.deepcopy(GOOD)
        del doc["steps"][3]["state"]["approved_by"]
        with self.assertRaisesRegex(runner.XiryuError, r"step 3: map sod_ok: JSON path \$\.approved_by is undefined"):
            _run(APPROVAL_SPEC, APPROVAL_OBS, doc)

    def test_projection_mutations_are_rejected(self):
        # Without the ghost, the erased history cannot explain `reject`.
        no_ghost = APPROVAL_OBS.replace('ever_rejected = "ghost.was_rejected"', 'ever_rejected = "false"')
        self.assertNotEqual(no_ghost, APPROVAL_OBS)
        res = _one(_run(APPROVAL_SPEC, no_ghost, GOOD))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("EFFECT_MISMATCH", 3))

        # Pinning the hidden variable instead of tracking it rejects the real implementation behaviour.
        pinned = APPROVAL_OBS.replace('hidden = ["audited"]', "").replace("[map]\n", '[map]\naudited = "false"\n')
        res = _one(_run(APPROVAL_SPEC, pinned, GOOD))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("GUARD_FALSE", 8))

        # A projection that is not exclusive is caught on the first state where two branches hold.
        overlap = APPROVAL_OBS.replace(
            '$.status == "PENDING" -> submitted', '($.status == "PENDING" or $.status == "DRAFT") -> submitted'
        )
        res = _one(_run(APPROVAL_SPEC, overlap, GOOD))
        self.assertEqual((res["status"], res["reason_code"], res["failed_step"]), ("INVALID_TRACE", "MAP_NOT_TOTAL", 0))
        self.assertIn("not exclusive", res["diagnostic"]["detail"])

        # Dropping `ignore` exposes the unread fields.
        no_ignore = APPROVAL_OBS.replace('ignore = ["$.id", "$.updated_at"]', "")
        res = _one(_run(APPROVAL_SPEC, no_ignore, GOOD))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("UNMAPPED_FIELD", 0))
        self.assertIn("$.id", res["diagnostic"]["detail"])
        self.assertIn("$.updated_at", res["diagnostic"]["detail"])


class ProjectionLanguageTest(unittest.TestCase):
    def _image(self, obs: str, state, spec: str = KIND_SPEC) -> dict:
        trace = f'{{"steps": [{{"state": {state}}}]}}' if isinstance(state, str) else {"steps": [{"state": state}]}
        rep = _run(spec, obs, trace, check_init=False)
        res = _one(rep)
        self.assertEqual(rep["status"], "CONFORMS", res)
        return res["steps"][0]["observed"]

    def test_strict_json_rejects_duplicates_and_non_finite(self):
        obs = _kind_obs()
        for bad, msg in (
            ('{"steps": [{"state": {"s": "idle", "s": "busy", "f": false, "n": 0}}]}', "duplicate JSON key"),
            ('{"steps": [{"state": {"s": "idle", "f": false, "n": NaN}}]}', "non-standard JSON constant"),
            ('{"steps": [{"state": {"s": "idle", "f": false, "n": Infinity}}]}', "non-standard JSON constant"),
            ('{"steps": [{"state": {}, "extra": 1}]}', "unknown key"),
            ('{"steps": [{"state": {}, "action": "go"}]}', "step 0 must not specify"),
            ('{"steps": []}', "at least 1 step"),
            ('{"steps": [{"state": {}}], "loop_start": 0}', "unknown top-level"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(runner.XiryuError, msg):
                    _run(KIND_SPEC, obs, bad)

    def test_decimal_numbers_are_exact(self):
        obs = _kind_obs(flag="'$.a + $.b == 0.3'", n="'$.price * 100 - 1229'", extra='ignore = ["$.f", "$.n"]')
        img = self._image(obs, '{"s": "idle", "f": false, "n": 0, "a": 0.1, "b": 0.2, "price": 12.31}')
        self.assertEqual(img, {"st": "idle", "flag": True, "n": 2})
        # 2.0 is an integer; 2.5 is not in the int domain.
        self.assertEqual(self._image(_kind_obs(), '{"s": "idle", "f": false, "n": 2.0}')["n"], 2)
        rep = _run(KIND_SPEC, _kind_obs(), '{"steps": [{"state": {"s": "idle", "f": false, "n": 2.5}}]}')
        self.assertEqual(_one(rep)["reason_code"], "MAP_NOT_TOTAL")
        self.assertIn("non-integral", _one(rep)["diagnostic"]["detail"])

    def test_paths_exists_coalesce_is_null(self):
        obs = _kind_obs(
            st="'case { exists($.job.owner) -> busy; else -> idle }'",
            flag="'is_null($.job.owner) == false and coalesce($.missing, $.job[\"pri ority\"], 9) == 1'",
            n="'coalesce($.opt.n, 0)'",
            extra='ignore = ["$.s", "$.f", "$.n"]',
        )
        img = self._image(obs, _kind_state(job={"owner": "u1", "pri ority": 1}))
        self.assertEqual(img, {"st": "busy", "flag": True, "n": 0})
        # The same path without exists()/coalesce() is an error (exit 2), not a silent false.
        with self.assertRaisesRegex(runner.XiryuError, r"JSON path \$\.job\.owner is undefined"):
            _run(KIND_SPEC, _kind_obs(flag="'is_null($.job.owner)'", extra='ignore = ["$"]'), {"steps": [{"state": _kind_state()}]})
        # Indexing past the end of an array is undefined too.
        with self.assertRaisesRegex(runner.XiryuError, r"\$\.xs\[2\] is undefined"):
            _run(KIND_SPEC, _kind_obs(n="'$.xs[2]'", extra=ALLOW), {"steps": [{"state": _kind_state(xs=[1, 2])}]})

    def test_dynamic_scalar_equality_and_type_errors(self):
        obs = _kind_obs(flag="'$.approver != $.requester'", extra=ALLOW)
        a = "0b9f7c4e-1111-4a2b-9c3d-000000000001"
        b = "0b9f7c4e-1111-4a2b-9c3d-000000000002"
        self.assertTrue(self._image(obs, _kind_state(approver=a, requester=b))["flag"])
        self.assertFalse(self._image(obs, _kind_state(approver=a, requester=a))["flag"])
        for state, msg in (
            (_kind_state(approver=a, requester=7), "cannot compare string with number"),
            (_kind_state(approver=True, requester=1), "cannot compare bool with number"),
            (_kind_state(approver=[a], requester=[a]), "only scalars"),
        ):
            with self.subTest(state=state):
                with self.assertRaisesRegex(runner.XiryuError, msg):
                    _run(KIND_SPEC, obs, {"steps": [{"state": state}]})
        # No truthiness: a string is not a boolean.
        with self.assertRaisesRegex(runner.XiryuError, "expected bool, got string"):
            _run(KIND_SPEC, _kind_obs(flag="'$.f'"), {"steps": [{"state": _kind_state(f="yes")}]})
        with self.assertRaisesRegex(runner.XiryuError, "operand of `and` must be a boolean"):
            _run(KIND_SPEC, _kind_obs(flag="'$.f and $.n'"), {"steps": [{"state": _kind_state(f=True, n=1)}]})

    def test_array_aggregates(self):
        items = [{"k": "a", "ok": True}, {"k": "b", "ok": False}, {"k": "a", "ok": True}]
        obs = _kind_obs(
            st="'case { any($.items, @.ok == false) -> busy; else -> idle }'",
            flag="'all($.items, exists(@.k)) and contains($.tags, \"x\") and not contains($.tags, \"y\")'",
            n="'count($.items, @.k == \"a\") + len($.tags) - 2'",
            extra='ignore = ["$.s", "$.f", "$.n"]',
        )
        img = self._image(obs, _kind_state(items=items, tags=["x", "z"]))
        self.assertEqual(img, {"st": "busy", "flag": True, "n": 2})
        with self.assertRaisesRegex(runner.XiryuError, "count\\(\\) needs an array, got object"):
            _run(KIND_SPEC, _kind_obs(n="'count($.items, true)'", extra=ALLOW), {"steps": [{"state": _kind_state(items={})}]})

    def test_case_totality_and_int_range(self):
        two = _kind_obs(st="'case { $.n >= 0 -> idle; $.n >= 1 -> busy }'", extra=ALLOW)
        self.assertEqual(self._image(two, _kind_state(n=0))["st"], "idle")
        res = _one(_run(KIND_SPEC, two, {"steps": [{"state": _kind_state(n=1)}]}))
        self.assertEqual((res["status"], res["reason_code"]), ("INVALID_TRACE", "MAP_NOT_TOTAL"))
        self.assertIn("case branches 1, 2", res["diagnostic"]["detail"])
        partial = _kind_obs(st="'case { $.n == 0 -> idle }'", extra=ALLOW)
        res = _one(_run(KIND_SPEC, partial, {"steps": [{"state": _kind_state(n=2)}]}))
        self.assertEqual(res["reason_code"], "MAP_NOT_TOTAL")
        self.assertIn("not exhaustive", res["diagnostic"]["detail"])
        # int out of range: MAP_NOT_TOTAL unless clamp() is explicit.
        res = _one(_run(KIND_SPEC, _kind_obs(), {"steps": [{"state": _kind_state(n=7)}]}))
        self.assertEqual(res["reason_code"], "MAP_NOT_TOTAL")
        self.assertIn("outside int 0..3", res["diagnostic"]["detail"])
        self.assertEqual(self._image(_kind_obs(n="'clamp($.n, 0, 3)'"), _kind_state(n=7))["n"], 3)
        # enum value outside the domain.
        res = _one(_run(KIND_SPEC, _kind_obs(), {"steps": [{"state": _kind_state(s="sleeping")}]}))
        self.assertEqual(res["reason_code"], "MAP_NOT_TOTAL")

    def test_unmapped_fields_ignore_wildcard_and_allow(self):
        state = _kind_state(meta={"a": 1}, rows=[{"id": 1, "ts": "x"}, {"id": 2, "ts": "y"}])
        res = _one(_run(KIND_SPEC, _kind_obs(), {"steps": [{"state": state}]}))
        self.assertEqual(res["reason_code"], "UNMAPPED_FIELD")
        self.assertIn("$.meta.a", res["diagnostic"]["detail"])
        self.assertIn("$.rows[1].ts", res["diagnostic"]["detail"])
        ok = _kind_obs(extra='ignore = ["$.meta", "$.rows[*].ts", "$.rows[*].id"]')
        self.assertEqual(self._image(ok, state)["st"], "idle")
        partial = _kind_obs(extra='ignore = ["$.meta", "$.rows[*].ts"]')
        res = _one(_run(KIND_SPEC, partial, {"steps": [{"state": state}]}))
        self.assertIn("$.rows[0].id", res["diagnostic"]["detail"])
        allow = _kind_obs(extra='unmapped_fields = "allow"')
        self.assertEqual(self._image(allow, state)["st"], "idle")
        # Empty containers and a scalar root are values too.
        res = _one(_run(KIND_SPEC, _kind_obs(), {"steps": [{"state": _kind_state(tags=[])}]}))
        self.assertIn("$.tags", res["diagnostic"]["detail"])


class ObsStaticErrorTest(unittest.TestCase):
    def test_static_errors_exit_2(self):
        cases = [
            ("schema = \"v0\"\n[map]\nst='$.s'\nflag='$.f'\nn='$.n'\n", "schema"),
            (_kind_obs(extra="bogus = 1"), "unknown top-level key"),
            ('schema = "xiryu-obs/v1"\n[map]\nst = \'$.s\'\nflag = \'$.f\'\n', "neither mapped nor `hidden`: n"),
            (_kind_obs(extra='hidden = ["n"]'), "both mapped and listed in `hidden`"),
            (_kind_obs(extra='hidden = ["zz"]'), "undeclared abstract variable 'zz'"),
            (_kind_obs() + "zz = 'true'\n", "undeclared abstract variable 'zz'"),
            (_kind_obs(flag="'ghost.nope'"), "unknown ghost variable 'nope'"),
            (_kind_obs(flag="'@.x'"), "only allowed inside the predicate"),
            (_kind_obs(flag="'$prev.f'"), "only allowed in ghost `next`"),
            (_kind_obs(st="'case { true -> sleeping }'"), "'sleeping' is not a value"),
            (_kind_obs(flag="'case { true -> yes }'"), "bare identifier 'yes'"),
            (_kind_obs(flag="'exists($.a, $.b)'"), "exists\\(\\) takes 1"),
            (_kind_obs(flag="'exists(len($.a))'"), "exists\\(\\) takes a JSON path"),
            (_kind_obs(flag="'$.a == $.b == $.c'"), "chained comparison"),
            (_kind_obs(flag="'foo'"), "unknown identifier 'foo'"),
            (_kind_obs(flag="'$.a ='"), "unexpected character"),
            (_kind_obs(flag="'case { else -> true; $.x -> false }'"), "`else` must be the last"),
            (_kind_obs(extra='ignore = ["len($.a)"]'), "must be a `\\$...` path"),
            (_kind_obs(extra='unmapped_fields = "maybe"'), "unmapped_fields"),
            (_kind_obs(extra="rank = 'case { true -> idle }'"), "bare identifier"),
            (_kind_obs() + "[ghost.g]\ntype = \"int\"\ninit = '0'\nnext = '0'\n", "range = \\[lo, hi\\]"),
            (_kind_obs() + "[ghost.g]\ntype = \"bool\"\ninit = 'ghost.g'\nnext = 'false'\n", "ghost variables are not allowed here"),
            (_kind_obs() + "[ghost.g]\ntype = \"bool\"\ninit = 'false'\n", "`next` expression"),
            (_kind_obs() + "[ghost.g]\ntype = \"bool\"\ninit = 'false'\nnext = 'true'\nextra = 1\n", "unknown key"),
            ("schema = 'xiryu-obs/v1'\n[map\n", "invalid TOML"),
        ]
        for obs, msg in cases:
            with self.subTest(msg=msg):
                with self.assertRaisesRegex(tr.ObsError, msg):
                    _run(KIND_SPEC, obs, {"steps": [{"state": _kind_state()}]})

    def test_hidden_budget(self):
        spec = "mode bmc\nsteps 1\n" + "".join(f"var h{i}\n" for i in range(13)) + "var x\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\nhidden = [' + ", ".join(f'"h{i}"' for i in range(13)) + ']\n[map]\nx = "$.x"\n'
        with self.assertRaisesRegex(tr.ObsError, "more than 4096"):
            _run(spec, obs, {"steps": [{"state": {"x": True}}]})


SEQ_SPEC = """\
mode bmc
steps 4
enum ph = a | b | c
int k 0..2
init ph == a and k == 0
assume not (ph == c and k == 2)
action ab: ph == a => next.ph == b
action bc: ph == b => next.ph == c
action inc: k < 2 => next.k == k + 1
trans next.ph == c -> ph != a
forbid false
"""
SEQ_OBS = 'schema = "xiryu-obs/v1"\n[map]\nph = "$.ph"\nk = "$.k"\n'


def _seq(*pairs, actions=None):
    return _steps(*({"ph": p, "k": k} for p, k in pairs), actions=actions)


class RefinementSemanticsTest(unittest.TestCase):
    def test_stutter_inference_and_explicit_actions(self):
        rep = _run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("a", 0), ("b", 0), ("b", 1), ("c", 1)))
        res = _one(rep)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertEqual([s["certain_label"] for s in res["steps"]], [None, "<stutter>", "ab", "inc", "bc"])
        self.assertEqual(rep["coverage"]["stutter_steps"], 1)
        rep = _run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 0), ("b", 1), actions=["ab", "inc"]))
        self.assertEqual(rep["status"], "CONFORMS")

    def test_reason_codes(self):
        cases = [
            (_seq(("b", 0)), "INIT_VIOLATED", 0),
            (_seq(("a", 0), ("b", 0), ("c", 2)), "ASSUME_VIOLATED", 2),
            (_seq(("a", 0), ("b", 0), actions=["bc"]), "GUARD_FALSE", 1),
            (_seq(("a", 0), ("a", 1), actions=["ab"]), "EFFECT_MISMATCH", 1),
            (_seq(("a", 0), ("b", 1)), "NO_MATCHING_TRANSITION", 1),
            (_seq(("a", 0), ("c", 0)), "NO_MATCHING_TRANSITION", 1),
        ]
        # `trans` constrains action steps: `jump` allows a -> c, but `trans` forbids it (inferred and labelled).
        jump_spec = SEQ_SPEC + "action jump: ph == a => next.ph == c\n"
        cases += [
            (_seq(("a", 0), ("c", 0)), "NO_MATCHING_TRANSITION", 1, jump_spec),
            (_seq(("a", 0), ("c", 0), actions=["jump"]), "EFFECT_MISMATCH", 1, jump_spec),
        ]
        for trace, reason, step, *spec in cases:
            with self.subTest(reason=reason):
                rep = _run(spec[0] if spec else SEQ_SPEC, SEQ_OBS, trace)
                res = _one(rep)
                self.assertEqual((rep["status"], rep["exit_code"]), ("REFINEMENT_VIOLATED", 1))
                self.assertEqual((res["reason_code"], res["failed_step"]), (reason, step))
        # --no-check-init lets a trace start mid-run, but `assume` still applies.
        self.assertEqual(_run(SEQ_SPEC, SEQ_OBS, _seq(("b", 0), ("c", 0)), check_init=False)["status"], "CONFORMS")
        rep = _run(SEQ_SPEC, SEQ_OBS, _seq(("c", 2)), check_init=False)
        self.assertEqual(_one(rep)["reason_code"], "ASSUME_VIOLATED")

    def test_undeclared_action_label_is_exit_2(self):
        with self.assertRaisesRegex(runner.XiryuError, "undeclared action 'zz'"):
            _run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 0), actions=["zz"]))
        with self.assertRaisesRegex(runner.XiryuError, "spec has no actions"):
            _run("mode bmc\nsteps 1\nvar x\ntrans true\nforbid false\n", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n',
                 _steps({"x": False}, {"x": True}, actions=["go"]))

    def test_trans_only_spec(self):
        spec = "mode bmc\nsteps 2\nint c 0..3\ninit c == 0\ntrans next.c == c + 1\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\n[map]\nc = "$.c"\n'
        rep = _run(spec, obs, _steps({"c": 0}, {"c": 0}, {"c": 1}, {"c": 2}))
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertEqual([s["certain_label"] for s in _one(rep)["steps"]], [None, "<stutter>", "<trans>", "<trans>"])
        res = _one(_run(spec, obs, _steps({"c": 0}, {"c": 2})))
        self.assertEqual(res["reason_code"], "NO_MATCHING_TRANSITION")

    def test_rank_stutter_decreases_and_non_negative(self):
        obs = SEQ_OBS.replace("[map]", 'rank = "$.work"\nignore = ["$.work"]\n[map]')

        def tr_(*rows, actions=None):
            return _steps(*({"ph": p, "k": k, "work": w} for p, k, w in rows), actions=actions)

        ok = _run(SEQ_SPEC, obs, tr_(("a", 0, 3), ("a", 0, 2), ("a", 0, 0), ("b", 0, 5)))
        self.assertEqual(ok["status"], "CONFORMS")
        self.assertEqual([s["rank"] for s in _one(ok)["steps"]], [3, 2, 0, 5])
        res = _one(_run(SEQ_SPEC, obs, tr_(("a", 0, 3), ("a", 0, 3))))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("STUTTER_NOT_DECREASING", 1))
        self.assertIn("rank does not decrease (3 -> 3)", res["diagnostic"]["detail"])
        res = _one(_run(SEQ_SPEC, obs, tr_(("a", 0, 0), ("b", 0, -1))))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("RANK_NEGATIVE", 1))
        # Like refine's StutterDecreases, an abstract self-loop step needs a decrease even when labelled.
        loop_spec = SEQ_SPEC + "action noop: true => next.ph == ph\n"
        res = _one(_run(loop_spec, obs, tr_(("a", 0, 1), ("a", 0, 1), actions=["noop"])))
        self.assertEqual(res["reason_code"], "STUTTER_NOT_DECREASING")
        self.assertEqual(_run(loop_spec, obs, tr_(("a", 0, 1), ("a", 0, 0), actions=["noop"]))["status"], "CONFORMS")
        # `"@rank"` (the map.txt spelling) is accepted as an alias; giving both is an error.
        at_obs = SEQ_OBS.replace("[map]", '"@rank" = "$.work"\nignore = ["$.work"]\n[map]')
        res = _one(_run(SEQ_SPEC, at_obs, tr_(("a", 0, 3), ("a", 0, 3))))
        self.assertEqual(res["reason_code"], "STUTTER_NOT_DECREASING")
        with self.assertRaisesRegex(tr.ObsError, "not both"):
            _run(SEQ_SPEC, at_obs.replace("[map]", 'rank = "0"\n[map]'), tr_(("a", 0, 3)))
        # Without rank, stuttering is unconstrained.
        self.assertEqual(_run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("a", 0), ("a", 0)))["status"], "CONFORMS")

    def test_ghost_int_history_and_range(self):
        spec = "mode bmc\nsteps 3\nint seen 0..2\nvar on\ninit seen == 0 and not on\n" \
               "action toggle_on: not on and seen < 2 => next.on and next.seen == seen + 1\n" \
               "action toggle_off: on => not next.on\nforbid false\n"
        obs = """schema = "xiryu-obs/v1"
[map]
on = "$.on"
seen = "ghost.ons"
[ghost.ons]
type = "int"
range = [0, 2]
init = "0"
next = 'case { $.on and not $prev.on -> ghost.ons + 1; else -> ghost.ons }'
"""
        rows = [{"on": v} for v in (False, True, False, True, False)]
        rep = _run(spec, obs, _steps(*rows))
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertEqual([s["ghost"]["ons"] for s in _one(rep)["steps"]], [0, 1, 1, 2, 2])
        res = _one(_run(spec, obs, _steps(*rows, {"on": True})))
        self.assertEqual((res["status"], res["reason_code"], res["failed_step"]), ("INVALID_TRACE", "MAP_NOT_TOTAL", 5))
        self.assertIn("ghost.ons", res["diagnostic"]["detail"])

    def test_hidden_belief_minimal_failing_prefix(self):
        spec = "mode bmc\nsteps 3\nvar armed\nvar fired\ninit not armed and not fired\n" \
               "action arm: not armed => next.armed\naction fire: armed and not fired => next.fired\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        ok = _run(spec, obs, _steps({"fired": False}, {"fired": False}, {"fired": True}))
        res = _one(ok)
        self.assertEqual(ok["status"], "CONFORMS")
        self.assertEqual([s["belief_size"] for s in res["steps"]], [1, 2, 1])
        self.assertEqual(res["steps"][1]["abstract"], {"armed": True, "fired": False})
        self.assertEqual(res["steps"][2]["certain_label"], "fire")
        # Firing straight from the initial state cannot be explained: prefix of length 2.
        bad = _one(_run(spec, obs, _steps({"fired": False}, {"fired": True}, {"fired": True})))
        self.assertEqual((bad["reason_code"], bad["failed_step"], bad["failing_prefix_length"]), ("NO_MATCHING_TRANSITION", 1, 2))
        self.assertEqual(bad["diagnostic"]["prev_belief_sample"], [{"armed": False, "fired": False}])

    def test_pair_budget_is_fail_closed(self):
        spec = "mode bmc\nsteps 3\nvar armed\nvar fired\ninit not armed and not fired\naction arm: not armed => next.armed\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        with mock.patch.object(tr, "MAX_PAIR_CHECKS", 2):
            with self.assertRaisesRegex(runner.XiryuError, "exceeded 2 state-pair checks"):
                _run(spec, obs, _steps({"fired": False}, {"fired": False}, {"fired": False}))

    def test_multi_trace_aggregation(self):
        good = _seq(("a", 0), ("b", 0))
        bad = _seq(("a", 0), ("b", 1))
        rep = _run(SEQ_SPEC, SEQ_OBS, good, bad)
        self.assertEqual((rep["status"], rep["exit_code"]), ("REFINEMENT_VIOLATED", 1))
        self.assertEqual([t["status"] for t in rep["traces"]], ["CONFORMS", "REFINEMENT_VIOLATED"])
        # INVALID_TRACE dominates.
        invalid = _seq(("a", 0), ("b", 3))
        rep = _run(SEQ_SPEC, SEQ_OBS, good, bad, invalid)
        self.assertEqual((rep["status"], rep["exit_code"]), ("INVALID_TRACE", 5))
        # Coverage is the union over conforming traces only.
        rep = _run(SEQ_SPEC, SEQ_OBS, good, _seq(("a", 0), ("a", 1), ("b", 1), ("c", 1)), bad,
                   require_action_coverage=True)
        self.assertEqual(rep["coverage"]["actions_covered"], ["ab", "bc", "inc"])
        self.assertEqual(rep["status"], "REFINEMENT_VIOLATED")
        rep = _run(SEQ_SPEC, SEQ_OBS, good, _seq(("a", 0), ("a", 1), ("b", 1), ("c", 1)), require_action_coverage=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))
        rep = _run(SEQ_SPEC, SEQ_OBS, good, require_action_coverage=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("COVERAGE_INSUFFICIENT", 3))
        self.assertEqual(rep["coverage"]["actions_uncovered"], ["bc", "inc"])


class ReviewRegressionTest(unittest.TestCase):
    """Silent-pass / crash cases found by an independent review."""

    SPEC = "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n"

    def _obs(self, x: str, extra: str = "") -> str:
        return f'schema = "xiryu-obs/v1"\n{extra}\n[map]\nx = {x}\n'

    def test_key_named_star_is_not_a_wildcard(self):
        trace = {"steps": [{"state": {"x": False, "*": 0, "secret": 1}}]}
        res = _one(_run(self.SPEC, self._obs("'$.x or exists($[\"*\"])'"), trace))
        self.assertEqual(res["reason_code"], "UNMAPPED_FIELD")
        self.assertIn("$.secret", res["diagnostic"]["detail"])
        res = _one(_run(self.SPEC, self._obs("'$.x'", 'ignore = [\'$["*"]\']'), trace))
        self.assertEqual(res["reason_code"], "UNMAPPED_FIELD")

    def test_unary_minus_is_exact(self):
        trace = '{"steps": [{"state": {"v": 0.12345678901234567890123456789012345}}]}'
        res = _one(_run(self.SPEC, self._obs("'0 - $.v == -$.v'"), trace))
        self.assertEqual(res["reason_code"], "INIT_VIOLATED")  # x is true, init needs not x

    def test_malformed_expressions_are_obs_errors(self):
        for expr, msg in (("'$.x == \"\\q\"'", "invalid string literal"),
                          ('"' + "not " * 3000 + '$.x"', "nested too deeply"),
                          ('"' + "not " * 70 + '$.x"', "nested deeper than 64")):
            with self.subTest(msg=msg):
                with self.assertRaisesRegex(tr.ObsError, msg):
                    _run(self.SPEC, self._obs(expr), {"steps": [{"state": {"x": False}}]})

    def test_huge_exponent_is_rejected_quickly(self):
        with self.assertRaisesRegex(runner.XiryuError, "exponent range"):
            _run(self.SPEC, self._obs("'$.x'", "rank = '$.r'"), '{"steps": [{"state": {"x": false, "r": 1e100000000}}]}')

    def _cli_exit(self, expr: str, trace_text: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as td:
            sp, op, tp = (Path(td) / n for n in ("s.xry", "obs.toml", "t.json"))
            sp.write_text("mode bmc\nsteps 1\nvar x\nforbid false\n", encoding="utf-8")
            op.write_text(f'schema = "xiryu-obs/v1"\n[map]\nx = {json.dumps(expr)}\n', encoding="utf-8")
            tp.write_text(trace_text, encoding="utf-8")
            return _cli(str(sp), str(op), str(tp))

    def test_second_review_crashes_and_hangs_exit_2(self):
        # Codex review of f975a84: each of these used to hang or exit 1 with a traceback.
        nested = "count($.xs, true) == 100"
        for _ in range(4):
            nested = f"count($.xs, {nested}) == 100"
        cases = {
            "nested aggregates": (nested, json.dumps({"steps": [{"state": {"xs": [0] * 100}}]}), "aggregate element visits"),
            "decimal negation": ("-$.v < 0", '{"steps":[{"state":{"v":0.' + "1" * 201 + "}}]}", "decimal negation"),
            "huge int literal": ("$.v == " + "1" * 4301, '{"steps":[{"state":{"v":1}}]}', "integer literal too large"),
        }
        for name, (expr, trace_text, msg) in cases.items():
            with self.subTest(name):
                t0 = time.monotonic()
                proc = self._cli_exit(expr, trace_text)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn(msg, proc.stderr)
                self.assertLess(time.monotonic() - t0, 30)

    def test_aggregate_budget_is_shared_but_not_hit_by_normal_use(self):
        spec = "mode bmc\nsteps 1\nint n 0..3\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\n[map]\nn = "clamp(count($.xs, any($.xs, @ == 1)), 0, 3)"\n'
        res = _one(_run(spec, obs, {"steps": [{"state": {"xs": list(range(500))}}]}))
        self.assertEqual(res["status"], "CONFORMS")

    def test_coalesce_only_skips_direct_undefined_paths(self):
        spec = "mode bmc\nsteps 1\nint n 0..3\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\n[map]\nn = "coalesce(count($.xs, @.ok), 0)"\n'
        with self.assertRaisesRegex(runner.XiryuError, r"@\.ok is undefined"):
            _run(spec, obs, {"steps": [{"state": {"xs": [{"ok": True}, {"nope": 1}]}}]})

    def test_prev_paths_do_not_cover_the_current_snapshot(self):
        obs = self._obs("'$.x'") + "[ghost.g]\ntype = \"bool\"\ninit = \"false\"\nnext = \"$prev.f\"\n"
        res = _one(_run(self.SPEC, obs, {"steps": [{"state": {"x": False, "f": True}}]}))
        self.assertEqual(res["reason_code"], "UNMAPPED_FIELD")

    def test_empty_trace_list_and_bad_annotations(self):
        with self.assertRaisesRegex(runner.XiryuError, "at least one trace"):
            tr.check_traces(self.SPEC, self._obs("'$.x'"), [])
        bad_ann = "#: id: \nmode bmc\nsteps 1\nvar x\nforbid false\n"
        with self.assertRaises(Exception) as cm:
            _run(bad_ann, self._obs("'$.x'"), {"steps": [{"state": {"x": False}}]})
        self.assertIsInstance(cm.exception, tr.annotation_reader.AnnotationError)


class CliTest(unittest.TestCase):
    def test_stdin_jsonl_json_out_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "s.xry").write_text(SEQ_SPEC, encoding="utf-8")
            (t / "o.toml").write_text(SEQ_OBS, encoding="utf-8")
            jsonl = '{"state": {"ph": "a", "k": 0}}\n\n{"state": {"ph": "b", "k": 0}, "action": "ab"}\n'
            proc = _cli("--jsonl", "--json-out", str(t / "out" / "r.json"), str(t / "s.xry"), str(t / "o.toml"), "-",
                        stdin=jsonl.encode())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("[trace] <stdin>: CONFORMS (2 steps)", proc.stdout)
            self.assertEqual(json.loads((t / "out" / "r.json").read_text())["status"], "CONFORMS")

            proc = _cli(str(t / "s.xry"), str(t / "o.toml"), "-", "-", stdin=b"{}")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("at most one of SPEC, OBS and TRACE may read stdin", proc.stderr)

            (t / "bad.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nph = "$.ph"\n', encoding="utf-8")
            (t / "t.json").write_text(json.dumps(_seq(("a", 0))), encoding="utf-8")
            proc = _cli(str(t / "s.xry"), str(t / "bad.toml"), str(t / "t.json"), "--json-out", str(t / "x.json"))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("[xiryu] ERROR:", proc.stderr)
            self.assertIn("neither mapped nor `hidden`: k", proc.stderr)
            self.assertFalse((t / "x.json").exists())

            (t / "bad.xry").write_text("mode bmc\nsteps 1\nvar\n", encoding="utf-8")
            proc = _cli(str(t / "bad.xry"), str(t / "o.toml"), str(t / "t.json"))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("[xiryu] SPEC ERROR:", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_trace_check_cli_unchanged(self):
        """`trace check` still parses the same arguments next to the new `refine` subcommand (native since Issue #137
        P4b; xiryu-forge/delegate.py keeps the same usage for the delegated `trace` lines)."""
        from native_cli import native_xiryu

        for cmd in ([str(native_xiryu())], [sys.executable, str(CLI)]):
            proc = subprocess.run([*cmd, "trace", "check", "--help"], cwd=str(REPO), capture_output=True, text=True,
                                  timeout=30)
            self.assertEqual(proc.returncode, 0)
            for flag in ("--jsonl", "--from-cex", "--json-out", "--expect-violation", "--no-check-init"):
                self.assertIn(flag, proc.stdout)


# ---------------------------------------------------------------------------- #35 follow-ups
from helpers import KERNEL_BIN, requires_cadical, requires_kernel  # noqa: E402

import bmc_compiler as bc  # noqa: E402
import domain_tv  # noqa: E402

DSL_SPEC = EX / "approval.dsl"
DSL_OBS = (EX / "obs_dsl.toml").read_text(encoding="utf-8")
DSL_GOOD = (EX / "good_dsl.jsonl").read_text(encoding="utf-8")


def _dsl_run(obs: str, *traces: str, **kw) -> dict:
    return tr.check_traces(
        "", obs, [(f"t{i}", t) for i, t in enumerate(traces)], jsonl=True,
        domain="state_machine", spec_path=DSL_SPEC, **kw,
    )


def _jsonl(*records: dict) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def _oracle_reachable(spec: bc.Spec) -> tuple[set, set]:
    """Independent brute force: every (s, s') pair over the full state product, to a fixpoint."""
    import itertools

    names = [d.name for d in spec.decls]
    doms = [(False, True) if d.kind == "bool" else tuple(d.values) for d in spec.decls]
    user_rules = spec.rules[tr.bc.domain_expr_count(spec):]
    every = [dict(zip(names, c)) for c in itertools.product(*doms)]
    legal = [s for s in every if all(domain_tv._eval_a(r, s, None) for r in user_rules)]

    def step(s, c) -> bool:
        if spec.actions:
            return any(
                domain_tv._eval_a(a.guard, s, None) and domain_tv._eval_a(a.effect, s, c)
                and all(domain_tv._eval_a(t, s, c) for t in spec.transitions)
                for a in spec.actions
            )
        return s != c and all(domain_tv._eval_a(t, s, c) for t in spec.transitions)

    key = lambda s: tuple(s[n] for n in names)  # noqa: E731
    reach = {key(s) for s in legal if all(domain_tv._eval_a(e, s, None) for e in spec.inits)}
    trans: set = set()
    changed = True
    while changed:
        changed = False
        for s in legal:
            if key(s) not in reach:
                continue
            for c in legal:
                if step(s, c) and (key(s), key(c)) not in trans:
                    trans.add((key(s), key(c)))
                    reach.add(key(c))
                    changed = True
    return reach, trans


class DslUpperSpecTest(unittest.TestCase):
    """`--domain`: a declarative `.dsl` upper spec through the declarative engine's `.xry` + 1-step TV."""

    @requires_cadical
    @requires_kernel
    def test_example_conforms_with_domain_names(self):
        proc = _cli("--domain", "state_machine", "--jsonl", "--json-out", "-",
                    str(DSL_SPEC), str(EX / "obs_dsl.toml"), str(EX / "good_dsl.jsonl"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rep = json.loads(proc.stdout)
        self.assertEqual(rep["spec_domain"], "state_machine")
        self.assertEqual(rep["hidden"], ["audited"])
        steps = _one(rep)["steps"]
        self.assertEqual(steps[0]["observed"], {"state": "draft", "sod_ok": False})
        self.assertEqual([s["certain_label"] for s in steps], [None, "submit", "reject", "submit", "approve", "audit", "pay"])
        self.assertTrue(steps[5]["abstract"]["audited"])
        cov = rep["coverage"]
        self.assertEqual(cov["actions_covered"], ["submit", "reject", "approve", "audit", "pay"])
        self.assertEqual((cov["transitions_covered"], cov["reachable_transitions"]), (5, 5))

    @requires_cadical
    @requires_kernel
    def test_emitted_names_are_accepted_and_errors_fail_closed(self):
        xry_obs = DSL_OBS.replace("state = 'case", "wf_state = 'case").replace("-> draft;", "-> st_draft;")
        self.assertEqual(_dsl_run(xry_obs, DSL_GOOD)["status"], "CONFORMS")
        cases = [
            (DSL_OBS.replace("state = 'case", "phase = 'case"), "undeclared abstract variable 'phase'"),
            (DSL_OBS.replace("-> paid }", "-> settled }"), "'settled' is not a value of enum"),
            (DSL_OBS.replace('hidden = ["audited"]', 'hidden = ["audited", "flg_audited"]'), "duplicate name in `hidden`"),
            (DSL_OBS.replace("[map]", "[map]\nwf_state = '\"draft\"'"), "mapped twice"),
            (DSL_OBS.replace('hidden = ["audited"]', ""), "neither mapped nor `hidden`: audited"),
        ]
        for obs, msg in cases:
            with self.subTest(msg=msg), self.assertRaisesRegex(tr.ObsError, msg):
                _dsl_run(obs, DSL_GOOD)
        with self.assertRaisesRegex(runner.XiryuError, "undeclared action 'approve_all'"):
            _dsl_run(DSL_OBS, DSL_GOOD.replace('"pay"', '"approve_all"'))
        # A runtime string that names no `.dsl` value is a projection gap.
        obs = DSL_OBS.replace("[map]\nstate = 'case {", "[map]\nstate = 'case { $.status == \"X\" -> \"nope\";")
        bad = _jsonl({"state": {"id": "R", "status": "X", "requester_id": "u", "approved_by": None}})
        res = _one(_dsl_run(obs, bad))
        self.assertEqual((res["status"], res["reason_code"]), ("INVALID_TRACE", "MAP_NOT_TOTAL"))
        self.assertIn("enum {draft, submitted, approved, paid}", res["diagnostic"]["detail"])
        # Violations report domain labels.
        skip = DSL_GOOD.splitlines()
        res = _one(_dsl_run(DSL_OBS, "\n".join(skip[:4] + skip[6:]) + "\n"))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("GUARD_FALSE", 4))
        self.assertIn("action `pay`", res["diagnostic"]["detail"])
        self.assertEqual(res["diagnostic"]["prev_belief_sample"][0]["state"], "submitted")

    @requires_cadical
    @requires_kernel
    def test_python_dsfl_and_translation_validation_failure_exit_2(self):
        proc = _cli("--domain", "approval_flow", "--jsonl", str(DSL_SPEC), str(EX / "obs_dsl.toml"), str(EX / "good_dsl.jsonl"))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("`trace refine --domain` received Python DSFL 'approval_flow'", proc.stderr)
        self.assertNotIn("[trace] Result", proc.stdout)
        proc = _cli("--domain", "workflow", "--jsonl", str(DSL_SPEC), str(EX / "obs_dsl.toml"), str(EX / "good_dsl.jsonl"))
        self.assertEqual(proc.returncode, 2)
        # Fail closed when the 1-step TV does not pass (fault injected): no verdict.
        failed = domain_tv.TVResult(domain_tv.TV_FAIL, "injected", [])
        with mock.patch.object(domain_tv, "validate_translation", return_value=failed):
            with self.assertRaisesRegex(runner.XiryuError, "DOMAIN MISMATCH: 1-step translation validation failed"):
                _dsl_run(DSL_OBS, DSL_GOOD)
        undecided = domain_tv.TVResult("ERROR", "injected", [])
        with mock.patch.object(domain_tv, "validate_translation", return_value=undecided):
            with self.assertRaisesRegex(runner.XiryuError, "translation validation did not complete"):
                _dsl_run(DSL_OBS, DSL_GOOD)


class TransitionCoverageTest(unittest.TestCase):
    """The ratio's denominator is the set of reachable abstract transitions, computed soundly or not at all."""

    SPECS = {
        "approval": APPROVAL_SPEC,
        "seq": SEQ_SPEC,
        # `trans` forbids the a -> c step that `jump` alone would allow.
        "seq_trans_restricts": SEQ_SPEC + "action jump: ph == a => next.ph == c\n",
        "kind": KIND_SPEC,
        "trans_only": "mode bmc\nsteps 2\nint c 0..3\nassume c != 2 or true\ninit c == 0\ntrans next.c == c + 1 or next.c == 0\nforbid false\n",
        "havoc": "mode bmc\nsteps 2\nint c 0..2\nvar f\ninit c == 0 and not f\nassume not (f and c == 2)\n"
                 "action roll: not f => havoc(c) and next.f\naction reset: f => next.c == 0 and not next.f\nforbid false\n",
    }

    def test_denominator_matches_brute_force_oracle(self):
        for name, text in self.SPECS.items():
            with self.subTest(spec=name):
                spec = tr._load_spec(text, None, None)
                got = tr.reachable_transitions(spec)
                self.assertIsNotNone(got)
                self.assertEqual(got, _oracle_reachable(spec))

    def test_example_ratio_and_text(self):
        rep = _run(APPROVAL_SPEC, APPROVAL_OBS, GOOD)
        cov = rep["coverage"]
        _states, trans = _oracle_reachable(tr._load_spec(APPROVAL_SPEC, None, None))
        self.assertEqual(cov["reachable_transitions"], len(trans))
        self.assertEqual(cov["transitions_covered"], cov["distinct_abstract_transitions"])
        self.assertEqual(cov["transition_coverage_ratio"], round(cov["transitions_covered"] / len(trans), 4))
        self.assertEqual(cov["transitions_outside_reachable"], 0)
        text = tr.format_text_report(rep)
        self.assertIn(f"Transition coverage: {cov['transitions_covered']}/{len(trans)} reachable abstract transitions", text)

    def test_budget_exceeded_reports_count_but_no_ratio(self):
        rep = _run(APPROVAL_SPEC, APPROVAL_OBS, GOOD, reach_budget=50)
        cov = rep["coverage"]
        self.assertEqual(rep["status"], "CONFORMS")
        for k in ("reachable_transitions", "transitions_covered", "transition_coverage_ratio", "reachable_abstract_states"):
            self.assertIsNone(cov[k], k)
        self.assertIn("ratio is unavailable", cov["reachable_transitions_note"])
        self.assertEqual(cov["distinct_abstract_transitions"], 6)
        text = tr.format_text_report(rep)
        self.assertIn("Transition coverage: 6 observed; ratio unavailable", text)
        self.assertNotRegex(text, r"Transition coverage: \d+/")

    def test_understated_denominator_is_caught(self):
        real = tr.reachable_transitions

        def drop_one(spec, budget=tr.MAX_REACH_WORK):
            states, trans = real(spec, budget)
            return states, {t for t in trans if t[0] != ("a", 0)}  # forget the steps out of the initial state

        with mock.patch.object(tr, "reachable_transitions", drop_one):
            with self.assertRaisesRegex(runner.XiryuError, "outside the computed reachable transitions"):
                _run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 0), ("b", 1), ("c", 1), actions=["ab", "inc", "bc"]))

    def test_no_check_init_counts_outside_transitions_separately(self):
        rep = _run(SEQ_SPEC, SEQ_OBS, _seq(("b", 2), ("c", 1)), check_init=False)
        self.assertEqual(rep["status"], "REFINEMENT_VIOLATED")
        spec = "mode bmc\nsteps 2\nint c 0..3\ninit c == 0\naction up: c < 1 => next.c == c + 1\naction up2: c >= 2 and c < 3 => next.c == c + 1\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\n[map]\nc = "$.c"\n'
        rep = _run(spec, obs, _steps({"c": 2}, {"c": 3}), check_init=False)
        cov = rep["coverage"]
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertEqual((cov["reachable_transitions"], cov["transitions_covered"], cov["transitions_outside_reachable"]), (1, 0, 1))
        self.assertIn("1 observed outside the reachable set", tr.format_text_report(rep))


class TransActionDecisionTest(unittest.TestCase):
    """`trans` and `action=<name>`: the `.xry` grammar cannot reference an action in `trans`, so
    `refine`, `trace check` and `trace refine` agree; trace refine refuses if that ever changes."""

    def test_trans_cannot_reference_an_action(self):
        for line in ("trans go -> next.x", "trans action == go -> next.x"):
            src = "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid x and not x\n" + line + "\n"
            with self.subTest(line=line), self.assertRaisesRegex(bc.XrySpecError, "Undeclared variable"):
                bc.parse_spec(src)

    def test_action_reference_in_trans_is_refused(self):
        spec = tr._load_spec(SEQ_SPEC, None, None)
        spec.transitions = list(spec.transitions) + [bc.ActionTaken(True, "ab")]
        with mock.patch.object(tr, "_load_spec", return_value=spec):
            with self.assertRaisesRegex(runner.XiryuError, "references an action"):
                _run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0)))


@requires_cadical
@requires_kernel
class NonConformanceCertificateTest(unittest.TestCase):
    """`--emit-certificate`: CNF + DRAT (kernel-accepted) that the failing prefix has no explanation."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _kernel(self, cnf: Path, drat: Path) -> int:
        return subprocess.run([str(KERNEL_BIN), str(cnf), str(drat)], capture_output=True, timeout=60).returncode

    def test_cli_certificate_is_kernel_checkable_and_tampering_is_caught(self):
        out = self.dir / "certs"
        proc = _cli("--emit-certificate", str(out), "--json-out", "-",
                    str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "self_approval.json"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        cert = _one(json.loads(proc.stdout))["certificate"]
        self.assertEqual(cert["status"], "KERNEL_ACCEPTED")
        self.assertEqual(cert["prefix_length"], 6)
        cnf, drat = Path(cert["cnf"]), Path(cert["drat"])
        self.assertEqual(self._kernel(cnf, drat), 0)
        # Tampered proof: drop every line that derives the empty clause / truncate the proof.
        bad = self.dir / "bad.drat"
        bad.write_bytes(b"")
        self.assertNotEqual(self._kernel(cnf, bad), 0)
        lines = drat.read_bytes().splitlines(keepends=True)
        bad.write_bytes(b"".join(lines[: len(lines) // 2]))
        self.assertNotEqual(self._kernel(cnf, bad), 0)
        # Tampered CNF: the satisfiable one-step-shorter prefix with the same proof.
        spec = tr._load_spec(APPROVAL_SPEC, None, None)
        obs = tr.load_obs(APPROVAL_OBS, spec)
        raw = tr.parse_raw_trace((EX / "self_approval.json").read_text(encoding="utf-8"), "s", jsonl=False)
        res = tr._check_one_trace(spec, obs, raw, check_init=True)
        shorter = tr.prefix_cnf(spec, obs, res["_proj"], res["_xacts"], 5, check_init=True)
        sat_cnf = self.dir / "sat.cnf"
        sat_cnf.write_bytes(runner._dimacs(shorter))
        self.assertNotEqual(self._kernel(sat_cnf, drat), 0)
        # The text report names the files.
        text = _cli("--emit-certificate", str(out), str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "self_approval.json"))
        self.assertIn("certificate: KERNEL_ACCEPTED", text.stdout)

    def test_every_belief_reason_is_certified_and_others_are_not(self):
        rank_obs = SEQ_OBS.replace("[map]", 'rank = "$.work"\nignore = ["$.work"]\n[map]')
        hid_spec = "mode bmc\nsteps 3\nvar armed\nvar fired\ninit not armed and not fired\n" \
                   "action arm: not armed => next.armed\naction fire: armed and not fired => next.fired\nforbid false\n"
        hid_obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        trans_spec = "mode bmc\nsteps 2\nint c 0..3\ninit c == 0\ntrans next.c == c + 1\nforbid false\n"
        trans_obs = 'schema = "xiryu-obs/v1"\n[map]\nc = "$.c"\n'
        cases = [
            (SEQ_SPEC, SEQ_OBS, _seq(("b", 0)), "INIT_VIOLATED"),
            (SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 0), ("c", 2)), "ASSUME_VIOLATED"),
            (SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 0), actions=["bc"]), "GUARD_FALSE"),
            (SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("a", 1), actions=["ab"]), "EFFECT_MISMATCH"),
            (SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("c", 0)), "NO_MATCHING_TRANSITION"),
            (SEQ_SPEC, rank_obs, _steps({"ph": "a", "k": 0, "work": 3}, {"ph": "a", "k": 0, "work": 3}), "STUTTER_NOT_DECREASING"),
            (hid_spec, hid_obs, _steps({"fired": False}, {"fired": True}), "NO_MATCHING_TRANSITION"),
            (trans_spec, trans_obs, _steps({"c": 0}, {"c": 2}), "NO_MATCHING_TRANSITION"),
        ]
        for i, (spec, obs, trace, reason) in enumerate(cases):
            with self.subTest(reason=reason, i=i):
                res = _one(_run(spec, obs, trace, certificate_dir=self.dir / str(i)))
                self.assertEqual(res["reason_code"], reason)
                cert = res["certificate"]
                self.assertEqual(cert["status"], "KERNEL_ACCEPTED")
                self.assertEqual(self._kernel(Path(cert["cnf"]), Path(cert["drat"])), 0)
        res = _one(_run(SEQ_SPEC, rank_obs, _steps({"ph": "a", "k": 0, "work": 0}, {"ph": "b", "k": 0, "work": -1}),
                        certificate_dir=self.dir / "neg"))
        self.assertEqual((res["reason_code"], res["certificate"]["status"]), ("RANK_NEGATIVE", "NOT_APPLICABLE"))
        self.assertFalse((self.dir / "neg").exists())
        res = _one(_run(KIND_SPEC, _kind_obs(), _steps(_kind_state(s="other")), certificate_dir=self.dir / "inv"))
        self.assertEqual(res["status"], "INVALID_TRACE")
        self.assertNotIn("certificate", res)

    def test_prefix_encoding_agrees_with_the_checker(self):
        """Differential: a prefix encodes as SAT iff the belief tracker explains it."""
        base = GOOD["steps"]
        variants = []
        for cut in range(1, len(base) + 1):
            variants.append(base[:cut])
        for i in range(1, len(base)):
            mutated = copy.deepcopy(base)
            mutated[i]["state"]["status"] = {"DRAFT": "PENDING", "PENDING": "APPROVED", "APPROVED": "PAID", "PAID": "DRAFT"}[
                mutated[i]["state"]["status"]]
            variants.append(mutated)
            dropped = copy.deepcopy(base)
            dropped[i].pop("action", None)
            dropped[i]["action"] = "pay"
            variants.append(dropped)
        spec = tr._load_spec(APPROVAL_SPEC, None, None)
        obs = tr.load_obs(APPROVAL_OBS, spec)
        seen = set()
        for k, steps in enumerate(variants):
            raw = tr.parse_raw_trace(json.dumps({"steps": steps}), f"v{k}", jsonl=False)
            res = tr._check_one_trace(spec, obs, raw, check_init=True)
            if res["status"] == "INVALID_TRACE" or res["reason_code"] == "RANK_NEGATIVE":
                continue
            n = len(res["_proj"])
            status, *_ = runner._solve_and_certify(tr.prefix_cnf(spec, obs, res["_proj"], res["_xacts"], n, check_init=True))
            want = "SAT" if res["status"] == "CONFORMS" else "UNSAT"
            seen.add(want)
            self.assertEqual(status, want, f"variant {k}: {res['status']} {res['reason_code']}")
        self.assertEqual(seen, {"SAT", "UNSAT"})

    def test_encoder_disagreement_fails_closed(self):
        real = tr.prefix_cnf

        def over(spec, obs, proj, xacts, length, *, check_init, **kw):
            c = real(spec, obs, proj, xacts, length, check_init=check_init, **kw)
            c.clauses.append([1])
            c.clauses.append([-1])
            return c

        def under(spec, obs, proj, xacts, length, *, check_init, **kw):
            # Drop every step constraint: any observation-consistent state sequence satisfies it.
            loose = copy.copy(spec)
            loose.actions, loose.transitions = (), []
            return real(loose, obs, proj, [None] * len(xacts), length, check_init=check_init)

        bad_trace = _seq(("a", 0), ("b", 0), ("a", 0))
        for fn, msg in ((over, "encodes as UNSAT"), (under, "satisfiable although the belief set is empty")):
            with self.subTest(msg=msg), mock.patch.object(tr, "prefix_cnf", fn):
                with self.assertRaisesRegex(runner.XiryuError, msg):
                    _run(SEQ_SPEC, SEQ_OBS, bad_trace, certificate_dir=self.dir / "x")
        self.assertFalse((self.dir / "x").exists())
        # The replay of the shorter prefix rejects a model that is not an explanation.
        spec = tr._load_spec(SEQ_SPEC, None, None)
        obs = tr.load_obs(SEQ_OBS, spec)
        proj = [({"ph": "a", "k": 0}, None), ({"ph": "b", "k": 0}, None)]
        self.assertIsNone(tr._replay_explanation(spec, obs, proj, [None, None], [p[0] for p in proj], check_init=True))
        wrong = [{"ph": "a", "k": 0}, {"ph": "c", "k": 0}]
        self.assertIn("disagrees", tr._replay_explanation(spec, obs, proj, [None, None], wrong, check_init=True))
        proj2 = [({"ph": "a", "k": 0}, None), ({"ph": "c", "k": 0}, None)]
        self.assertIn("not admissible", tr._replay_explanation(spec, obs, proj2, [None, None], wrong, check_init=True))


class ReviewRegression45Test(unittest.TestCase):
    """Independent review of PR #45."""

    @requires_cadical
    @requires_kernel
    def test_steps_0_dsl_is_refused_not_conforms(self):
        # `steps 0`: the 1-step TV skips the step relation; this translation disagrees with the
        # domain on steps (`steps 1` gives DOMAIN MISMATCH), so a CONFORMS here would be unsound.
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            dsl = dp / "p.dsl"
            dsl.write_text("mode bmc\nsteps 0\nvar x\ninit not x\ntrans next.x\nnever false\n", encoding="utf-8")
            (dp / "obs.toml").write_text('schema = "xiryu-obs/v1"\n\n[map]\nx = "$.x"\n', encoding="utf-8")
            (dp / "t.jsonl").write_text('{"state": {"x": false}}\n{"state": {"x": true}}\n', encoding="utf-8")
            proc = _cli("--domain", "protocol", "--jsonl", str(dsl), str(dp / "obs.toml"), str(dp / "t.jsonl"))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("steps 0", proc.stderr)
            self.assertNotIn("CONFORMS", proc.stdout)

    def test_json_out_cannot_overwrite_a_certificate(self):
        with tempfile.TemporaryDirectory() as d:
            certs = Path(d) / "certs"
            for clash in ("trace0.cnf", "trace0.drat"):
                proc = _cli("--emit-certificate", str(certs), "--json-out", str(certs / clash),
                            str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "self_approval.json"))
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("would overwrite a certificate", proc.stderr)
                self.assertFalse((certs / clash).exists())


# ---------------------------------------------------------------------------- #35 Phase 1.5
E2E_OBS = (EX / "obs_e2e.toml").read_text(encoding="utf-8")
E2E_LOG = (EX / "e2e_partitioned.jsonl").read_text(encoding="utf-8")

# Each step of the rank tests: (ph, k, work); rank = work.
RANK_OBS = SEQ_OBS.replace("[map]", 'rank = "$.work"\nignore = ["$.work"]\n[map]')


def _rec(ph, k, work=None, action=None, outcome=None) -> dict:
    st = {"ph": ph, "k": k}
    if work is not None:
        st["work"] = work
    rec = {"state": st}
    if action is not None:
        rec["action"] = action
    if outcome is not None:
        rec["outcome"] = outcome
    return rec


def _recs(*records) -> str:
    return json.dumps({"steps": list(records)})


class OutcomeTest(unittest.TestCase):
    """3-valued `outcome`: applied (default, unchanged behaviour) / rejected / error."""

    def test_rejected_is_a_valid_negative_step_not_a_stutter_violation(self):
        # Old behaviour (no outcome): an unchanged step whose rank does not decrease violates StutterDecreases.
        old = _one(_run(SEQ_SPEC, RANK_OBS, _recs(_rec("a", 0, 1), _rec("b", 0, 1, "ab"), _rec("b", 0, 1))))
        self.assertEqual(old["reason_code"], "STUTTER_NOT_DECREASING")
        # Same snapshots, the request `ab` was rejected (guard ph == a is false in b): CONFORMS.
        rep = _run(SEQ_SPEC, RANK_OBS, _recs(_rec("a", 0, 1), _rec("b", 0, 1, "ab"), _rec("b", 0, 1, "ab", "rejected")))
        self.assertEqual(rep["status"], "CONFORMS", rep["traces"][0]["diagnostic"])
        step = _one(rep)["steps"][2]
        self.assertEqual((step["outcome"], step["certain_label"]), ("rejected", "<rejected>"))
        cov = rep["coverage"]
        self.assertEqual((cov["rejected_steps"], cov["actions_rejected"], cov["stutter_steps"]), (1, ["ab"], 0))
        # A rejected step is not a transition: the self-check against the reachable set stays quiet.
        self.assertEqual(cov["transitions_outside_reachable"], 0)
        self.assertEqual(cov["actions_covered"], ["ab"])
        # An explicit "applied" is the default.
        same = _run(SEQ_SPEC, SEQ_OBS, _recs(_rec("a", 0), _rec("b", 0, action="ab", outcome="applied")))
        self.assertEqual(same["status"], "CONFORMS")

    def test_rejection_failures_and_error(self):
        res = _one(_run(SEQ_SPEC, SEQ_OBS, _recs(_rec("a", 0), _rec("a", 0, action="ab", outcome="rejected"))))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("REJECTION_GUARD_TRUE", 1))
        res = _one(_run(SEQ_SPEC, SEQ_OBS, _recs(_rec("a", 0), _rec("b", 0, action="bc", outcome="rejected"))))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("REJECTED_STATE_CHANGED", 1))
        self.assertEqual(res["diagnostic"]["diff"], {"ph": ["a", "b"]})
        # `error` is a violation even if the snapshot cannot be projected.
        err = {"state": {"garbage": True}, "outcome": "error"}
        rep = _run(SEQ_SPEC, SEQ_OBS, _recs(_rec("a", 0), err))
        self.assertEqual((rep["status"], rep["exit_code"]), ("REFINEMENT_VIOLATED", 1))
        self.assertEqual((_one(rep)["reason_code"], _one(rep)["failed_step"]), ("OUTCOME_ERROR", 1))

    def test_rejection_narrows_the_belief_set(self):
        spec = "mode bmc\nsteps 3\nvar armed\nvar fired\ninit not armed and not fired\n" \
               "action arm: not armed => next.armed\naction fire: armed and not fired => next.fired\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        f = {"fired": False}
        rep = _run(spec, obs, json.dumps({"steps": [{"state": f}, {"state": f}, {"state": f, "action": "fire", "outcome": "rejected"}]}))
        steps = _one(rep)["steps"]
        self.assertEqual(rep["status"], "CONFORMS")
        # Rejection of `fire` means `armed` is false, so step 1 was a stutter, not `arm`.
        self.assertEqual(steps[1]["certain_label"], "<stutter>")
        self.assertEqual(steps[2]["abstract"], {"armed": False, "fired": False})

    def test_malformed_outcome_records_exit_2(self):
        cases = [
            (_recs(_rec("a", 0), _rec("b", 0, action="ab", outcome="denied")), "`outcome` must be one of"),
            (_recs(_rec("a", 0), _rec("a", 0, outcome="rejected")), "names no `action`"),
            (_recs(_rec("a", 0, outcome="error")), "step 0 must not specify an `outcome`"),
            (_recs(_rec("a", 0), {"state": {"ph": "b", "k": 0}, "action": "ab", "outcome": 1}), "`outcome` must be one of"),
        ]
        for trace, msg in cases:
            with self.subTest(msg=msg), self.assertRaisesRegex(runner.XiryuError, msg):
                _run(SEQ_SPEC, SEQ_OBS, trace)

    @requires_cadical
    @requires_kernel
    def test_rejection_failures_are_certified_and_error_is_not(self):
        with tempfile.TemporaryDirectory() as d:
            cases = [
                (_recs(_rec("a", 0), _rec("a", 0, action="ab", outcome="rejected")), "REJECTION_GUARD_TRUE", "KERNEL_ACCEPTED"),
                (_recs(_rec("a", 0), _rec("b", 0, action="bc", outcome="rejected")), "REJECTED_STATE_CHANGED", "KERNEL_ACCEPTED"),
                (_recs(_rec("a", 0), {"state": {}, "outcome": "error"}), "OUTCOME_ERROR", "NOT_APPLICABLE"),
            ]
            for i, (trace, reason, cert) in enumerate(cases):
                with self.subTest(reason=reason):
                    res = _one(_run(SEQ_SPEC, SEQ_OBS, trace, certificate_dir=Path(d) / str(i)))
                    self.assertEqual((res["reason_code"], res["certificate"]["status"]), (reason, cert))
            # Encoder vs checker on the conforming E2E partitions (which contain rejected steps): SAT.
            spec = tr._load_spec(APPROVAL_SPEC, None, None)
            obs = tr.load_obs(E2E_OBS, spec)
            raw = tr.parse_raw_trace(E2E_LOG, "e2e", jsonl=True, partitioned=True)
            for part in tr.split_partitions(raw, obs.partition_by):
                res = tr._check_one_trace(spec, obs, part, check_init=True)
                self.assertEqual(res["status"], "CONFORMS")
                cnf = tr.prefix_cnf(spec, obs, res["_proj"], res["_xacts"], len(res["_proj"]), check_init=True, outs=res["_outs"])
                self.assertEqual(runner._solve_and_certify(cnf)[0], "SAT", part.name)
            # ... and a rejected `pay` whose guard holds (audited forced true by a labelled audit) is UNSAT-certified.
            lines = E2E_LOG.splitlines()  # ..., audit (REQ-1), pay (REQ-1): replace the final pay by a rejected one
            lines[-1] = json.dumps({"action": "pay", "outcome": "rejected", "state": json.loads(lines[-2])["state"]})
            rep = _run(APPROVAL_SPEC, E2E_OBS, "\n".join(lines) + "\n", jsonl=True, certificate_dir=Path(d) / "e2e")
            failing = [r for r in rep["traces"] if r["status"] != "CONFORMS"]
            self.assertEqual([r["reason_code"] for r in failing], ["REJECTION_GUARD_TRUE"])
            self.assertEqual(failing[0]["certificate"]["status"], "KERNEL_ACCEPTED")


class PartitionTest(unittest.TestCase):
    def test_example_is_split_per_request(self):
        proc = _cli("--jsonl", "--json-out", "-", str(EX / "approval.xry"), str(EX / "obs_e2e.toml"), str(EX / "e2e_partitioned.jsonl"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rep = json.loads(proc.stdout)
        self.assertEqual(rep["partition_by"], "$.id")
        self.assertEqual([(r["partition"], len(r["steps"])) for r in rep["traces"]], [("REQ-1", 7), ("REQ-2", 3)])
        self.assertTrue(rep["traces"][0]["trace"].endswith('["REQ-1"]'))
        self.assertEqual(rep["coverage"]["actions_rejected"], ["submit", "pay"])
        # Without partition_by the interleaved log is not one run.
        unsplit = E2E_OBS.replace('partition_by = "$.id"\n', 'ignore = ["$.id"]\n', 1).replace(
            'ignore = ["$.updated_at"]', 'ignore = ["$.updated_at", "$.id"]').replace('ignore = ["$.id"]\n', "", 1)
        rep = _run(APPROVAL_SPEC, unsplit, E2E_LOG, jsonl=True)
        self.assertEqual(rep["status"], "REFINEMENT_VIOLATED")

    def test_ambiguous_partition_keys_exit_2(self):
        obs = SEQ_OBS.replace("[map]", 'partition_by = "$.e"\n[map]')

        def log(*rows):
            return "".join(json.dumps(r) + "\n" for r in rows)

        ok = _run(SEQ_SPEC, obs, log({"state": {"e": 1, "ph": "a", "k": 0}}, {"state": {"e": 2, "ph": "a", "k": 0}},
                                     {"state": {"e": 1, "ph": "b", "k": 0}, "action": "ab"}), jsonl=True)
        self.assertEqual(ok["status"], "CONFORMS")
        cases = [
            (log({"state": {"ph": "a", "k": 0}}), "path \\$\\.e is undefined"),
            (log({"state": {"e": None, "ph": "a", "k": 0}}), "must be a string or an integer, got null"),
            (log({"state": {"e": True, "ph": "a", "k": 0}}), "got bool"),
            (log({"state": {"e": 1.5, "ph": "a", "k": 0}}), "got number"),
            (log({"state": {"e": 1, "ph": "a", "k": 0}}, {"state": {"e": "1", "ph": "a", "k": 0}}), "mix strings and integers"),
            (log({"state": {"e": 1, "ph": "a", "k": 0}}, {"state": {"e": 2, "ph": "b", "k": 0}, "action": "ab"}),
             "partition .*step 0 must not specify an `action`|step 0 must not specify an `action`"),
        ]
        for trace, msg in cases:
            with self.subTest(msg=msg), self.assertRaisesRegex(runner.XiryuError, msg):
                _run(SEQ_SPEC, obs, trace, jsonl=True)
        for bad in ('partition_by = "$"', 'partition_by = "$.a[*]"', 'partition_by = "len($.a)"', "partition_by = 3"):
            with self.subTest(bad=bad), self.assertRaises(tr.ObsError):
                _run(SEQ_SPEC, SEQ_OBS.replace("[map]", bad + "\n[map]"), _seq(("a", 0)))


class ObsAuditTest(unittest.TestCase):
    def _codes(self, rep: dict) -> list[str]:
        return [f["code"] for f in rep["obs_audit"]["findings"]]

    def test_shipped_examples_pass_strict(self):
        for args in ([str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "good.json")],
                     ["--jsonl", str(EX / "approval.xry"), str(EX / "obs_e2e.toml"), str(EX / "e2e_partitioned.jsonl")]):
            proc = _cli("--strict-obs", *args)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_findings_and_strict_rejection(self):
        good = _seq(("a", 0), ("b", 0))
        ghost_const = SEQ_OBS.replace('k = "$.k"', 'k = "ghost.g"') + '[ghost.g]\ntype = "int"\nrange = [0, 2]\ninit = "0"\nnext = "ghost.g"\n'
        cases = [
            (SEQ_OBS.replace('k = "$.k"', 'k = "0"').replace("[map]", 'ignore = ["$.k"]\n[map]'), "CONSTANT_PROJECTION"),
            (ghost_const.replace("[map]", 'ignore = ["$.k"]\n[map]'), "CONSTANT_PROJECTION"),
            (SEQ_OBS.replace("[map]", 'rank = "1"\n[map]'), "CONSTANT_PROJECTION"),
            (SEQ_OBS.replace("[map]", 'hidden = ["k"]\nignore = ["$.k"]\n[map]').replace('k = "$.k"\n', ""), None),
            (SEQ_OBS.replace("[map]", 'unmapped_fields = "allow"\n[map]'), "UNMAPPED_ALLOW"),
            (SEQ_OBS.replace("[map]", 'ignore = ["$[*]"]\n[map]'), "BROAD_IGNORE"),
            (SEQ_OBS.replace("[map]", 'ignore = ["$"]\n[map]'), "BROAD_IGNORE"),
        ]
        for obs, code in cases:
            with self.subTest(code=code, obs=obs):
                rep = _run(SEQ_SPEC, obs, good)
                if code is None:
                    self.assertEqual(rep["status"], "CONFORMS")
                    self.assertIn("HIDDEN_VARIABLES", self._codes(rep))  # info only: 1 of 2 is not "more than half"
                    self.assertNotIn("EXCESSIVE_HIDDEN", self._codes(rep))
                    self.assertEqual(_run(SEQ_SPEC, obs, good, strict_obs=True)["status"], "CONFORMS")
                    continue
                self.assertIn(code, self._codes(rep))
                self.assertTrue(any(w.startswith(code) for w in rep["assurance_warnings"]))
                self.assertIn(f"Assurance warning: {code}", tr.format_text_report(rep))
                with self.assertRaisesRegex(tr.ObsError, f"rejected by --strict-obs: {code}"):
                    _run(SEQ_SPEC, obs, good, strict_obs=True)
        # A ghost that reads the snapshot (directly or through another ghost) is not constant.
        chained = SEQ_OBS.replace('k = "$.k"', 'k = "ghost.b"') + \
            '[ghost.a]\ntype = "int"\nrange = [0, 2]\ninit = "$.k"\nnext = "$.k"\n' \
            '[ghost.b]\ntype = "int"\nrange = [0, 2]\ninit = "0"\nnext = "ghost.a"\n'
        self.assertNotIn("CONSTANT_PROJECTION", self._codes(_run(SEQ_SPEC, chained, good)))
        # More than half of the variables hidden.
        three = "mode bmc\nsteps 2\nvar x\nvar y\nvar z\ninit not x\nforbid false\n"
        obs3 = 'schema = "xiryu-obs/v1"\nhidden = ["y", "z"]\n[map]\nx = "$.x"\n'
        rep = _run(three, obs3, _steps({"x": False}))
        self.assertIn("EXCESSIVE_HIDDEN", self._codes(rep))
        with self.assertRaisesRegex(tr.ObsError, "EXCESSIVE_HIDDEN"):
            _run(three, obs3, _steps({"x": False}), strict_obs=True)

    def test_excessive_ignore_is_measured_on_the_snapshots(self):
        obs = SEQ_OBS.replace("[map]", 'ignore = ["$.meta"]\n[map]')
        light = _steps({"ph": "a", "k": 0, "meta": {"x": 1}})
        rep = _run(SEQ_SPEC, obs, light)
        self.assertEqual(rep["obs_audit"]["leaf_values"], {"read": 2, "ignored": 1, "unmapped": 0})
        self.assertNotIn("EXCESSIVE_IGNORE", self._codes(rep))
        heavy = _steps({"ph": "a", "k": 0, "meta": {"x": 1, "y": 2, "z": [3]}})
        rep = _run(SEQ_SPEC, obs, heavy)
        self.assertIn("EXCESSIVE_IGNORE", self._codes(rep))
        with self.assertRaisesRegex(runner.XiryuError, "rejected by --strict-obs: EXCESSIVE_IGNORE"):
            _run(SEQ_SPEC, obs, heavy, strict_obs=True)
        proc = _cli("--strict-obs", str(EX / "approval.xry"), str(EX / "obs.toml").replace("obs.toml", "missing.toml"), str(EX / "good.json"))
        self.assertEqual(proc.returncode, 2)


class StrictObsCliTest(unittest.TestCase):
    def test_strict_obs_rejection_is_exit_2_without_report(self):
        with tempfile.TemporaryDirectory() as d:
            obs = Path(d) / "obs.toml"
            obs.write_text(APPROVAL_OBS.replace("[map]", 'unmapped_fields = "allow"\n[map]', 1), encoding="utf-8")
            out = Path(d) / "r.json"
            loose = _cli(str(EX / "approval.xry"), str(obs), str(EX / "good.json"))
            self.assertEqual(loose.returncode, 0)
            self.assertIn("Assurance warning: UNMAPPED_ALLOW", loose.stdout)
            proc = _cli("--strict-obs", "--json-out", str(out), str(EX / "approval.xry"), str(obs), str(EX / "good.json"))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("rejected by --strict-obs: UNMAPPED_ALLOW", proc.stderr)
            self.assertNotIn("[trace] Result", proc.stdout)
            self.assertFalse(out.exists())


class PremiseTest(unittest.TestCase):
    def test_premises_and_bmc_bound(self):
        rep = _run(APPROVAL_SPEC, APPROVAL_OBS, GOOD)
        prem = rep["premises"]
        self.assertEqual((prem["spec_mode"], prem["spec_steps"]), ("bmc", 8))
        self.assertIn("xiryu check", prem["spec_properties"])
        self.assertEqual(prem["max_abstract_depth_upper_bound"], 8)
        self.assertEqual(rep["assurance_warnings"], [])
        short = APPROVAL_SPEC.replace("steps 8", "steps 3")
        rep = _run(short, APPROVAL_OBS, GOOD)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertTrue(any(w.startswith("BMC_BOUND_EXCEEDED") for w in rep["assurance_warnings"]))
        self.assertIn("Premise: not checked by trace refine", tr.format_text_report(rep))
        ind = APPROVAL_SPEC.replace("mode bmc\nsteps 8", "mode induction\nsteps 1")
        rep = _run(ind, APPROVAL_OBS, GOOD)
        self.assertFalse(any(w.startswith("BMC_BOUND_EXCEEDED") for w in rep["assurance_warnings"]))

    def test_check_properties(self):
        spec = SEQ_SPEC.replace("forbid false", "forbid ph == c and k == 1")
        trace = _seq(("a", 0), ("b", 0), ("b", 1), ("c", 1))
        self.assertEqual(_run(spec, SEQ_OBS, trace)["status"], "CONFORMS")
        rep = _run(spec, SEQ_OBS, trace, check_properties=True)
        res = _one(rep)
        self.assertEqual((rep["status"], rep["exit_code"]), ("PROPERTY_VIOLATED", 1))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("FORBID_REACHED", 3))
        self.assertTrue(rep["premises"]["properties_checked_on_traces"])
        # Only some explanations reach the forbidden state: a warning, not a verdict.
        hid = "mode bmc\nsteps 3\nvar armed\nvar fired\ninit not armed and not fired\n" \
              "action arm: not armed => next.armed\naction fire: armed and not fired => next.fired\nforbid armed\n"
        obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        rep = _run(hid, obs, _steps({"fired": False}, {"fired": False}), check_properties=True)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertTrue(any(w.startswith("FORBID_POSSIBLE") for w in rep["assurance_warnings"]))
        # Precedence: a refinement violation in another trace wins.
        rep = _run(spec, SEQ_OBS, trace, _seq(("a", 0), ("c", 0)), check_properties=True)
        self.assertEqual(rep["status"], "REFINEMENT_VIOLATED")


class NearMissTest(unittest.TestCase):
    def test_near_miss_names_failing_conjuncts(self):
        res = _one(_run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 0), actions=["bc"])))
        nm = res["diagnostic"]["near_miss"]
        self.assertEqual((res["reason_code"], nm["action"]), ("GUARD_FALSE", "bc"))
        self.assertEqual(nm["failing_guard"], ["ph == b"])
        res = _one(_run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 1))))
        nm = res["diagnostic"]["near_miss"]
        self.assertEqual(res["reason_code"], "NO_MATCHING_TRANSITION")
        self.assertEqual(nm["mismatches"], 1)
        self.assertIn((nm["action"], nm["frame_violations"]), [("ab", ["k"]), ("inc", ["ph"])])
        self.assertEqual(res["diagnostic"]["diff"], {"ph": ["a", "b"], "k": [0, 1]})
        with mock.patch.object(tr, "MAX_NEAR_MISS_PAIRS", 1):
            nm = _one(_run(SEQ_SPEC, SEQ_OBS, _seq(("a", 0), ("b", 1))))["diagnostic"]["near_miss"]
            self.assertEqual(nm["searched"], "truncated")

    def test_compact_json_cli(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "r.json"
            proc = _cli("--json", "--json-out", str(out), str(EX / "approval.xry"), str(EX / "obs.toml"), str(EX / "self_approval.json"))
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertEqual(proc.stdout.count("\n"), 1)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep, json.loads(out.read_text(encoding="utf-8")))
            self.assertIn("\n  ", out.read_text(encoding="utf-8"))
        diag = _one(rep)["diagnostic"]
        self.assertEqual(diag["diff"], {"st": ["submitted", "approved"]})
        self.assertEqual((diag["near_miss"]["action"], diag["near_miss"]["failing_effect"]), ("approve", ["next.sod_ok"]))
        for k in ("scope", "unmodeled", "premises", "obs_audit", "assurance_warnings"):
            self.assertIn(k, rep)
        self.assertIn("not a proof", rep["scope"])

    @requires_cadical
    @requires_kernel
    def test_dsl_near_miss_uses_domain_names(self):
        lines = DSL_GOOD.splitlines()
        res = _one(_dsl_run(DSL_OBS, "\n".join(lines[:4] + lines[6:]) + "\n"))
        nm = res["diagnostic"]["near_miss"]
        self.assertEqual((res["reason_code"], nm["action"]), ("GUARD_FALSE", "pay"))
        self.assertEqual(nm["from"]["state"], "submitted")
        self.assertEqual(res["diagnostic"]["diff"], {"state": ["submitted", "paid"], "sod_ok": [False, True]})



class ReviewRegressionPhase15Test(unittest.TestCase):
    """Independent review of the Phase 1.5 changes."""

    SPEC = "mode bmc\nsteps 3\nvar h\nint x 0..2\ninit x == 0\naction inc: x < 2 => next.x == x + 1\n"
    OBS = 'schema = "xiryu-obs/v1"\nhidden = ["h"]\n[map]\nx = "$.x"\n'
    TRACE = _steps({"x": 0}, {"x": 1}, {"x": 2}, actions=["inc", "inc"])

    def test_forbids_are_judged_per_explanation_path(self):
        # Two forbids that together cover every state of step 1 (h is hidden): a violation, not two warnings.
        split = self.SPEC + "forbid x == 1 and h\nforbid x == 1 and not h\n"
        rep = _run(split, self.OBS, self.TRACE, check_properties=True)
        self.assertEqual((rep["status"], _one(rep)["reason_code"], _one(rep)["failed_step"]), ("PROPERTY_VIOLATED", "FORBID_REACHED", 1))
        diag = _one(rep)["diagnostic"]
        self.assertIsNone(diag["prev_belief_sample"])
        self.assertEqual(len(diag["explanation_sample"]), 2)
        # Each explanation is bad at a different step: still every path is bad.
        staggered = self.SPEC + "forbid (x == 1 and h) or (x == 2 and not h)\n"
        rep = _run(staggered, self.OBS, self.TRACE, check_properties=True)
        self.assertEqual((rep["status"], _one(rep)["failed_step"]), ("PROPERTY_VIOLATED", 2))
        # Only one of the two explanations is bad: a warning, CONFORMS.
        one = self.SPEC + "forbid x == 1 and h\n"
        rep = _run(one, self.OBS, self.TRACE, check_properties=True)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertTrue(any(w.startswith("FORBID_POSSIBLE") for w in rep["assurance_warnings"]))
        self.assertIn("checked on the explained states", rep["premises"]["spec_properties"])
        self.assertIn("not checked by trace refine", _run(one, self.OBS, self.TRACE)["premises"]["spec_properties"])

    def test_rejection_cannot_raise_rank(self):
        trace = _recs(_rec("b", 0, 1, None), _rec("b", 0, 5, "ab", "rejected"))
        res = _one(_run(SEQ_SPEC, RANK_OBS, trace, check_init=False))
        self.assertEqual((res["reason_code"], res["failed_step"]), ("REJECTED_RANK_INCREASED", 1))
        ok = _recs(_rec("b", 0, 5, None), _rec("b", 0, 5, "ab", "rejected"), _rec("b", 0, 4, None))
        self.assertEqual(_run(SEQ_SPEC, RANK_OBS, ok, check_init=False)["status"], "CONFORMS")

    def test_no_check_init_warns_that_premises_do_not_transfer(self):
        rep = _run(SEQ_SPEC, SEQ_OBS, _seq(("b", 0), ("c", 0)), check_init=False)
        self.assertTrue(any(w.startswith("UNCHECKED_START") for w in rep["assurance_warnings"]))
        self.assertIn("depth_note", rep["premises"])

    def test_json_out_cannot_overwrite_a_partition_certificate(self):
        with tempfile.TemporaryDirectory() as d:
            certs = Path(d) / "certs"
            proc = _cli("--emit-certificate", str(certs), "--json-out", str(certs / "trace7.drat"), "--jsonl",
                        str(EX / "approval.xry"), str(EX / "obs_e2e.toml"), str(EX / "e2e_partitioned.jsonl"))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("would overwrite a certificate", proc.stderr)


class ReviewRegression46Test(unittest.TestCase):
    """Independent review of PR #46."""

    def test_value_read_below_an_ignored_prefix_counts_as_read(self):
        obs = 'schema = "xiryu-obs/v1"\nignore = ["$.obj"]\n[map]\nph = "$.obj.ph"\nk = "$.k"\n'
        trace = _steps(*({"obj": {"ph": p, "meta": 0}, "k": 0} for p in ("a", "b")))
        rep = _run(SEQ_SPEC, obs, trace)
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertNotIn("EXCESSIVE_IGNORE", [f["code"] for f in rep["obs_audit"]["findings"]])
        self.assertEqual(_run(SEQ_SPEC, obs, trace, strict_obs=True)["status"], "CONFORMS")

    def test_lone_surrogate_in_trace_is_invalid_input_not_a_crash(self):
        obs = SEQ_OBS.replace("[map]", 'partition_by = "$.id"\n[map]')
        rows = [{"state": {"id": "\ud800", "ph": "a", "k": 0}}, {"state": {"id": "\ud800", "ph": "b", "k": 0}}]
        text = "".join(json.dumps(r) + "\n" for r in rows)
        self.assertIn("\\ud800", text)
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            (dp / "s.xry").write_text(SEQ_SPEC, encoding="utf-8")
            (dp / "o.toml").write_text(obs, encoding="utf-8")
            (dp / "t.jsonl").write_text(text, encoding="utf-8")
            proc = _cli("--json", "--jsonl", str(dp / "s.xry"), str(dp / "o.toml"), str(dp / "t.jsonl"))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("lone surrogate", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    @requires_cadical
    @requires_kernel
    def test_dsl_explanation_sample_uses_dsl_names(self):
        spec, decl = tr.load_declarative_spec(DSL_SPEC, "state_machine")
        naming = tr._Naming(decl, spec)
        raw = {}
        for xry_name, disp in naming.var_display.items():
            vals = naming.enum_display.get(xry_name)
            raw[xry_name] = next(iter(vals)) if vals else False
        res = {"steps": [], "diagnostic": {"observed": dict(raw), "explanation_sample": [dict(raw)]}}
        tr._display_result(res, naming)
        self.assertEqual(res["diagnostic"]["explanation_sample"], [res["diagnostic"]["observed"]])
        self.assertTrue(set(res["diagnostic"]["explanation_sample"][0]) <= set(naming.var_display.values()))



# ------------------------------------------------------------------ Issue #119: `map` / `set` specs
# Hand enumeration of the unexpanded spec (independent of the product's tables): declarations are
# numbered 0 (`locked`), 1 (`busy`); actions 0 (`lock`), 1 (`unlock`); keys alice=0, bob=1, carol=2.
LOCKS_SPEC = (
    "mode bmc\nsteps 4\nmap locked : alice | bob | carol -> bool = false\nvar busy\ninit not busy\n"
    "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy\n"
    "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"
    "forbid locked[alice] and locked[bob]\n"
)
LOCKS_KEYS = ("alice", "bob", "carol")
LOCKS_INTERNAL = {
    **{f"lock({k})": f"@a0.{i}" for i, k in enumerate(LOCKS_KEYS)},
    **{f"unlock({k})": f"@a1.{i}" for i, k in enumerate(LOCKS_KEYS)},
}
LOCKS_CELLS = {f"locked[{k}]": f"@0.{i}" for i, k in enumerate(LOCKS_KEYS)}


def _locks_obs(keys=None, extra: str = "") -> str:
    keys = [f"locked[{k}]" for k in LOCKS_KEYS] if keys is None else keys
    rows = "".join(f"\"{name}\" = 'contains($.held, \"{name[7:-1]}\")'\n" for name in keys)
    return f'schema = "xiryu-obs/v1"\n{extra}[map]\n{rows}busy = \'len($.held) > 0\'\n'


def _locks_state(*held: str) -> dict:
    """The expected abstract state (public names) of a snapshot holding `held`."""
    return {**{f"locked[{k}]": k in held for k in LOCKS_KEYS}, "busy": bool(held)}


# lock(alice); lock(bob) rejected (busy); unlock(alice); lock(bob)
LOCKS_TRACE = {"steps": [
    {"state": {"held": []}},
    {"action": "lock(alice)", "state": {"held": ["alice"]}},
    {"action": "lock(bob)", "outcome": "rejected", "state": {"held": ["alice"]}},
    {"action": "unlock(alice)", "state": {"held": []}},
    {"action": "lock(bob)", "state": {"held": ["bob"]}},
]}


class MapSpecTest(unittest.TestCase):
    """`trace refine` on a `.xry` spec with a `map` (Issue #119): public names at the entrance (trace
    actions, `[map]` keys) and at the exit (report), internal names in `steps[].internal`."""

    def test_public_names_in_and_out_internal_names_for_attest(self):
        rep = _run(LOCKS_SPEC, _locks_obs(), LOCKS_TRACE)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))
        steps = _one(rep)["steps"]
        # Per public name: state values, executed step, explanation (public) and its internal name.
        exp = [
            (None, "applied", _locks_state(), [], None),
            ("lock(alice)", "applied", _locks_state("alice"), ["lock(alice)"], "lock(alice)"),
            ("lock(bob)", "rejected", _locks_state("alice"), ["<rejected>"], "<rejected>"),
            ("unlock(alice)", "applied", _locks_state(), ["unlock(alice)"], "unlock(alice)"),
            ("lock(bob)", "applied", _locks_state("bob"), ["lock(bob)"], "lock(bob)"),
        ]
        self.assertEqual(
            [(s["action"], s["outcome"], s["observed"], s["explanations"], s["certain_label"]) for s in steps], exp)
        self.assertEqual([s["abstract"] for s in steps], [e[2] for e in exp])
        internal = lambda x: LOCKS_INTERNAL.get(x, x)  # noqa: E731
        self.assertEqual(
            [s["internal"] for s in steps],
            [{"action": internal(a), "explanations": [internal(x) for x in ex], "certain_label": internal(c)}
             for a, _o, _st, ex, c in exp],
        )
        cov = rep["coverage"]
        self.assertEqual(cov["actions_covered"], ["lock(alice)", "lock(bob)", "unlock(alice)"])
        self.assertEqual(cov["actions_uncovered"], ["lock(carol)", "unlock(bob)", "unlock(carol)"])
        self.assertEqual(cov["actions_rejected"], ["lock(bob)"])
        self.assertEqual(cov["actions_total"], 6)

    def test_hidden_cell_and_obs_audit_use_public_names(self):
        obs = _locks_obs(keys=["locked[alice]", "locked[bob]"], extra='hidden = ["locked[carol]"]\n')
        rep = _run(LOCKS_SPEC, obs, LOCKS_TRACE)
        self.assertEqual(rep["status"], "CONFORMS", rep)
        self.assertEqual(rep["hidden"], ["locked[carol]"])
        details = [f["detail"] for f in rep["obs_audit"]["findings"]]
        self.assertIn("not observed (belief tracking): locked[carol]", details)
        self.assertEqual(_one(rep)["steps"][4]["abstract"], _locks_state("bob"))

    def test_unresolvable_names_are_errors(self):
        bad_trace = copy.deepcopy(LOCKS_TRACE)
        cases = {
            "unknown key in trace": (_locks_obs(), "lock(dave)", "undeclared action 'lock(dave)'"),
            "internal name in trace": (_locks_obs(), "@a0.0", "undeclared action '@a0.0'"),
            "template name in trace": (_locks_obs(), "lock", "undeclared action 'lock'"),
        }
        for name, (obs, act, msg) in cases.items():
            with self.subTest(name):
                bad_trace["steps"][1]["action"] = act
                with self.assertRaises(runner.XiryuError) as cm:
                    _run(LOCKS_SPEC, obs, bad_trace)
                self.assertIn(msg, str(cm.exception))
        obs_cases = {
            "unknown key in [map]": (_locks_obs(keys=["locked[alice]", "locked[bob]", "locked[dave]"]),
                                     "undeclared abstract variable 'locked[dave]'"),
            "internal name in [map]": (_locks_obs(keys=["locked[alice]", "locked[bob]"]) + "\"@0.2\" = 'true'\n",
                                       "undeclared abstract variable '@0.2'"),
            "unknown name in hidden": (_locks_obs(keys=["locked[alice]", "locked[bob]"], extra='hidden = ["locked[dave]"]\n'),
                                       "`hidden` names undeclared abstract variable 'locked[dave]'"),
            "cell neither mapped nor hidden": (_locks_obs(keys=["locked[alice]", "locked[bob]"]),
                                               "neither mapped nor `hidden`: locked[carol]"),
            "whole map in [map]": (_locks_obs() + "locked = '$.held'\n", "Issue #119 Phase 3"),
            "whole map in hidden": (_locks_obs(keys=[], extra='hidden = ["locked"]\n'), "Issue #119 Phase 3"),
        }
        for name, (obs, msg) in obs_cases.items():
            with self.subTest(name):
                with self.assertRaises(tr.ObsError) as cm:
                    _run(LOCKS_SPEC, obs, LOCKS_TRACE)
                self.assertIn(msg, str(cm.exception))

    def test_failure_diagnostics_use_public_names(self):
        # lock(alice) observed as bob holding the lock.
        trace = {"steps": [{"state": {"held": []}}, {"action": "lock(alice)", "state": {"held": ["bob"]}}]}
        res = _one(_run(LOCKS_SPEC, _locks_obs(), trace))
        self.assertEqual((res["status"], res["reason_code"]), ("REFINEMENT_VIOLATED", "EFFECT_MISMATCH"))
        diag = res["diagnostic"]
        self.assertEqual(diag["action"], "lock(alice)")
        self.assertEqual(diag["observed"], _locks_state("bob"))
        self.assertEqual(diag["diff"], {"locked[bob]": [False, True], "busy": [False, True]})
        self.assertEqual(diag["prev_belief_sample"], [_locks_state()])
        nm = diag["near_miss"]
        self.assertEqual((nm["action"], nm["from"], nm["to"]), ("lock(alice)", _locks_state(), _locks_state("bob")))
        self.assertEqual((nm["failing_effect"], nm["frame_violations"]), (["next.locked[alice]"], ["locked[bob]"]))
        self.assertEqual(res["steps"][0]["internal"], {"action": None})
        # A value outside the cell's type: the item names the cell by its public name.
        spec = "mode bmc\nsteps 1\nmap st : alice | bob -> idle | busy = idle\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\n[map]\n"st[alice]" = \'$.a\'\n"st[bob]" = \'$.b\'\n'
        res = _one(_run(spec, obs, {"steps": [{"state": {"a": "idle", "b": "weird"}}]}))
        self.assertEqual((res["status"], res["reason_code"]), ("INVALID_TRACE", "MAP_NOT_TOTAL"))
        self.assertEqual(res["diagnostic"]["item"], "map st[bob]")
        self.assertTrue(res["diagnostic"]["detail"].startswith("map st[bob]: st[bob]: value 'weird'"), res["diagnostic"])

    def test_forbid_text_uses_public_names(self):
        spec = ("mode bmc\nsteps 2\nset m : a | b\naction put(k in m): not m[k] => next.m[k]\n"
                "forbid m[a] and m[b]\n")
        obs = 'schema = "xiryu-obs/v1"\n[map]\n"m[a]" = \'$.a\'\n"m[b]" = \'$.b\'\n'
        trace = _steps({"a": False, "b": False}, {"a": True, "b": False}, {"a": True, "b": True},
                       actions=["put(a)", "put(b)"])
        res = _one(_run(spec, obs, trace, check_properties=True))
        self.assertEqual((res["status"], res["reason_code"], res["failed_step"]), ("PROPERTY_VIOLATED", "FORBID_REACHED", 2))
        self.assertIn("m[a] and m[b]", res["diagnostic"]["detail"])
        self.assertNotIn("@", res["diagnostic"]["detail"])
        self.assertEqual(res["diagnostic"]["explanation_sample"], [{"m[a]": True, "m[b]": True}])

    def test_cli_text_json_and_json_out(self):
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            (dp / "s.xry").write_text(LOCKS_SPEC, encoding="utf-8")
            (dp / "o.toml").write_text(_locks_obs(), encoding="utf-8")
            (dp / "t.json").write_text(json.dumps(LOCKS_TRACE), encoding="utf-8")
            args = [str(dp / "s.xry"), str(dp / "o.toml"), str(dp / "t.json")]
            text = _cli(*args)
            self.assertEqual(text.returncode, 0, text.stdout + text.stderr)
            self.assertIn("uncovered: lock(carol), unlock(bob), unlock(carol)", text.stdout)
            self.assertIn("actions rejected: lock(bob)", text.stdout)
            self.assertNotIn("@", text.stdout)
            out = dp / "r.json"
            compact = _cli("--json", "--json-out", str(out), *args)
            self.assertEqual(compact.returncode, 0, compact.stderr)
            rep = json.loads(compact.stdout)
            self.assertEqual(rep, json.loads(out.read_text(encoding="utf-8")))
            # `@` appears only in the internal-name fields.
            no_internal = json.dumps({**rep, "traces": [{**t, "steps": [{k: v for k, v in s.items() if k != "internal"}
                                                                         for s in t["steps"]]} for t in rep["traces"]]})
            self.assertNotIn("@", no_internal)
            self.assertEqual([s["internal"]["action"] for s in _one(rep)["steps"]],
                             [None, "@a0.0", "@a0.1", "@a1.0", "@a0.1"])
            # Unknown public name in the trace: exit 2, no verdict.
            bad = copy.deepcopy(LOCKS_TRACE)
            bad["steps"][1]["action"] = "lock(dave)"
            (dp / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
            proc = _cli(str(dp / "s.xry"), str(dp / "o.toml"), str(dp / "bad.json"))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("undeclared action 'lock(dave)'", proc.stderr)
            # `--concurrent` does not support maps yet.
            proc = _cli("--concurrent", *args)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("`xiryu trace refine --concurrent` does not support `map` / `set` declarations yet", proc.stderr)

    def test_spec_without_maps_has_identical_internal_field(self):
        steps = _one(_run(APPROVAL_SPEC, APPROVAL_OBS, GOOD))["steps"]
        for s in steps:
            self.assertEqual(s["internal"], {"action": s["action"], "explanations": s["explanations"],
                                             "certain_label": s["certain_label"]})

    @requires_cadical
    @requires_kernel
    def test_certificate_for_a_map_spec(self):
        trace = {"steps": [{"state": {"held": []}}, {"action": "lock(alice)", "state": {"held": ["bob"]}}]}
        with tempfile.TemporaryDirectory() as d:
            res = _one(_run(LOCKS_SPEC, _locks_obs(), trace, certificate_dir=Path(d)))
            self.assertEqual(res["certificate"]["status"], "KERNEL_ACCEPTED", res["certificate"])
            cert = res["certificate"]
            proc = subprocess.run([str(KERNEL_BIN), cert["cnf"], cert["drat"]], capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
