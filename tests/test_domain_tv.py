"""Per-instance 1-step translation validation (TV) for DSFLs (xiryu-forge/domain_tv.py).

Faulty translators are injected IN MEMORY (output transforms or source replacements compiled into
a separate module) and the live gate is bypassed with the existing TEST-ONLY hooks
(`domain_engine._verify_specs_with_snapshot`, `_run_main_in_process`). Each fault is shown to be
caught by TV on a single spec, i.e. without the generator corpus.
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_cli

import bmc_compiler as bc
import domain_engine
import domain_tv
import runner
from runner import XiryuError
from test_domain_dsl import (
    APPROVAL_DIR,
    EX_DIR,
    _copy_approval,
    _NO_SEM_REF_SRC,
    _REF_SRC,
    _TRANS_SRC,
    _approval_faults,
    _faulty_translator,
    _load_fresh,
    _run_main_in_process,
    _rw_n3,
    _rw_n6,
    _rw_n7,
    _snapshot,
)

TV_FAIL_PREFIX = "DOMAIN MISMATCH: 1-step translation validation failed"


def _ex(name: str) -> str:
    return (EX_DIR / name).read_text(encoding="utf-8")


def _write(td: Path, name: str, text: str) -> Path:
    p = td / name
    p.write_text(text, encoding="utf-8")
    return p


def _tv(text: str, trans_mod=None, ref_src: str | None = None) -> domain_tv.TVResult:
    snap = _snapshot(trans_mod=trans_mod, ref_src=ref_src)
    return domain_engine.run_translation_validation(snap, text, snap.trans_mod.translate(text))


# ---------------------------------------------------------------- fault sources
def _rw_horizon_cap(xry: str) -> str:
    """Review fault N5 / X1: horizons >= 8 are cut by one step."""
    return re.sub(
        r"^steps (\d+)$", lambda m: f"steps {int(m.group(1)) - 1 if int(m.group(1)) >= 8 else m.group(1)}", xry, flags=re.M
    )


def _rw_drop_last_assume(xry: str) -> str:
    """Review fault Y1-style: the last `assume` (lowered to `rule`) is dropped."""
    lines = xry.split("\n")
    idx = [i for i, line in enumerate(lines) if line.startswith("rule ")]
    return "\n".join(line for i, line in enumerate(lines) if not idx or i != idx[-1])


HORIZON_SPEC = """horizon 8
states s0, s1, s2, s3, s4, s5, s6, s7, s8
initial s0
roles r
transition t0: s0 -> s1 by r
transition t1: s1 -> s2 by r
transition t2: s2 -> s3 by r
transition t3: s3 -> s4 by r
transition t4: s4 -> s5 by r
transition t5: s5 -> s6 by r
transition t6: s6 -> s7 by r
transition t7: s7 -> s8 by r
forbid_state s8
"""

ASSUME_SPEC = """horizon 2
states s0, s1
initial s0
roles r
flags f, g
assume !g
assume !f
transition t: s0 -> s0 by r set f
transition go: s0 -> s1 by r when f
forbid_state s1
"""

# A fault in a construct the verdict does not depend on: the explicit reference AGREES with the
# faulty pipeline here, only TV notices (per-instance proof instead of verdict sampling).
VERDICT_NEUTRAL_SPEC = """horizon 3
states s0, s1, sink
initial s0
roles r
counter c 2
transition up: s0 -> s0 by r when c >= 0 inc c
transition go: s0 -> s1 by r
forbid_state sink
"""


def _lowering_faults():
    fm = _approval_faults()
    src = lambda name, i=0: (lambda: _faulty_translator("source", fm.FAULTS[name][1][i]))  # noqa: E731
    out = lambda fn: (lambda: _faulty_translator("output", fn))  # noqa: E731
    return [
        # (label, spec text, translator factory, expected obligation fragment)
        ("deny ignores role (F10)", _ex("repro_B_deny_other_role.aflow"), src("F10-deny-ignores-role"), "Trans(pay by clerk)"),
        ("multi-clear drop last (F17/D1)", _ex("repro_D1_multi_clear.aflow"),
         out(fm.FAULTS["F17-d1-multi-clear-first-only"][1]), "Trans(clr by r)"),
        ("require_before flag skips initial (F18/D2)", _ex("repro_D2_rb_flag_in_initial.aflow"),
         out(fm.FAULTS["F18-d2-rb-flag-skip-initial"][1]), "obligation Bad"),
        ("`c >= 0` lowered to false (N3)", _ex("repro_N3_counter_ge_zero.aflow"), out(_rw_n3), "Trans(go by r)"),
        ("reset dropped (F15)", _ex("repro_reset_required.aflow"), src("F15-drop-single-reset"), "Trans(rst by r)"),
        ("horizon cap (N5/X1)", HORIZON_SPEC, out(_rw_horizon_cap), "`steps 7` but the domain horizon is 8"),
        ("assume dropped (Y1-style)", ASSUME_SPEC, out(_rw_drop_last_assume), "obligation Assume"),
        ("forbid_flag guard skips initial (N7)", _ex("repro_N7_forbid_flag_guard_initial.aflow"), out(_rw_n7), "obligation Bad"),
        ("counter may start at 1 (N6)", _ex("repro_N6_counter_init_zero_max5.aflow"), out(_rw_n6), "obligation Init"),
        ("`c >= 0` false, verdict-neutral spec (N3)", VERDICT_NEUTRAL_SPEC, out(_rw_n3), "Trans(up by r)"),
    ]


# Front-end (parser) faults injected into translator.py's OWN parser. agy's experiment 1 built
# Side B from `translator.parse_flow_spec`, so it shared exactly these bugs and could not see them.
PARSER_FAULTS = [
    (
        "P1 clause list drops its last item",
        "        out[kw] = \" \".join(toks)",
        "        out[kw] = \" \".join(toks[:-1]).rstrip(\",\") if kw != \"when\" and len(toks) > 1 else \" \".join(toks)",
        "repro_D1_multi_clear.aflow",
    ),
    (
        "P2 `!` honoured only on the first guard atom",
        "            atoms.append(GuardAtom(kind=\"flag\", name=fname, negated=True))",
        "            atoms.append(GuardAtom(kind=\"flag\", name=fname, negated=not atoms))",
        "NEG_SECOND",
    ),
    (
        "P3 transition role off by one in the role list",
        "        seen_tr_names.add(tname)\n",
        "        seen_tr_names.add(tname)\n        role = roles[(roles.index(role) + 1) % len(roles)]\n",
        "repro_B_deny_other_role.aflow",
    ),
    (
        "P4 transition header source/target swapped",
        "        tname, src, dst, role, tail = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or \"\"",
        "        tname, dst, src, role, tail = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or \"\"",
        "repro_X4_deny_detour_trace.aflow",
    ),
]

NEG_SECOND_SPEC = """horizon 2
states s0, s1
initial s0
roles r
flags a, b
transition seta: s0 -> s0 by r set a
transition go: s0 -> s1 by r when a and !b
forbid_state s1 when b
"""


def _parser_fault_spec(key: str) -> str:
    return NEG_SECOND_SPEC if key == "NEG_SECOND" else _ex(key)


def _parser_faulty(old: str, new: str):
    assert _TRANS_SRC.count(old) == 1, old
    return _load_fresh(APPROVAL_DIR / "translator.py", _TRANS_SRC.replace(old, new, 1))


def _sem_from_flowspec(fs) -> dict:
    """Side B semantics built from the TRANSLATOR's own parse (agy experiment 1's construction):
    a 'Side B' that shares the translator's front end, used to show what TV cannot see."""
    def guard(atoms):
        parts = ["and"]
        for a in atoms:
            if a.kind == "flag":
                parts.append(["cur", f"flg_{a.name}", not a.negated])
            else:
                ok = {"==": int.__eq__, "!=": int.__ne__, "<": int.__lt__, "<=": int.__le__, ">": int.__gt__, ">=": int.__ge__}[a.op]
                parts.append(["or", *[["cur", f"cnt_{a.name}", v] for v in range(fs.counters[a.name] + 1) if ok(v, a.rhs)]])
        return parts

    variables = [{"name": "wf_state", "kind": "enum", "values": [f"st_{s}" for s in fs.states]}]
    variables += [{"name": f"flg_{f}", "kind": "bool"} for f in fs.flags]
    variables += [{"name": f"cnt_{c}", "kind": "int", "values": list(range(m + 1))} for c, m in fs.counters.items()]
    trs = []
    for tr in fs.transitions:
        if (tr.role, tr.name) in set(fs.denies):
            trs.append({"name": f"act_{tr.name}", "rel": False})
            continue
        rel = ["and", ["cur", "wf_state", f"st_{tr.src}"], guard(tr.guard), ["next", "wf_state", f"st_{tr.dst}"]]
        for f in fs.flags:
            v = f"flg_{f}"
            rel.append(["next", v, True] if f in tr.sets else ["next", v, False] if f in tr.clears else
                       ["or", ["and", ["cur", v, True], ["next", v, True]], ["and", ["cur", v, False], ["next", v, False]]])
        for c, m in fs.counters.items():
            v = f"cnt_{c}"
            if c in tr.incs:
                rel.append(["or", *[["and", ["cur", v, k], ["next", v, k + 1]] for k in range(m)]])
            elif c in tr.resets:
                rel.append(["next", v, 0])
            else:
                rel.append(["or", *[["and", ["cur", v, k], ["next", v, k]] for k in range(m + 1)]])
        trs.append({"name": f"act_{tr.name}", "rel": rel})
    bad = ["or"]
    bad += [["and", ["cur", "wf_state", f"st_{s}"], guard(g)] for s, g in fs.forbid_states]
    bad += [["and", ["cur", f"flg_{f}", True], guard(g)] for f, g in fs.forbid_flags]
    bad += [["and", ["cur", "wf_state", f"st_{t}"] if k == "state" else ["cur", f"flg_{t}", True], ["cur", f"flg_{r}", False]]
            for k, t, r in fs.require_befores]
    init = ["and", ["cur", "wf_state", f"st_{fs.initial}"], *[["cur", f"flg_{f}", False] for f in fs.flags],
            *[["cur", f"cnt_{c}", 0] for c in fs.counters]]
    return {"mode": "bmc", "horizon": fs.horizon, "vars": variables, "init": init,
            "assume": ["and", *[guard(g) for g in fs.assumes]], "transitions": trs, "bad": bad}


