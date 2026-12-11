"""Tests for serial trace refinement with a JSON observation projection (`xiryu.py trace refine`, #29 Phase 1)."""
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
        """`trace check` still parses the same arguments next to the new `refine` subcommand."""
        proc = subprocess.run(
            [sys.executable, str(CLI), "trace", "check", "--help"], cwd=str(REPO), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0)
        for flag in ("--jsonl", "--from-cex", "--json-out", "--expect-violation", "--no-check-init"):
            self.assertIn(flag, proc.stdout)


if __name__ == "__main__":
    unittest.main()
