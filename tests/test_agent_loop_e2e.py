"""Issue #43: the agent self-correction loop of skills/xiryu/SKILL.md, scripted end to end on `--json` only.

A deterministic stand-in for an agent (no LLM) runs `check --json` -> reads the counterexample ->
replays it on the implementation -> `trace check --json` -> fixes the spec and the implementation ->
re-runs `check --json` until VERIFIED, then checks the fix with `trace check`. Every decision comes
from JSON fields of the output contract (`xiryu-check/v1`: status, exit_code, violated[].id / expr,
trace.initial / changes, scope, unmodeled, hint; `xiryu-trace-check/v1`: status, exit_code,
reason_code, violated_properties[].id), so dropping or renaming one breaks the loop (#31 / #36).

The model: an order is submitted, approved, paid and refunded. The spec and the implementation share
two bugs (`pay` does not need an approval, `refund` does not need a payment); each `forbid` has the
form `X and not Y`, so the mechanical fix for the action that made X true is to require Y.
Fault injection: a report without `violated`, a lossy counterexample trace, and a fix applied to the
spec only are each caught.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, REPO, requires_cadical, requires_kernel

_EXE = ".exe" if sys.platform == "win32" else ""
VARS = ("submitted", "approved", "paid", "refunded")
SPEC = """mode bmc
steps 4
var submitted
var approved
var paid
var refunded
init not submitted and not approved and not paid and not refunded
#: id: R_PAY_NEEDS_APPROVAL
#: label: "an order is never paid before it is approved"
#: ref: REQ-1
forbid paid and not approved
#: id: R_REFUND_NEEDS_PAYMENT
#: label: "only a paid order can be refunded"
#: ref: REQ-2
forbid refunded and not paid
"""
# action -> (guard literals, variable it sets). The same guards are written into the spec.
ACTIONS = {
    "submit": (["not submitted"], "submitted"),
    "approve": (["submitted", "not approved"], "approved"),
    "pay": (["submitted", "not paid"], "paid"),
    "refund": (["submitted", "not refunded"], "refunded"),
}
HAPPY_PATH = ["submit", "approve", "pay", "refund"]
MAX_FIXES_PER_PROPERTY = 3  # SKILL.md step 6


class LoopError(AssertionError):
    """The scripted agent cannot decide its next step from the JSON it got."""


def spec_text(guards: dict[str, list[str]]) -> str:
    lines = [SPEC]
    for name, (_, sets) in ACTIONS.items():
        frame = " and ".join(f"next.{v} == {v}" for v in VARS if v != sets)
        lines.append(f"action {name}: {' and '.join(guards[name])} => next.{sets} and {frame}\n")
    return "".join(lines)


@dataclass
class Implementation:
    """The system under test: the same actions with their own guard list (patched separately)."""

    guards: dict[str, list[str]] = field(default_factory=lambda: {a: list(g) for a, (g, _) in ACTIONS.items()})

    def enabled(self, action: str, state: dict) -> bool:
        return all((not state[lit[4:]]) if lit.startswith("not ") else state[lit] for lit in self.guards[action])

    def step(self, action: str, state: dict) -> dict | None:
        if not self.enabled(action, state):
            return None
        return dict(state, **{ACTIONS[action][1]: True})

    def explain(self, states: list[dict]) -> list[str]:
        """The action of each step of `states`, found by replaying it here; LoopError if no action fits."""
        out = []
        for i, (a, b) in enumerate(zip(states, states[1:]), start=1):
            fits = [n for n in ACTIONS if self.step(n, a) == b]
            if len(fits) != 1:
                raise LoopError(f"step {i}: the implementation cannot take {a} -> {b} (candidates {fits})")
            out.append(fits[0])
        return out

    def run(self, actions: list[str]) -> list[dict]:
        """States of the run, stopping at the first refused action."""
        states = [{v: False for v in VARS}]
        for name in actions:
            nxt = self.step(name, states[-1])
            if nxt is None:
                break
            states.append(nxt)
        return states


def states_of(trace: dict) -> list[dict]:
    """Full states of a `check --json` trace (`format` `diff` applies each `changes` entry)."""
    if trace is None or trace.get("format") != "diff":
        raise LoopError(f"expected a diff-format trace, got {trace!r}")
    states = [dict(trace["initial"])]
    for ch in trace["changes"]:
        states.append(dict(states[-1], **ch))
    return states


def trace_json(states: list[dict], actions: list[str]) -> dict:
    return {"steps": [{"state": states[0]}] + [{"action": a, "state": s} for a, s in zip(actions, states[1:])]}


def mechanical_fix(prop: dict, culprit: str) -> str:
    """`X and not Y` violated after `culprit` set X: require Y in its guard."""
    m = re.fullmatch(r"(\w+) and not (\w+)", prop.get("expr") or "")
    if not m or ACTIONS[culprit][1] != m.group(1):
        raise LoopError(f"no mechanical fix for {prop.get('id')} ({prop.get('expr')!r}) after {culprit}")
    return m.group(2)


@dataclass
class Outcome:
    log: list[str]
    scope: str
    unmodeled: str
    counterexamples: list[tuple[list[dict], list[str]]]
    spec: str


class Agent:
    """Deterministic agent: every branch is taken on a JSON field. `cli` is the command prefix of `check --json`;
    `trace check` always runs on the native binary (the only one that runs it since Issue #137 P4b)."""

    def __init__(self, cli: list[str], work: Path, *, filter_check=None, patch_impl: bool = True):
        self.cli, self.work = cli, work
        self.filter_check = filter_check or (lambda doc: doc)
        self.patch_impl = patch_impl
        self.spec_guards = {a: list(g) for a, (g, _) in ACTIONS.items()}
        self.impl = Implementation()
        self.n = 0

    def _json(self, *argv: str, cli: list[str] | None = None) -> dict:
        p = subprocess.run([*(cli or self.cli), *argv], cwd=str(self.work), capture_output=True, text=True,
                           encoding="utf-8", timeout=300)
        lines = p.stdout.splitlines()
        if len(lines) != 1:
            raise LoopError(f"{argv}: --json must print exactly one line, got {p.stdout!r} {p.stderr!r}")
        doc = json.loads(lines[0])
        if doc.get("exit_code") != p.returncode:
            raise LoopError(f"{argv}: exit {p.returncode} but JSON exit_code {doc.get('exit_code')}")
        return doc

    def _write(self, name: str, text: str) -> str:
        (self.work / name).write_text(text, encoding="utf-8")
        return name

    def trace_check(self, spec: str, states: list[dict], actions: list[str]) -> dict:
        self.n += 1
        doc = self._json("trace", "check", "--json", spec, self._write(f"t{self.n}.json", json.dumps(trace_json(states, actions))),
                         cli=[str(native_xiryu())])
        if doc.get("schema") != "xiryu-trace-check/v1":
            raise LoopError(f"unexpected trace check schema {doc.get('schema')}")
        return doc

    def run(self) -> Outcome:
        log: list[str] = []
        fixes: Counter[str] = Counter()
        cexs: list[tuple[list[dict], list[str]]] = []
        for it in range(1, 2 * MAX_FIXES_PER_PROPERTY + 2):
            spec = self._write(f"spec_v{it}.xry", spec_text(self.spec_guards))
            doc = self.filter_check(self._json("check", "--json", spec))
            if doc.get("schema") != "xiryu-check/v1" or len(doc.get("results", [])) != 1:
                raise LoopError(f"unexpected check report {doc}")
            res = doc["results"][0]
            if res["status"] == "VERIFIED":
                log.append(f"check {spec}: VERIFIED")
                return Outcome(log, res["scope"], res["unmodeled"], cexs, spec)
            if res["status"] != "VIOLATION":
                raise LoopError(f"check {spec}: {res['status']} is not handled by this loop (hint: {res.get('hint')})")
            if not res.get("violated"):
                raise LoopError(f"check {spec}: VIOLATION without a `violated` property; cannot pick a fix")
            prop = res["violated"][0]
            fixes[prop["id"]] += 1
            if fixes[prop["id"]] > MAX_FIXES_PER_PROPERTY:
                raise LoopError(f"{prop['id']}: still violated after {MAX_FIXES_PER_PROPERTY} fixes; report it")
            states = states_of(res["trace"])
            actions = self.impl.explain(states)
            # The implementation can take the counterexample run; confirm it is a run of the spec
            # that violates the same property (exit 1), not an artefact of the replay (exit 5).
            tc = self.trace_check(spec, states, actions)
            got = [v["id"] for v in tc.get("violated_properties", [])]
            if tc["status"] != "PROPERTY_VIOLATED" or tc["exit_code"] != 1 or prop["id"] not in got:
                raise LoopError(f"counterexample not reproduced on the implementation: {tc['status']} {got}")
            need = mechanical_fix(prop, actions[-1])
            self.spec_guards[actions[-1]].append(need)
            if self.patch_impl:
                self.impl.guards[actions[-1]].append(need)
            cexs.append((states, actions))
            log.append(f"check {spec}: VIOLATION {prop['id']} via {' -> '.join(actions)}; require {need} in {actions[-1]}")
        raise LoopError("loop did not converge")

    def regression(self, out: Outcome) -> list[str]:
        """After VERIFIED: old counterexamples are no runs of the fixed spec (exit 5, guard false), the
        implementation refuses them, and its happy path conforms (exit 0)."""
        log = []
        for states, actions in out.counterexamples:
            tc = self.trace_check(out.spec, states, actions)
            if (tc["status"], tc["exit_code"], tc.get("reason_code")) != ("INVALID_TRACE", 5, "GUARD_FALSE"):
                raise LoopError(f"old counterexample {actions} against {out.spec}: {tc['status']} {tc.get('reason_code')}")
            replay = self.impl.run(actions)
            if len(replay) == len(states):
                raise LoopError(f"the fixed implementation still takes the counterexample run {actions}")
            log.append(f"cex {' -> '.join(actions)}: INVALID_TRACE at step {tc['invalid_step']}; implementation refuses it")
        happy = self.impl.run(HAPPY_PATH)
        if len(happy) != len(HAPPY_PATH) + 1:
            raise LoopError(f"the fixed implementation cannot complete {HAPPY_PATH}")
        tc = self.trace_check(out.spec, happy, HAPPY_PATH)
        if (tc["status"], tc["exit_code"]) != ("CONFORMS", 0):
            raise LoopError(f"happy path against {out.spec}: {tc['status']}")
        log.append(f"happy path {' -> '.join(HAPPY_PATH)}: CONFORMS")
        return log


def native_xiryu() -> Path:
    for prof in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / prof / f"xiryu{_EXE}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built (cd xiryu-forge-rs && cargo build --release)")