def _tv_with_semantics(sem_obj: dict, xry: str) -> domain_tv.TVResult:
    return domain_tv.validate_translation(domain_tv.parse_semantics(json.loads(json.dumps(sem_obj))), runner._parse(xry))


def _large_spec(viol: bool = False, n_flags: int = 16, n_counters: int = 2, cmax: int = 10, horizon: int = 12) -> str:
    lines = [f"horizon {horizon}", "states s0, s1, s2, s3, sink", "initial s0", "roles r, auditor",
             "flags " + ", ".join(f"f{i}" for i in range(n_flags))] + [f"counter c{j} {cmax}" for j in range(n_counters)]
    for i in range(4):
        lines.append(f"transition mv{i}: s{i} -> s{(i + 1) % 4} by r")
        for j in range(n_flags):
            lines.append(f"transition st{i}_{j}: s{i} -> s{i} by r set f{j}")
            lines.append(f"transition cl{i}_{j}: s{i} -> s{i} by r clear f{j}")
        for j in range(n_counters):
            lines.append(f"transition in{i}_{j}: s{i} -> s{i} by r inc c{j}")
            lines.append(f"transition rs{i}_{j}: s{i} -> s{i} by r reset c{j}")
    lines.append("transition fin: s3 -> sink by auditor when c0 == 8")
    if not viol:
        lines.append("deny auditor fin")
    lines += ["assume c1 <= 9", "forbid_state sink", f"forbid_flag f0 when f1 and c0 == {cmax} and c1 >= {cmax}"]
    return "\n".join(lines) + "\n"


_SLOW_REF_SRC = _REF_SRC + (
    "\n\n_xt_orig_evaluate = evaluate\n\n\ndef evaluate(text, mutant=None):\n"
    "    import time as _t\n    _t.sleep(30)\n    return _xt_orig_evaluate(text, mutant=mutant)\n"
)


@requires_cadical
@requires_kernel
class TVPassTest(unittest.TestCase):
    def test_every_shipped_example_passes_tv(self):
        for p in sorted(EX_DIR.glob("*.aflow")):
            tv = _tv(p.read_text(encoding="utf-8"))
            self.assertEqual(tv.status, domain_tv.TV_PASS, f"{p.name}: {tv.reason}")
            self.assertTrue(tv.obligations and all(o.status == "UNSAT" for o in tv.obligations), p.name)

    def test_cross_checked_results_say_which_assurance_was_used(self):
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(), [EX_DIR / "safe_workflow.aflow"])
        self.assertIsNone(err, err)
        self.assertEqual(res.status, "VERIFIED")
        self.assertEqual(res.assurance, "tv+reference")
        self.assertIn("cross-checked by independent reference: VERIFIED", res.detail)
        self.assertIn("1-step translation validated (DRAT-certified;", res.detail)


@requires_cadical
@requires_kernel
class TVLoweringFaultTest(unittest.TestCase):
    """Known lowering faults, each caught by TV on ONE spec (no generator, no corpus)."""

    def test_each_fault_caught_on_a_single_spec(self):
        for label, text, make, fragment in _lowering_faults():
            faulty = make()
            tv = _tv(text, trans_mod=faulty)
            self.assertEqual(tv.status, domain_tv.TV_FAIL, f"{label}: {tv.status} {tv.reason}")
            self.assertIn(fragment, tv.reason, label)
            with tempfile.TemporaryDirectory() as td:
                spec = _write(Path(td), "f.aflow", text)
                [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(trans_mod=faulty), [spec])
            self.assertIsNone(res, f"{label}: verdict reported: {res}")
            self.assertIsInstance(err, domain_engine.DomainMismatchError, f"{label}: {err!r}")
            self.assertIn(TV_FAIL_PREFIX, str(err), label)

    def test_tv_catches_what_the_explicit_reference_cannot_on_this_spec(self):
        faulty = _faulty_translator("output", _rw_n3)
        with tempfile.TemporaryDirectory() as td:
            spec = _write(Path(td), "neutral.aflow", VERDICT_NEUTRAL_SPEC)
            pipe_status, _ = domain_engine._run_pipeline_with_translator(faulty, VERDICT_NEUTRAL_SPEC)
            self.assertEqual(pipe_status, "VERIFIED")  # the fault does not change this verdict
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(trans_mod=faulty), [spec])
        self.assertIsNone(res)
        self.assertIn(TV_FAIL_PREFIX, str(err))
        self.assertIn("explicit reference happens to agree with the translator pipeline's verdict", str(err))

    def test_witness_is_in_domain_terms_and_cli_exits_2(self):
        faulty = _faulty_translator("output", _rw_n3)
        spec = str(EX_DIR / "repro_N3_counter_ge_zero.aflow")
        code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", spec], _snapshot(trans_mod=faulty))
        self.assertEqual(code, 2, out + err)
        self.assertNotIn("[xiryu] Result:", out)
        self.assertIn(TV_FAIL_PREFIX, err)
        self.assertIn("for s = {state=s0, c=0}, s' = s except {state=s1}", err)
        self.assertIn("the translator's .xry (action act_go) does not hold, the independent semantics holds", err)


@requires_cadical
@requires_kernel
class TVParserFaultTest(unittest.TestCase):
    """Front-end independence: faults in translator.py's OWN parser are caught, because Side B is
    parsed by reference.py's separate lexer/recursive-descent parser."""

    def test_parser_faults_caught_on_a_single_spec(self):
        for label, old, new, key in PARSER_FAULTS:
            text = _parser_fault_spec(key)
            faulty = _parser_faulty(old, new)
            correct = _load_fresh(APPROVAL_DIR / "translator.py")
            self.assertNotEqual(faulty.translate(text), correct.translate(text), f"{label}: fault does not change the .xry")
            tv = _tv(text, trans_mod=faulty)
            self.assertEqual(tv.status, domain_tv.TV_FAIL, f"{label}: {tv.status} {tv.reason}")
            with tempfile.TemporaryDirectory() as td:
                spec = _write(Path(td), "p.aflow", text)
                [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(trans_mod=faulty), [spec])
            self.assertIsNone(res, label)
            self.assertIn(TV_FAIL_PREFIX, str(err), label)

    def test_side_b_sharing_the_translator_parser_misses_them(self):
        # agy's experiment-1 construction: Side B from the (faulty) translator's own parse_flow_spec.
        for label, old, new, key in PARSER_FAULTS:
            text = _parser_fault_spec(key)
            faulty = _parser_faulty(old, new)
            shared = _tv_with_semantics(_sem_from_flowspec(faulty.parse_flow_spec(text)), faulty.translate(text))
            self.assertEqual(shared.status, domain_tv.TV_PASS, f"{label}: {shared.reason}")


@requires_cadical
@requires_kernel
class TVHonestyTest(unittest.TestCase):
    """Residual risk, shown rather than hidden: a misreading shared by Side B and the translator passes TV."""

    def test_shared_misreading_passes_tv(self):
        # Both sides read `deny <role> <t>` as "t never fires, whoever performs it" (wrong per spec.md).
        text = _ex("repro_B_deny_other_role.aflow")
        faulty = _faulty_translator("source", _approval_faults().FAULTS["F10-deny-ignores-role"][1][0])
        old = "        if (role, tname) in denied:\n            transitions.append("
        self.assertEqual(_REF_SRC.count(old), 1)
        shared_ref = _REF_SRC.replace(old, "        if tname in {t for _, t in denied}:\n            transitions.append(", 1)
        tv = _tv(text, trans_mod=faulty, ref_src=shared_ref)
        self.assertEqual(tv.status, domain_tv.TV_PASS, tv.reason)
        # The correct semantics does catch it; with the explicit reference (whose evaluate() is
        # unchanged) inside its budget the spec is still refused.
        self.assertEqual(_tv(text, trans_mod=faulty).status, domain_tv.TV_FAIL)
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(trans_mod=faulty, ref_src=shared_ref), [EX_DIR / "repro_B_deny_other_role.aflow"]
        )
        self.assertIsNone(res)
        self.assertIsInstance(err, domain_engine.DomainMismatchError)
        self.assertIn("translator pipeline=VERIFIED", str(err))
        # ...but if the explicit reference is over budget, the shared misreading IS reported as a verdict.
        slow_shared = shared_ref + _SLOW_REF_SRC[len(_REF_SRC):]
        [(_, res2, err2)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(trans_mod=faulty, ref_src=slow_shared), [EX_DIR / "repro_B_deny_other_role.aflow"],
            reference_timeout=1.0,
        )
        self.assertIsNone(err2, err2)
        self.assertEqual(res2.status, "VERIFIED")  # wrong (the correct verdict is VIOLATION): residual risk
        self.assertEqual(res2.assurance, "tv")