@requires_cadical
@requires_kernel
class AgentLoopE2ETest(unittest.TestCase):
    maxDiff = None

    def _agent(self, td: str, cli: list[str] | None = None, **kw) -> Agent:
        return Agent(cli or [sys.executable, str(CLI)], Path(td), **kw)

    def test_loop_converges_from_json_only(self):
        # `check --json` through xiryu.py, and through the native binary (which hands `--json` to xiryu.py of this
        # checkout); `trace check` is native in both.
        for label, cli in (("xiryu.py", None), ("native", [str(native_xiryu())])):
            with self.subTest(cli=label), tempfile.TemporaryDirectory() as td:
                agent = self._agent(td, cli)
                out = agent.run()
                fixed = [ln.split()[3] for ln in out.log if " VIOLATION " in ln]
                self.assertEqual(sorted(fixed), ["R_PAY_NEEDS_APPROVAL", "R_REFUND_NEEDS_PAYMENT"], out.log)
                self.assertEqual(len(out.log), 3, out.log)
                self.assertEqual(agent.spec_guards["pay"], ["submitted", "not paid", "approved"])
                self.assertEqual(agent.spec_guards["refund"], ["submitted", "not refunded", "paid"])
                # SKILL.md step 5: report scope / unmodeled verbatim; `bounded:` is "up to N steps".
                self.assertTrue(out.scope.startswith("bounded: runs of <= 4 steps from init"), out.scope)
                self.assertIn("runs longer than 4 steps", out.unmodeled)
                reg = agent.regression(out)
                self.assertEqual(len(reg), 3, reg)

    def test_fault_report_without_violated_is_caught(self):
        def drop(doc):
            for r in doc["results"]:
                r.pop("violated", None)
            return doc

        with tempfile.TemporaryDirectory() as td, self.assertRaisesRegex(LoopError, "without a `violated`"):
            self._agent(td, filter_check=drop).run()

    def test_fault_lossy_counterexample_is_caught(self):
        def lossy(doc):  # drop the last diff step, so the replayed run no longer violates anything
            for r in doc["results"]:
                if r.get("trace"):
                    r["trace"]["changes"] = r["trace"]["changes"][:-1]
            return doc

        with tempfile.TemporaryDirectory() as td, self.assertRaisesRegex(LoopError, "not reproduced"):
            self._agent(td, filter_check=lossy).run()

    def test_fault_fix_in_spec_only_is_caught(self):
        with tempfile.TemporaryDirectory() as td:
            agent = self._agent(td, patch_impl=False)
            out = agent.run()  # the spec alone converges ...
            with self.assertRaisesRegex(LoopError, "still takes the counterexample run"):
                agent.regression(out)  # ... but the implementation still has the bug


if __name__ == "__main__":
    unittest.main()