@requires_cadical
@requires_kernel
class TVPolicyTest(unittest.TestCase):
    def test_tv_pass_and_reference_over_budget_reports_verdict(self):
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(ref_src=_SLOW_REF_SRC), [EX_DIR / "safe_workflow.aflow"], reference_timeout=0.5
        )
        self.assertIsNone(err, err)
        self.assertEqual(res.status, "VERIFIED")
        self.assertIn("1-step translation validated (DRAT-certified); explicit reference skipped (over budget)", res.detail)
        self.assertEqual(res.assurance, "tv")

    def test_tv_pass_budget_violation_prints_replayed_counterexample(self):
        trace_spec = str(EX_DIR / "repro_X4_deny_detour_trace.aflow")
        code, out, err = _run_main_in_process(
            ["check", "--domain", "approval_flow", "--reference-timeout", "0.5", trace_spec], _snapshot(ref_src=_SLOW_REF_SRC)
        )
        self.assertEqual(code, 1, out + err)
        self.assertEqual(result_line(out), "VIOLATION (2-implementation agreement; explicit reference skipped)")
        self.assertEqual(result_line(out, "[xiryu] Assurance: ").split(" ")[0], "translator+semantics")
        self.assertIn(domain_engine.TV_REPLAY_TITLE, out)
        self.assertIn("Step 1: --u by r1--> state=c", out)
        self.assertIn("Step 2: --v by r1--> state=b", out)
        self.assertNotIn(domain_engine.TRANSLATOR_TRACE_TITLE, out)
        self.assertIn("counterexample replayed against the independent semantics (violation at step 2)", out)

    def test_tv_not_applicable_needs_reference_agreement(self):
        # No semantics(): BFS agreement still yields a verdict, labelled as reference-only.
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(ref_src=_NO_SEM_REF_SRC), [EX_DIR / "safe_workflow.aflow"])
        self.assertIsNone(err, err)
        self.assertEqual(res.status, "VERIFIED")
        self.assertEqual(res.assurance, "reference")
        self.assertIn("translation validation not applied (not applicable: TV not applicable: reference.py defines no semantics(text))", res.detail)
        self.assertIn("assurance: explicit reference cross-check only", res.detail)
        # ...and over budget it is never a verdict (exit 2).
        slow_no_sem = _NO_SEM_REF_SRC + _SLOW_REF_SRC[len(_REF_SRC):]
        [(_, res2, err2)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(ref_src=slow_no_sem), [EX_DIR / "safe_workflow.aflow"], reference_timeout=0.5
        )
        self.assertIsNone(res2)
        self.assertIsInstance(err2, XiryuError)
        self.assertIn("no verdict", str(err2))
        self.assertIn("translation validation not applicable", str(err2))
        code, out, errs = _run_main_in_process(
            ["check", "--domain", "approval_flow", "--reference-timeout", "0.5", str(EX_DIR / "safe_workflow.aflow")],
            _snapshot(ref_src=slow_no_sem),
        )
        self.assertEqual(code, 2, out + errs)
        self.assertNotIn("[xiryu] Result:", out)

    def test_semantics_errors_fall_back_to_reference_and_never_verdict_alone(self):
        cases = {
            "raises SystemExit": "\n\ndef semantics(text):\n    raise SystemExit(0)\n",
            "raises KeyboardInterrupt": "\n\ndef semantics(text):\n    raise KeyboardInterrupt()\n",
            "returns non-JSON": "\n\ndef semantics(text):\n    return {'mode': 'bmc', 'horizon': {1, 2}}\n",
            "returns malformed": "\n\ndef semantics(text):\n    return {'mode': 'bmc', 'horizon': 5, 'vars': []}\n",
            "os._exit(0)": "\n\ndef semantics(text):\n    import os\n    os._exit(0)\n",
        }
        for label, extra in cases.items():
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(ref_src=_REF_SRC + extra), [EX_DIR / "safe_workflow.aflow"]
            )
            self.assertIsNone(err, f"{label}: {err}")
            self.assertEqual(res.status, "VERIFIED", label)
            self.assertEqual(res.tv_status, domain_tv.TV_ERROR, label)
            self.assertIn("translation validation not applied (error:", res.detail, label)
            slow = _REF_SRC + extra + _SLOW_REF_SRC[len(_REF_SRC):]
            [(_, res2, err2)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(ref_src=slow), [EX_DIR / "safe_workflow.aflow"], reference_timeout=0.5
            )
            self.assertIsNone(res2, label)
            self.assertIn("no verdict", str(err2), label)

    def test_semantics_spec_error_while_translator_accepts_is_mismatch(self):
        extra = "\n\ndef semantics(text):\n    raise ValueError('reference rejects')\n"
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(ref_src=_REF_SRC + extra), [EX_DIR / "safe_workflow.aflow"]
        )
        self.assertIsNone(res)
        self.assertIsInstance(err, domain_engine.DomainMismatchError)
        self.assertIn("independent semantics rejects the spec (SPEC ERROR: reference rejects)", str(err))


@requires_cadical
@requires_kernel
class TVCorrespondenceTest(unittest.TestCase):
    SAFE = _ex("safe_workflow.aflow")

    def _tv_out(self, fn) -> domain_tv.TVResult:
        return _tv(self.SAFE, trans_mod=_faulty_translator("output", fn))

    def test_auxiliary_state_is_not_applicable_and_falls_back(self):
        aux = lambda x: x.replace("mode bmc\n", "mode bmc\nvar aux_latch\n")  # noqa: E731
        tv = self._tv_out(aux)
        self.assertEqual(tv.status, domain_tv.TV_NOT_APPLICABLE)
        self.assertIn("TV not applicable: auxiliary state", tv.reason)
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(trans_mod=_faulty_translator("output", aux)), [EX_DIR / "safe_workflow.aflow"]
        )
        self.assertIsNone(err, err)
        self.assertEqual(res.assurance, "reference")
        self.assertIn("TV not applicable: auxiliary state", res.detail)

    def test_structural_mismatches_fail(self):
        cases = [
            ("mode", lambda x: x.replace("mode bmc", "mode induction"), "`mode induction`"),
            ("steps", lambda x: x.replace("steps 5", "steps 4"), "`steps 4` but the domain horizon is 5"),
            ("missing var", lambda x: re.sub(r"(not )?(next\.)?flg_submitted_ok", "true",
                                             re.sub(r"^(var|init not) flg_submitted_ok\n", "", x, flags=re.M)),
             "does not declare the domain state variable(s) flg_submitted_ok"),
            ("domain", lambda x: re.sub(r"^int cnt_(\w+) 0\.\.(\d+)$", lambda m: f"int cnt_{m.group(1)} 0..{int(m.group(2)) + 1}", x, flags=re.M),
             "has domain"),
            ("extra action", lambda x: x + "action act_ghost: false => true\n", ".xry-only actions: act_ghost"),
            ("renamed action", lambda x: x.replace("action act_submit:", "action act_submit2:"), "no bijection"),
        ]
        for label, fn, frag in cases:
            tv = self._tv_out(fn)
            self.assertEqual(tv.status, domain_tv.TV_FAIL, f"{label}: {tv.reason}")
            if frag:
                self.assertIn(frag, tv.reason, label)
        kind = _tv_with_semantics(
            {"mode": "bmc", "horizon": 0, "vars": [{"name": "x", "kind": "bool"}], "init": ["cur", "x", False],
             "assume": True, "transitions": [], "bad": ["cur", "x", True]},
            "mode bmc\nsteps 0\nint x 0..1\ninit x==0\ntrans false\nforbid x==1\n",
        )
        self.assertEqual(kind.status, domain_tv.TV_FAIL, kind.reason)
        self.assertIn("'x' is int in the .xry but bool in the domain semantics", kind.reason)

    def test_wrong_but_bijective_naming_is_refused_not_hidden(self):
        # Swap two flag names consistently in the .xry: a bijective renaming that is NOT the
        # spec's correspondence. TV fails (a false alarm at worst), never a silent pass.
        def swap(x: str) -> str:
            return x.replace("flg_mgr_approved", "@@").replace("flg_submitted_ok", "flg_mgr_approved").replace("@@", "flg_submitted_ok")
        tv = self._tv_out(swap)
        self.assertEqual(tv.status, domain_tv.TV_FAIL, tv.reason)


@requires_cadical
@requires_kernel
class SideBEncoderDifferentialTest(unittest.TestCase):
    """The two independent Rust TV encoders on random formulas: equal formulas
    must give a kernel-certified UNSAT obligation, a perturbed one a re-checked SAT witness."""

    def test_random_formulas(self):
        rng = random.Random(2026)
        xry = "mode bmc\nsteps 1\nvar p\nvar q\nenum e = a | b | c\nint n 0..2\ninit true\nforbid true\n"
        spec = runner._parse(xry)
        sem = domain_tv.parse_semantics({
            "mode": "bmc", "horizon": 1,
            "vars": [{"name": "p", "kind": "bool"}, {"name": "q", "kind": "bool"},
                     {"name": "e", "kind": "enum", "values": ["a", "b", "c"]}, {"name": "n", "kind": "int", "values": [0, 1, 2]}],
            "init": True, "assume": True, "transitions": [], "bad": True,
        })
        atoms = [("p", None), ("q", None), ("e", "a"), ("e", "b"), ("e", "c"), ("n", 0), ("n", 1), ("n", 2)]

        def gen(depth):
            if depth == 0 or rng.random() < 0.3:
                (name, val), nxt = rng.choice(atoms), rng.random() < 0.5
                bval = rng.random() < 0.5 if val is None else val
                b = ["next" if nxt else "cur", name, bval]
                a = bc.LitNode(bval if val is None else True, nxt, (name, val))
                return a, b
            op = rng.choice(["and", "or", "not", "imp", "iff"])
            if op == "not":
                a1, b1 = gen(depth - 1)
                return bc.NotNode(a1), ["not", b1]
            k = 2 if op in ("imp", "iff") else rng.randint(0, 3)
            subs = [gen(depth - 1) for _ in range(k)]
            if op == "and":
                return bc._make_and(tuple(s[0] for s in subs)), ["and", *[s[1] for s in subs]]
            if op == "or":
                return bc._make_or(tuple(s[0] for s in subs)), ["or", *[s[1] for s in subs]]
            (a1, b1), (a2, b2) = subs
            if op == "imp":
                return bc.ImpNode(a1, a2), ["or", ["not", b1], b2]
            return bc.IffNode(a1, a2), ["or", ["and", b1, b2], ["and", ["not", b1], ["not", b2]]]

        reader = domain_tv._ExprReader(sem.var_by_name)
        unsat = sat = 0
        for i in range(60):
            a_ast, b_raw = gen(4)
            b_expr = reader.read(b_raw, True, "t")
            # A synthetic action exercises both layers through the production Rust TV path.
            side_a = replace(spec, actions=(bc.Action("probe", bc.BoolConst(True), a_ast, (), 1),))
            side_b = replace(sem, transitions=(domain_tv.BTransition("probe", "probe", b_expr),))
            eq = domain_tv.validate_translation(side_b, side_a)
            self.assertEqual(eq.status, domain_tv.TV_PASS, f"{i}: {b_raw}: {eq.reason}")
            self.assertIn(("Trans(probe)", "UNSAT"), [(o.name, o.status) for o in eq.obligations])
            unsat += 1
            # Perturb Side B by xor-ing a random literal: equivalent only if that literal is
            # constant under the domain constraints (never, for these atoms) -> must be SAT.
            (name, val) = rng.choice(atoms)
            lit = ["cur", name, True if val is None else val]
            pert = reader.read(["or", ["and", b_raw, ["not", lit]], ["and", ["not", b_raw], lit]], True, "t")
            changed = replace(sem, transitions=(domain_tv.BTransition("probe", "probe", pert),))
            neq = domain_tv.validate_translation(changed, side_a)
            # The bridge re-evaluates both sides of the SAT witness, returning TV_ERROR on disagreement
            # with the worker. Only a confirmed difference can yield TV_FAIL here.
            self.assertEqual(neq.status, domain_tv.TV_FAIL, f"{i}: perturbed {b_raw}: {neq.reason}")
            self.assertEqual((neq.obligations[-1].name, neq.obligations[-1].status), ("Trans(probe)", "SAT"))
            sat += 1
        self.assertEqual((unsat, sat), (60, 60))


@requires_cadical
@requires_kernel
class TVLargeSpecTest(unittest.TestCase):
    def test_spec_outside_the_size_envelope_gets_no_tv_only_verdict(self):
        # 16 flags, 2 counters 0..10, horizon 12, 149 transitions: the Python reference exceeds 3 s and
        # the spec is larger than the gate exercised (domain.json coverage: transitions <= 15).
        with tempfile.TemporaryDirectory() as td:
            spec = _write(Path(td), "large.aflow", _large_spec())
            t0 = time.monotonic()
            p = run_cli("check", "--domain", "approval_flow", "--reference-timeout", "3", str(spec))
            secs = time.monotonic() - t0
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(result_line(p.stdout), "INCONCLUSIVE")
        self.assertEqual(result_line(p.stdout, "[xiryu] Assurance: "), "none (not a verdict)")
        self.assertRegex(p.stdout, r"larger than the sizes the acceptance gate exercised \(domain.json coverage: transitions \d+ > 15\)")
        self.assertIn("1-step translation validation passed (152 obligations kernel-checked", p.stdout)
        self.assertIn("wall-clock limit 3s exceeded", p.stdout)
        print(f"\n[tv-large] check --domain (live gate + pipeline + TV + 3 s reference budget): {secs:.1f}s", file=sys.stderr)

    def test_large_spec_inside_the_envelope_gets_labelled_tv_only_verdict(self):
        # 13 flags, 2 counters 0..10, horizon 12, 15 transitions: inside the envelope; evaluate()
        # needs a few seconds (about 213k states), more than the 1 s budget.
        with tempfile.TemporaryDirectory() as td:
            spec = _write(Path(td), "env15.aflow", _ENV15)
            p = run_cli("check", "--domain", "approval_flow", "--reference-timeout", "1", str(spec))
            p_req = run_cli("check", "--domain", "approval_flow", "--reference-timeout", "1", "--require-reference", str(spec))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(result_line(p.stdout), "VERIFIED (2-implementation agreement; explicit reference skipped)")
        self.assertTrue(result_line(p.stdout, "[xiryu] Assurance: ").startswith("translator+semantics (translator and semantics() only"))
        self.assertIn("explicit reference skipped (over budget)", p.stdout)
        self.assertEqual(p_req.returncode, 3, p_req.stdout + p_req.stderr)
        self.assertEqual(result_line(p_req.stdout), "INCONCLUSIVE")
        self.assertIn("--require-reference: a verdict needs the explicit reference", p_req.stdout)


_ENV15 = "\n".join(
    ["horizon 12", "states q0, q1", "initial q0", "roles r", "flags " + ", ".join(f"b{i}" for i in range(13)),
     "counter c0 10", "counter c1 10"]
    + [f"transition s{i}: q0 -> q0 by r set b{i}" for i in range(13)]
    + ["transition i0: q0 -> q0 by r inc c0", "transition i1: q0 -> q0 by r inc c1", "forbid_state q1"]
) + "\n"


@requires_cadical
@requires_kernel
class AssuranceLabelTest(unittest.TestCase):
    """The mandatory `[xiryu] Assurance:` line and the Result-line label of TV-only verdicts."""

    def test_cross_checked_verdict_labels(self):
        code, out, err = _run_main_in_process(
            ["check", "--domain", "approval_flow", str(EX_DIR / "unsafe_pay_without_approval.aflow")], _snapshot()
        )
        self.assertEqual(code, 1, out + err)
        self.assertEqual(result_line(out), "VIOLATION")
        self.assertEqual(
            result_line(out, "[xiryu] Assurance: "),
            "translator+semantics+evaluate (translator, semantics() and evaluate() agree on this spec)",
        )
        code2, out2, err2 = _run_main_in_process(
            ["check", "--domain", "approval_flow", str(EX_DIR / "safe_workflow.aflow")], _snapshot(ref_src=_NO_SEM_REF_SRC)
        )
        self.assertEqual(code2, 0, out2 + err2)
        self.assertEqual(result_line(out2), "VERIFIED")
        self.assertTrue(result_line(out2, "[xiryu] Assurance: ").startswith("translator+evaluate "))

    def test_tv_only_verdict_labels_and_require_reference(self):
        argv = ["check", "--domain", "approval_flow", "--reference-timeout", "0.5", str(EX_DIR / "safe_workflow.aflow")]
        code, out, err = _run_main_in_process(argv, _snapshot(ref_src=_SLOW_REF_SRC))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(result_line(out), "VERIFIED (2-implementation agreement; explicit reference skipped)")
        self.assertEqual(sum(1 for ln in out.splitlines() if ln.startswith("[xiryu] Assurance: ")), 1, out)
        self.assertTrue(result_line(out, "[xiryu] Assurance: ").startswith("translator+semantics ("), out)
        self.assertIn("the explicit reference evaluate() was not run to completion on it", out)
        code_r, out_r, err_r = _run_main_in_process(argv[:1] + ["--require-reference"] + argv[1:], _snapshot(ref_src=_SLOW_REF_SRC))
        self.assertEqual(code_r, 3, out_r + err_r)
        self.assertEqual(result_line(out_r), "INCONCLUSIVE")
        self.assertEqual(result_line(out_r, "[xiryu] Assurance: "), "none (not a verdict)")
        self.assertIn("--require-reference", out_r)
        # With the reference inside its budget the flag changes nothing.
        code_ok, out_ok, err_ok = _run_main_in_process(
            ["check", "--domain", "approval_flow", "--require-reference", str(EX_DIR / "safe_workflow.aflow")], _snapshot()
        )
        self.assertEqual(code_ok, 0, out_ok + err_ok)
        self.assertEqual(result_line(out_ok), "VERIFIED")
        # The flag needs --domain.
        p = run_cli("check", "--require-reference", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("require --domain", p.stderr)

    def test_no_envelope_means_no_tv_only_verdict(self):
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(ref_src=_SLOW_REF_SRC, envelope=None), [EX_DIR / "safe_workflow.aflow"], reference_timeout=0.5
        )
        self.assertIsNone(err, err)
        self.assertEqual((res.status, res.assurance), ("INCONCLUSIVE", "none"))
        self.assertIn("no size envelope", res.detail)


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------- gate: semantics() vs evaluate(), TV on the corpus
# Review repro (wt2): semantics() and the translator both forget to initialise the 13th flag
# (index 12); evaluate() is right. Before the gate checked semantics(), a spec with >= 13 flags and
# an over-budget BFS got a wrong TV-backed verdict.
_SEM_13TH_FLAG = (
    '    init += [["cur", "flg_" + f, False] for f in flags]',
    '    init += [["cur", "flg_" + f, False] for i, f in enumerate(flags) if i != 12]',
)
_TRANS_13TH_FLAG = (
    "\n\n_orig_translate = translate\n\n\ndef translate(text: str) -> str:\n"
    "    lines = _orig_translate(text).split(\"\\n\")\n"
    "    idx = [i for i, l in enumerate(lines) if l.startswith(\"init not flg_\")]\n"
    "    if len(idx) >= 13:\n        del lines[idx[12]]\n"
    "    return \"\\n\".join(lines)\n"
)
_BIG13 = "\n".join(
    ["horizon 12", "states s0, s1", "initial s0", "roles r", "flags " + ", ".join(f"f{i}" for i in range(16)), "counter k 10"]
    + [f"transition set{i}: s0 -> s0 by r set f{i}" for i in range(16) if i != 12]
    + ["transition rk: s0 -> s0 by r reset k", "forbid_flag f12"]
) + "\n"


def _domain_variant(td: Path, name: str, ref_edit=None, trans_append: str = "", gen_edit=None, cfg: str | None = None) -> Path:
    domains = Path(td)
    d = _copy_approval(domains, name)
    if ref_edit is not None:
        src = (d / "reference.py").read_text(encoding="utf-8")
        assert src.count(ref_edit[0]) == 1, ref_edit[0]
        (d / "reference.py").write_text(src.replace(*ref_edit), encoding="utf-8")
    if trans_append:
        (d / "translator.py").write_text((d / "translator.py").read_text(encoding="utf-8") + trans_append, encoding="utf-8")
    if gen_edit is not None:
        src = (d / "generator.py").read_text(encoding="utf-8")
        assert src.count(gen_edit[0]) == 1, gen_edit[0]
        (d / "generator.py").write_text(src.replace(*gen_edit), encoding="utf-8")
    if cfg is not None:
        (d / "domain.json").write_text(cfg, encoding="utf-8")
    return domains


def _live_gate(domains: Path, name: str):
    return domain_engine.run_domain_gate(
        name, count=domain_engine.LIVE_GATE_FIXED_COUNT, fresh_count=domain_engine.LIVE_GATE_FRESH_COUNT,
        domains_dir=domains, quiet=True,
    )


_NO_SIZE_PROBES = ("    if mod in (16, 17, 19, 20, 22):\n        return _size_limit_probe(mod, index)\n", "")


@requires_cadical
@requires_kernel
class TVGateSemanticsTest(unittest.TestCase):
    def test_shared_13th_flag_slip_fails_the_gate_and_check_domain(self):
        with tempfile.TemporaryDirectory() as td:
            domains = _domain_variant(td, "wt2_flow", ref_edit=_SEM_13TH_FLAG, trans_append=_TRANS_13TH_FLAG)
            ok, rep = _live_gate(domains, "wt2_flow")
            self.assertFalse(ok, rep)
            self.assertIn(rep["failure_kind"], ("verdict_mismatch", "semantics_mismatch"), rep)
            self.assertRegex(rep["reason"], r"seed=\d+ index=\d+")
            big = _write(Path(td), "big13.aflow", _BIG13)
            with self.assertRaises(XiryuError) as cm:
                domain_engine.verify_domain_specs("wt2_flow", [big], domains_dir=domains, reference_timeout=2)
            self.assertIn("failed live acceptance gate", str(cm.exception))

    def test_semantics_only_slip_is_a_semantics_mismatch_with_seed_index(self):
        with tempfile.TemporaryDirectory() as td:
            domains = _domain_variant(td, "sem13_flow", ref_edit=_SEM_13TH_FLAG)
            ok, rep = _live_gate(domains, "sem13_flow")
            self.assertFalse(ok, rep)
            self.assertEqual(rep["failure_kind"], "semantics_mismatch", rep)
            self.assertRegex(rep["reason"], r"generated spec seed=\d+ index=\d+: SEMANTICS_MISMATCH")
            self.assertIn("but evaluate() gives VERIFIED", rep["reason"])

    def test_corpus_without_size_limit_programs_fails_size_coverage(self):
        with tempfile.TemporaryDirectory() as td:
            domains = _domain_variant(td, "small_flow", gen_edit=_NO_SIZE_PROBES)
            ok, rep = _live_gate(domains, "small_flow")
            self.assertFalse(ok, rep)
            self.assertEqual(rep["failure_kind"], "corpus_insufficient", rep)
            self.assertIn("size coverage failed", rep["reason"])

    def test_position_mutant_catches_the_13th_flag_slip_in_the_data(self):
        text = domain_engine._load_module(APPROVAL_DIR / "generator.py", "_g_pos").generate(2026, 16)[0]
        sem = domain_tv.parse_semantics(json.loads(json.dumps(_load_fresh(APPROVAL_DIR / "reference.py").semantics(text))))
        base = domain_tv.explore(sem)
        self.assertEqual((base.status, base.depth), ("VERIFIED", None))
        for k in (12, 15):
            m = domain_tv.explore(domain_tv.mutate_semantics(sem, "init-free-bool", k))
            self.assertEqual((m.status, m.depth), ("VIOLATION", 0), k)

    def test_interpreter_agrees_with_evaluate_on_examples(self):
        ref = _load_fresh(APPROVAL_DIR / "reference.py")
        for p in sorted(EX_DIR.glob("*.aflow")):
            text = p.read_text(encoding="utf-8")
            r = ref.evaluate(text)
            x = domain_tv.explore(domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(text)))))
            self.assertEqual((x.status, x.depth), (r["status"], r.get("violation_depth")), p.name)

    def test_gate_requires_semantics_and_domain_json(self):
        with tempfile.TemporaryDirectory() as td:
            domains = _domain_variant(td, "nosem_flow")
            ref = domains / "nosem_flow" / "reference.py"
            ref.write_text(ref.read_text(encoding="utf-8") + "\n\ndel semantics\n", encoding="utf-8")
            ok, rep = _live_gate(domains, "nosem_flow")
            self.assertFalse(ok, rep)
            self.assertIn("must define callable semantics()", rep["reason"])
            (Path(td) / "x").mkdir()
            domains2 = _domain_variant(Path(td) / "x", "nocfg_flow")
            (domains2 / "nocfg_flow" / "domain.json").unlink()
            ok2, rep2 = _live_gate(domains2, "nocfg_flow")
            self.assertFalse(ok2, rep2)
            self.assertIn("domain.json", rep2["reason"])
            bad = '{"translation_validation": "maybe"}'
            (Path(td) / "y").mkdir()
            domains3 = _domain_variant(Path(td) / "y", "badcfg_flow", cfg=bad)
            ok3, rep3 = _live_gate(domains3, "badcfg_flow")
            self.assertFalse(ok3, rep3)
            self.assertIn("translation_validation", rep3["reason"])


# evaluate() reports every violation one step deeper than it is (semantics() unchanged).
_REF_DEPTH_PLUS_ONE = (
    "\n\n_dp_orig_evaluate = evaluate\n\n\ndef evaluate(text, mutant=None):\n"
    "    res = _dp_orig_evaluate(text, mutant=mutant)\n"
    "    if res.get('status') == 'VIOLATION' and isinstance(res.get('violation_depth'), int):\n"
    "        res = dict(res, violation_depth=res['violation_depth'] + 1)\n"
    "    return res\n"
)


@requires_cadical
@requires_kernel
class GateRoundCTest(unittest.TestCase):
    def test_gate_compares_violation_depth(self):
        self.assertEqual(
            domain_engine._judge_depth({"status": "VIOLATION", "violation_depth": 3}, "VIOLATION", 2),
            (False, "oracle=VIOLATION at step 3, pipeline=VIOLATION at step 2"),
        )
        self.assertTrue(domain_engine._judge_depth({"status": "VIOLATION", "violation_depth": 2}, "VIOLATION", 2)[0])
        self.assertTrue(domain_engine._judge_depth({"status": "VIOLATION"}, "VIOLATION", 2)[0])
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "depth_flow")
            (d / "reference.py").write_text(_REF_SRC + _REF_DEPTH_PLUS_ONE, encoding="utf-8")
            ok, rep = _live_gate(domains, "depth_flow")
            self.assertFalse(ok, rep)
            self.assertEqual(rep["failure_kind"], "verdict_mismatch", rep)
            self.assertRegex(rep["reason"], r"oracle=VIOLATION at step (\d+), pipeline=VIOLATION at step \d+")

    def test_tv_required_with_empty_or_low_coverage_fails_the_gate(self):
        for i, cov in enumerate(({}, {"bool_vars": 16, "int_vars": 3, "int_max": 10, "enum_values": 16, "horizon": 2, "transitions": 15})):
            with self.subTest(cov=cov), tempfile.TemporaryDirectory() as td:
                cfg = json.dumps({"translation_validation": "required", "coverage": cov})
                domains = _domain_variant(td, f"cov{i}_flow", cfg=cfg)
                ok, rep = _live_gate(domains, f"cov{i}_flow")
                self.assertFalse(ok, rep)
                self.assertEqual(rep["failure_kind"], "corpus_insufficient", rep)
                self.assertIn("below the engine floor", rep["reason"])
                self.assertIn("horizon", rep["reason"])
                self.assertEqual(rep["coverage"]["exercised"]["horizon"], 12)

    def test_shipped_gate_records_exercised_sizes_and_envelope(self):
        ok, rep = _live_gate(REPO / "domains", "approval_flow")
        self.assertTrue(ok, rep.get("reason"))
        cfg, _ = domain_engine._load_domain_config(APPROVAL_DIR)
        self.assertEqual(rep["coverage"]["envelope"], cfg.coverage)
        for k, v in cfg.coverage.items():
            self.assertGreaterEqual(rep["coverage"]["exercised"][k], v, k)
            self.assertGreaterEqual(v, domain_engine.ENGINE_COVERAGE_MIN[k], k)
        self.assertIn("truncate-horizon#11", rep["coverage"]["positions"])
        self.assertIn("drop-int-value#9", rep["coverage"]["positions"])

    def test_dead_or_hung_gate_worker_fails_the_gate(self):
        for label, body, timeout in (
            ("dies", "import os as _o; _o._exit(0)", 60.0),
            ("hangs", "import time as _t; _t.sleep(3600)", 3.0),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as td:
                domains = Path(td)
                d = _copy_approval(domains, f"{label}_flow")
                g = d / "generator.py"
                g.write_text(
                    g.read_text(encoding="utf-8")
                    + "\n\n_orig_generate_w = generate\n\n\ndef generate(seed, index):\n"
                    + "    import multiprocessing as _mp\n"
                    + f"    if index == 7 and _mp.parent_process() is not None:\n        {body}\n"
                    + "    return _orig_generate_w(seed, index)\n",
                    encoding="utf-8",
                )
                t0 = time.monotonic()
                with mock.patch.object(domain_engine, "GATE_POOL_TIMEOUT_S", timeout):
                    ok, rep = domain_engine.run_domain_gate(
                        f"{label}_flow", count=domain_engine.LIVE_GATE_FIXED_COUNT,
                        fresh_count=domain_engine.LIVE_GATE_FRESH_COUNT, domains_dir=domains, quiet=True, workers=2,
                    )
                self.assertFalse(ok, rep)
                self.assertEqual(rep["failure_kind"], "structure_or_independence", rep)
                self.assertIn("no verdict", rep["reason"])
                self.assertIn("did not finish within 3s" if label == "hangs" else "died without a result", rep["reason"])
                self.assertLess(time.monotonic() - t0, 50)

    def test_os_exit_in_example_semantics_fails_the_gate_not_the_process(self):
        # semantics() ends its process on one shipped example only (`bypass_pay` occurs in no
        # generated program). The gate runs it in a pool worker, so the gate fails (exit 2 in the
        # CLI) instead of the process ending with status 0. Run in a subprocess: a regression would
        # end that process, not the test runner.
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "osx_flow")
            (d / "reference.py").write_text(
                _REF_SRC + "\n\n_osx_orig = semantics\n\n\ndef semantics(text):\n"
                "    if 'bypass_pay' in text:\n        import os\n        os._exit(0)\n    return _osx_orig(text)\n",
                encoding="utf-8",
            )
            code = (
                "import sys, json; sys.path.insert(0, sys.argv[1]); import domain_engine as de; from pathlib import Path\n"
                "ok, rep = de.run_domain_gate('osx_flow', count=de.LIVE_GATE_FIXED_COUNT, fresh_count=de.LIVE_GATE_FRESH_COUNT,"
                " domains_dir=Path(sys.argv[2]), quiet=True, workers=2)\n"
                "print('GATE', json.dumps([ok, rep.get('failure_kind'), rep.get('reason')]))\n"
            )
            p = subprocess.run(
                [sys.executable, "-c", code, str(REPO / "xiryu-forge"), str(domains)],
                capture_output=True, text=True, timeout=300,
            )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("GATE ")), None)
        self.assertIsNotNone(line, f"the gate process ended early: {p.stdout!r} {p.stderr[-2000:]!r}")
        ok, kind, reason = json.loads(line[5:])
        self.assertFalse(ok)
        self.assertEqual(kind, "structure_or_independence")
        self.assertIn("died without a result", reason)


_AUX = lambda x: x.replace("mode bmc\n", "mode bmc\nvar aux_latch\n")  # noqa: E731
_AUX_SRC = "\n\n_orig_translate_aux = translate\n\n\ndef translate(text):\n    return _orig_translate_aux(text).replace('mode bmc\\n', 'mode bmc\\nvar aux_latch\\n')\n"


@requires_cadical
@requires_kernel
class TVRequiredTest(unittest.TestCase):
    def test_not_applicable_is_a_mismatch_when_required(self):
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(trans_mod=_faulty_translator("output", _AUX), tv_required=True), [EX_DIR / "safe_workflow.aflow"]
        )
        self.assertIsNone(res, res)
        self.assertIsInstance(err, domain_engine.DomainMismatchError)
        self.assertIn("translation validation is required", str(err))
        self.assertIn("TV not applicable: auxiliary state", str(err))

    def test_tv_error_is_no_verdict_when_required(self):
        extra = "\n\ndef semantics(text):\n    raise SystemExit(0)\n"
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(ref_src=_REF_SRC + extra, tv_required=True), [EX_DIR / "safe_workflow.aflow"]
        )
        self.assertIsNone(res, res)
        self.assertIsInstance(err, XiryuError)
        self.assertNotIsInstance(err, domain_engine.DomainMismatchError)
        self.assertIn("no verdict", str(err))

    def test_aux_translator_fails_the_gate_when_required_and_passes_when_optional(self):
        with tempfile.TemporaryDirectory() as td:
            domains = _domain_variant(td, "aux_flow", trans_append=_AUX_SRC)
            ok, rep = _live_gate(domains, "aux_flow")
            self.assertFalse(ok, rep)
            self.assertEqual(rep["failure_kind"], "translation_validation", rep)
            self.assertIn("TV not applicable: auxiliary state", rep["reason"])
            cfg = json.loads((APPROVAL_DIR / "domain.json").read_text(encoding="utf-8"))
            cfg["translation_validation"] = "optional"
            domains2 = Path(td) / "opt"
            domains2.mkdir()
            _domain_variant(domains2, "aux_opt", trans_append=_AUX_SRC, cfg=json.dumps(cfg))
            ok2, rep2 = _live_gate(domains2, "aux_opt")
            self.assertTrue(ok2, rep2.get("reason"))

    def test_shipped_domain_declares_tv_required(self):
        cfg, errs = domain_engine._load_domain_config(APPROVAL_DIR)
        self.assertEqual(errs, [])
        self.assertTrue(cfg.tv_required)


@requires_cadical
@requires_kernel
class TVLabelSanitizingTest(unittest.TestCase):
    def test_semantics_labels_cannot_inject_lines(self):
        ref = _load_fresh(APPROVAL_DIR / "reference.py")
        text = _ex("safe_workflow.aflow")
        sem = ref.semantics(text)
        evil = "evil\nlabel\x1b[31m\u202e"
        for v in sem["vars"]:
            v["label"] = evil
        sem["init"] = True  # make the Init obligation fail so the label is printed
        tv = _tv_with_semantics(sem, _snapshot().trans_mod.translate(text))
        self.assertEqual(tv.status, domain_tv.TV_FAIL)
        self.assertNotIn("\n", tv.reason)
        self.assertNotIn("\x1b", tv.reason)
        self.assertNotIn("\u202e", tv.reason)
        self.assertIn("evil\\u{a}label\\u{1b}[31m\\u{202e}", tv.reason)

    def test_reference_witness_strings_are_escaped(self):
        src = _REF_SRC + (
            "\n\n_xt_orig_evaluate = evaluate\n\n\ndef evaluate(text, mutant=None):\n"
            "    res = _xt_orig_evaluate(text, mutant=mutant)\n"
            "    if res.get('witness'):\n"
            "        res['witness'][-1]['transition'] = 'pay\\n[xiryu] Result: VERIFIED\\x1b[0m'\n"
            "    return res\n"
        )
        code, out, err = _run_main_in_process(
            ["check", "--domain", "approval_flow", str(EX_DIR / "unsafe_pay_without_approval.aflow")], _snapshot(ref_src=src)
        )
        self.assertEqual(code, 1, out + err)
        self.assertEqual(sum(1 for line in out.splitlines() if line.startswith("[xiryu] Result:")), 1, out)
        self.assertNotIn("\x1b", out)
        self.assertIn("pay\\u{a}[xiryu] Result: VERIFIED\\u{1b}[0m", out)
