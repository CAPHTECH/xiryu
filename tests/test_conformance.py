"""Tests for the stdio conformance driver and static contract export (`xiryu conformance`, #29 Phase 4)."""
from __future__ import annotations

import itertools
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, REPO
from native_cli import run_native

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import conformance as cf
import domain_tv
import runner

EX = REPO / "examples" / "conformance"
SPEC_PATH = EX / "booking.xry"
OBS_PATH = EX / "obs.toml"
IMPL = EX / "booking_impl.py"
SPEC = SPEC_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
OBS = OBS_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return run_native(["conformance", *args])


def _cmd(*argv: str | Path) -> str:
    # POSIX shlex quoting is what --cmd uses (runner.split_llm_cmd); Windows splitting differs.
    import shlex

    return " ".join(shlex.quote(str(a)) for a in argv)


def _drive(argv: list[str], spec: str = SPEC, obs: str = OBS, **kw) -> dict:
    kw.setdefault("timeout", 20.0)
    return cf.drive(spec, obs, argv, base_dir=EX, source_name="booking.xry", **kw)


def _without_ids(report: dict) -> dict:
    """Drop the raw states: the example gives its bookings random identifiers."""
    for item in (report["violation"] or {}).get("log", []):
        item.pop("state", None)
    return report


def _both(test: unittest.TestCase, folder: Path, argv: list[str], spec: str = SPEC, obs: str = OBS, **kw) -> dict:
    """Drive with the Python driver, which `xiryu test` still uses, and with the native command:
    same verdict, report, text and exit code, or an error from both."""
    kw.setdefault("timeout", 20.0)
    flags = {"check_init": "--no-check-init", "require_enabled": "--require-enabled",
             "require_action_coverage": "--require-action-coverage"}
    line = ["conformance", "booking.xry", "obs", "--cmd", _cmd(*argv), "--json-out", "report.json"]
    for name, value in kw.items():
        if name in flags:
            line += [flags[name]] if value != (name == "check_init") else []
        else:
            line += [f"--{name.replace('_', '-')}", str(value)]
    (folder / "booking.xry").write_text(spec, encoding="utf-8")
    (folder / "obs").write_text(obs, encoding="utf-8")
    (folder / "report.json").unlink(missing_ok=True)
    native = run_native(line, cwd=folder)
    try:
        report = _drive(argv, spec, obs, **kw)
    except runner.XiryuError as e:
        test.assertEqual((native.returncode, native.stdout), (2, ""), native.stderr)
        raise runner.XiryuError(f"{e}\n{native.stderr}") from None
    test.assertEqual(native.stderr, "")
    test.assertEqual(native.stdout, cf.format_text_report(report))
    written = json.loads((folder / "report.json").read_text(encoding="utf-8"))
    test.assertEqual(_without_ids(written), _without_ids(json.loads(json.dumps(report))))
    test.assertEqual(native.returncode, report["exit_code"])
    return report


def _mode(mode: str) -> list[str]:
    return [sys.executable, str(IMPL), mode]


# A scripted implementation: `answers` maps op -> list of JSON answers given in order
# (the last one repeats). `{STATE}`-free: answers are literal.
_SCRIPT = textwrap.dedent('''\
    import json, sys
    PLAN = json.loads(sys.argv[1])
    seen = {}
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        lst = PLAN.get(op)
        if lst is None:
            sys.exit(3)
        i = seen.get(op, 0)
        seen[op] = i + 1
        ans = lst[min(i, len(lst) - 1)]
        if ans == "__EXIT__":
            sys.exit(4)
        if ans == "__BIG__":
            sys.stdout.write("x" * int(PLAN["__big__"]) + "\\n"); sys.stdout.flush(); continue
        if ans == "__FLOOD_NOREAD__":
            import time
            for _ in range(5000):
                sys.stdout.write(json.dumps({"state": PLAN["reset_state"]}) + "\\n"); sys.stdout.flush()
            time.sleep(60)
        if ans == "__NOISY_EXIT__":
            for i in range(200):
                sys.stderr.write("log line %d xxxxxxxxxxxxxxxxxxxxxxxxxxxx\\n" % i)
            sys.exit("FATAL-AT-THE-END")
        if ans == "__SLEEP__":
            import time; time.sleep(60)
        if isinstance(ans, str) and ans.startswith("__RAW__"):
            sys.stdout.write(ans[len("__RAW__"):] + "\\n")
        else:
            sys.stdout.write(json.dumps(ans) + "\\n")
        sys.stdout.flush()
    if PLAN.get("__eof__") == "__TRAIL_PARTIAL__":
        sys.stdout.write("GARBAGE no newline"); sys.stdout.flush()
    if PLAN.get("__eof__") == "__TRAIL_LINE__":
        sys.stdout.write(json.dumps({"extra": 1}) + "\\n"); sys.stdout.flush()
    sys.exit(int(PLAN.get("__exit__", 0)))
''')

HS = {"protocol": "xiryu-stdio/v1", "env": ["close"], "parallel": False}
S3 = {"phase": "OPEN", "capacity": 3, "bookings": [], "log": []}
S2 = {"phase": "OPEN", "capacity": 3, "bookings": ["a"], "log": []}


class _Scripted:
    def __init__(self, tmp: Path) -> None:
        self.path = tmp / "scripted_impl.py"
        self.path.write_text(_SCRIPT, encoding="utf-8")

    def argv(self, plan: dict) -> list[str]:
        return [sys.executable, str(self.path), json.dumps(plan)]


class ReferenceExampleTest(unittest.TestCase):
    """The shipped reference implementation and its broken variants (Phase 4 acceptance)."""

    def _json(self, mode: str, *extra: str) -> tuple[int, dict]:
        p = _cli(str(SPEC_PATH), str(OBS_PATH), "--cmd", _cmd(sys.executable, IMPL, mode), "--json", *extra)
        self.assertEqual(p.stderr, "")
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 1, p.stdout)
        return p.returncode, json.loads(lines[0])

    def test_correct_implementation_conforms(self):
        code, rep = self._json("correct")
        self.assertEqual((code, rep["status"]), (0, "CONFORMS"))
        self.assertEqual(rep["schema"], "xiryu-conformance/v1")
        self.assertIn("not a proof", rep["scope"])
        self.assertIsNone(rep["violation"])
        self.assertEqual(rep["undriven_env"], [])
        self.assertEqual(rep["coverage"]["actions_never_applied"], [])
        self.assertGreater(rep["stats"]["parallel"], 0)
        self.assertGreater(rep["stats"]["rejected"], 0)  # negative probes were answered `rejected`
        kinds = {tuple(p["pair"]): p["kind"] for p in rep["coverage"]["parallel_pairs"]}
        self.assertEqual(kinds[("book", "book")], "CONFLICT")

    def test_guard_violation_is_caught(self):
        code, rep = self._json("guard_bug")
        self.assertEqual((code, rep["status"]), (1, "CONFORMANCE_VIOLATED"))
        self.assertEqual(rep["violation"]["reason_code"], "GUARD_FALSE")
        self.assertEqual(rep["violation"]["observed"]["open"], False)

    def test_reject_everything_deadlock_implementation_is_caught(self):
        code, rep = self._json("deadlock")
        self.assertEqual((code, rep["status"]), (1, "CONFORMANCE_VIOLATED"))
        self.assertEqual(rep["violation"]["reason_code"], "NEVER_APPLIED")
        self.assertEqual(rep["stats"]["applied"], 0)

    def test_lost_update_on_conflict_pair_is_caught(self):
        code, rep = self._json("racy")
        self.assertEqual((code, rep["status"]), (1, "CONFORMANCE_VIOLATED"))
        v = rep["violation"]
        self.assertEqual(v["reason_code"], "NON_LINEARIZABLE")
        last = v["log"][-1]
        self.assertEqual(last["op"], "parallel")
        self.assertEqual(last["outcomes"], ["applied", "applied"])

    def test_deadlock_is_caught_when_every_request_is_parallel(self):
        # Regression: parallel tries must count toward existential enabledness too.
        code, rep = self._json("deadlock", "--parallel-rate", "1")
        self.assertEqual((code, rep["status"]), (1, "CONFORMANCE_VIOLATED"))
        self.assertEqual(rep["violation"]["reason_code"], "NEVER_APPLIED")
        self.assertEqual(rep["stats"]["steps"], 0)  # only parallel requests were made
        self.assertGreater(rep["coverage"]["actions"]["book"]["attempted_enabled"], 0)

    def test_all_modes_at_parallel_rate_one(self):
        want = {"correct": (0, None), "guard_bug": (1, "GUARD_FALSE"), "deadlock": (1, "NEVER_APPLIED"),
                "racy": (1, "NON_LINEARIZABLE")}
        for mode, (code, reason) in want.items():
            with self.subTest(mode=mode):
                got, rep = self._json(mode, "--parallel-rate", "1")
                self.assertEqual((got, (rep["violation"] or {}).get("reason_code")), (code, reason))

    def test_racy_implementation_is_serially_correct(self):
        # Without parallel firings the lost update cannot show: the racy variant then conforms.
        code, rep = self._json("racy", "--parallel-rate", "0")
        self.assertEqual((code, rep["status"]), (0, "CONFORMS"))

    def test_text_report_has_one_scope_line_and_same_exit(self):
        p = _cli(str(SPEC_PATH), str(OBS_PATH), "--cmd", _cmd(sys.executable, IMPL, "guard_bug"))
        self.assertEqual(p.returncode, 1)
        self.assertTrue(p.stdout.startswith("[conformance] Result: CONFORMANCE_VIOLATED\n"))
        self.assertEqual(sum(ln.startswith("[xiryu] Scope: ") for ln in p.stdout.splitlines()), 1)
        self.assertIn("(GUARD_FALSE)", p.stdout)

    def test_json_out_file_matches_compact_json(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "r.json"
            p = _cli(str(SPEC_PATH), str(OBS_PATH), "--cmd", _cmd(sys.executable, IMPL, "deadlock"),
                     "--json-out", str(out), "--episodes", "2")
            self.assertEqual(p.returncode, 1)
            rep = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "CONFORMANCE_VIOLATED")
            self.assertIn("[conformance] Result: CONFORMANCE_VIOLATED", p.stdout)

    def test_same_seed_same_run(self):
        a = _drive(_mode("correct"), seed=7, episodes=5)
        b = _drive(_mode("correct"), seed=7, episodes=5)
        self.assertEqual(a["stats"], b["stats"])
        self.assertEqual(a["coverage"]["actions"], b["coverage"]["actions"])

    def test_require_action_coverage(self):
        # One episode of depth 1 cannot apply every action.
        rep = _drive(_mode("correct"), episodes=1, depth=1, require_action_coverage=True, parallel_rate=0)
        self.assertEqual((rep["status"], rep["exit_code"]), ("COVERAGE_INSUFFICIENT", 3))


class CoreCheckSensitivityTest(unittest.TestCase):
    """Fault injection: the verdicts above come from the spec check, not from the example's luck."""

    def test_broken_guard_check_misses_the_guard_bug(self):
        with mock.patch.object(cf._Model, "guard", lambda self, act, s: True):
            rep = _drive(_mode("guard_bug"), parallel_rate=0)
        self.assertNotEqual(rep["violation"] and rep["violation"]["reason_code"], "GUARD_FALSE")

    def test_broken_effect_check_misses_the_lost_update(self):
        real = cf._Model.successors

        def every_state(self, act, s):  # successors ignore the effect: any rule-satisfying state
            return [c for c in self.all_states(10_000) if self.guard(act, s)] if real(self, act, s) else []

        with mock.patch.object(cf._Model, "successors", every_state):
            rep = _drive(_mode("racy"))
        self.assertNotEqual(rep["violation"] and rep["violation"]["reason_code"], "NON_LINEARIZABLE")


# A seeded implementation of a random spec. It answers `parallel` in some serial order, and is sometimes wrong.
_RANDOM_IMPL = """\
import json, random, sys
spec = json.loads(sys.argv[1]); rng = random.Random(spec["seed"]); st = {}
def fire(a):
    guard, writes = spec["actions"][a]
    ok = all(st[k] in v for k, v in guard.items())
    if rng.random() < spec["bug"]: ok = not ok
    if not ok: return "rejected"
    for k, vs in writes.items(): st[k] = rng.choice(vs)
    return "error" if rng.random() < spec["bug"] / 4 else "applied"
def seen(): return {k: v for k, v in st.items() if k not in spec["hidden"]}
for line in sys.stdin:
    r = json.loads(line)
    if r["op"] == "handshake": out = {"protocol": "xiryu-stdio/v1", "parallel": True, "env": spec["env"]}
    elif r["op"] == "reset": st.clear(); st.update(spec["start"]); out = {"state": seen()}
    elif r["op"] == "step": o = fire(r["action"]); out = {"outcome": o, "state": seen()}
    else:
        order = [0, 1]; rng.shuffle(order); got = {i: fire(r["actions"][i]) for i in order}
        out = {"results": [{"outcome": got[i], "detail": rng.choice([None, "x"])} for i in (0, 1)], "state": seen()}
    print(json.dumps(out), flush=True)
"""


def _random_case(seed: int) -> tuple[str, str, dict]:
    g = random.Random(seed)
    dom = {f"v{i}": list(range(g.randint(2, 4))) for i in range(g.randint(2, 4))}
    names = list(dom)
    hidden = names[-1:] if g.random() < .5 else []
    start = {k: g.choice(v) for k, v in dom.items()}

    def among(k, values, prefix=""):
        return "(" + " or ".join(f"{prefix}{k} == {v}" for v in values) + ")"

    out = ["mode bmc", "steps 2", *(f"int {k} 0..{v[-1]}" for k, v in dom.items())]
    out.append("init " + " and ".join(f"{k} == {v}" for k, v in start.items() if k not in hidden or g.random() < .5))
    if g.random() < .3:
        k = g.choice(names)
        out.append(f"assume {k} != {dom[k][-1]} or {g.choice(names)} == 0")
    if g.random() < .3:
        k = g.choice(names)
        out.append(f"trans next.{k} >= {k} or next.{k} == 0")
    actions, env = {}, []
    for a in (f"a{i}" for i in range(g.randint(2, 4))):
        guard = {k: sorted(g.sample(dom[k], g.randint(1, len(dom[k])))) for k in g.sample(names, g.randint(0, 2))}
        writes = {k: sorted(g.sample(dom[k], g.choice([1, 1, 2]))) for k in g.sample(names, g.randint(1, 2))}
        if g.random() < .25:
            out.append("#: x.conformance.role: env")
            env += [a] if g.random() < .7 else []
        out.append(f"action {a}: {' and '.join(among(k, v) for k, v in guard.items()) or 'true'} => "
                   + " and ".join(among(k, v, "next.") for k, v in writes.items()))
        actions[a] = [guard, writes]
    obs = f'schema = "xiryu-obs/v1"\nhidden = {json.dumps(hidden)}\n[map]\n'
    obs += "".join(f'{k} = "$.{k}"\n' for k in names if k not in hidden)
    impl = dict(seed=seed, bug=g.choice([0, 0, .03, .1]), hidden=hidden, start=start, actions=actions, env=env)
    return "\n".join([*out, "forbid false", ""]), obs, impl


class DriversAgreeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_example(self):
        for mode, code in (("correct", 0), ("guard_bug", 1), ("deadlock", 1), ("racy", 1)):
            for kw in ({}, {"parallel_rate": 1, "seed": 2}, {"parallel_rate": 0}, {"require_enabled": True, "seed": 3},
                       {"episodes": 2, "require_action_coverage": True}):
                with self.subTest(mode=mode, kw=kw):
                    report = _both(self, self.tmp, _mode(mode), **kw)
                    if not kw:
                        self.assertEqual(report["exit_code"], code, report["violation"])
                    if "require_enabled" in kw or kw.get("parallel_rate") == 0:
                        self.assertEqual(report["stats"]["parallel"], 0)

    def test_random_specs_with_parallel_requests(self):
        script = self.tmp / "impl.py"
        script.write_text(_RANDOM_IMPL, encoding="utf-8")
        reasons, fired = set(), 0
        for seed in range(60):
            with self.subTest(seed=seed):
                spec, obs, impl = _random_case(seed)
                report = _both(self, self.tmp, [sys.executable, str(script), json.dumps(impl)], spec, obs, seed=seed,
                               episodes=6, depth=6, parallel_rate=(0.25, 0.6, 1)[seed % 3], check_init=seed % 5 > 0)
                fired += report["stats"]["parallel"]
                reasons.add((report["violation"] or {}).get("reason_code"))
        self.assertGreater(fired, 100)
        self.assertLessEqual({None, "NON_LINEARIZABLE", "IMPLEMENTATION_ERROR", "ASSUME_VIOLATED", "GUARD_FALSE"}, reasons)

    def test_no_python_is_needed(self):
        env = {"XIRYU_PYTHON": "/nonexistent/python", "XIRYU_HOME": "/nonexistent"}
        for line in ([str(OBS_PATH), "--cmd", _cmd(*_mode("correct"))], ["--export-contracts", "-"]):
            p = run_native(["conformance", str(SPEC_PATH), *line], env_extra=env)
            self.assertEqual(p.returncode, 0, p.stderr)


class ProtocolChecksTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.sc = _Scripted(self.tmp)

    def tearDown(self):
        self._td.cleanup()

    def _plan(self, **ops) -> list[str]:
        plan = {"handshake": [HS], "reset": [{"state": S3}]}
        plan.update(ops)
        return self.sc.argv(plan)

    def drive(self, argv: list[str], spec: str = SPEC, obs: str = OBS, **kw) -> dict:
        return _both(self, self.tmp, argv, spec, obs, **kw)

    def test_an_unchanged_state_needs_a_smaller_rank(self):
        spec = "mode bmc\nsteps 1\nvar x\ninit not x\naction poll: true => true\ninvariant true\n"
        obs = 'schema = "xiryu-obs/v1"\nrank = "$.left"\n[map]\nx = "$.x"\n'
        for left, reason in ((2, None), (3, "STUTTER_NOT_DECREASING")):
            plan = {"handshake": [{"protocol": "xiryu-stdio/v1"}], "reset": [{"state": {"x": False, "left": 3}}],
                    "step": [{"outcome": "applied", "state": {"x": False, "left": left}}]}
            rep = self.drive(self.sc.argv(plan), spec, obs, episodes=1, depth=1)
            self.assertEqual((rep["violation"] or {}).get("reason_code"), reason, rep)

    def assertDriverError(self, argv, needle, **kw):
        kw.setdefault("episodes", 1)
        kw.setdefault("depth", 1)
        kw.setdefault("parallel_rate", 0)
        with self.assertRaises(runner.XiryuError) as cm:
            self.drive(argv, **kw)
        for message in str(cm.exception).split("\n[xiryu] ERROR: ", 1):  # Python, native
            self.assertIn(needle, message)

    def test_outcome_error_is_a_violation(self):
        rep = self.drive(self._plan(step=[{"outcome": "error", "detail": "boom"}]), episodes=1, depth=1, parallel_rate=0)
        self.assertEqual(rep["exit_code"], 1)
        self.assertEqual(rep["violation"]["reason_code"], "IMPLEMENTATION_ERROR")
        self.assertIn("boom", rep["violation"]["detail"])

    def test_rejected_must_not_change_abstract_state(self):
        rep = self.drive(self._plan(step=[{"outcome": "rejected", "state": S2}]), episodes=1, depth=1, parallel_rate=0)
        self.assertEqual(rep["violation"]["reason_code"], "REJECTED_STATE_CHANGED")

    def test_wrong_effect(self):
        # Any applied answer that leaves 3 free seats: `book` must take one, `cancel` is disabled, `close` must close.
        rep = self.drive(self._plan(step=[{"outcome": "applied", "state": S3}]), episodes=1, depth=1, parallel_rate=0)
        self.assertIn(rep["violation"]["reason_code"], ("EFFECT_MISMATCH", "GUARD_FALSE"))
        self.assertEqual(rep["exit_code"], 1)

    def test_effect_assume_and_trans_are_checked(self):
        obs = 'schema = "xiryu-obs/v1"\n[map]\na = "$.a"\nb = "$.b"\n'
        spec = "mode bmc\nsteps 1\nvar a\nvar b\ninit a\n{rule}\naction flip: a => not next.a\nforbid false\n"
        start, flipped = {"a": True, "b": True}, {"a": False, "b": True}
        for rule, after, reason in (
            ("assume b", flipped, None),
            ("assume b", start, "EFFECT_MISMATCH"),  # the effect
            ("assume a or b", {"a": False, "b": False}, "ASSUME_VIOLATED"),
            ("assume a or not a", {"a": False, "b": False}, "EFFECT_MISMATCH"),  # the frame: b was not to change
            ("trans a -> next.a", flipped, "EFFECT_MISMATCH"),
            ("assume not b", flipped, "ASSUME_VIOLATED"),  # already at reset
        ):
            with self.subTest(rule=rule, after=after):
                child = self._plan(handshake=[{"protocol": "xiryu-stdio/v1"}], reset=[{"state": start}],
                                   step=[{"outcome": "applied", "state": after}])
                rep = self.drive(child, spec.format(rule=rule), obs, episodes=1, depth=1, parallel_rate=0)
                self.assertEqual(rep["violation"] and rep["violation"]["reason_code"], reason)

    def test_projection_gap_is_invalid_trace(self):
        over = {"phase": "OPEN", "capacity": 3, "bookings": ["a", "b", "c", "d"], "log": []}
        rep = self.drive(self._plan(reset=[{"state": over}], step=[{"outcome": "rejected", "state": over}]),
                     episodes=1, depth=1, parallel_rate=0)
        self.assertEqual((rep["status"], rep["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(rep["violation"]["reason_code"], "MAP_NOT_TOTAL")

    def test_init_violation(self):
        rep = self.drive(self._plan(reset=[{"state": S2}]), episodes=1, depth=1, parallel_rate=0)
        self.assertEqual(rep["violation"]["reason_code"], "INIT_VIOLATED")
        rep = self.drive(self._plan(reset=[{"state": S2}], step=[{"outcome": "rejected", "state": S2}]),
                     episodes=1, depth=1, parallel_rate=0, check_init=False)
        self.assertNotEqual(rep["violation"]["reason_code"], "INIT_VIOLATED")  # the scripted rejects -> NEVER_APPLIED

    def test_undeclared_env_action_is_undriven(self):
        hs = {"protocol": "xiryu-stdio/v1"}
        rep = self.drive(self._plan(handshake=[hs], step=[{"outcome": "rejected", "state": S3}]),
                     episodes=1, depth=3, parallel_rate=0)
        self.assertEqual(rep["undriven_env"], ["close"])
        self.assertIn("close", rep["unmodeled"])
        logged = {e.get("action") for e in rep["violation"]["log"]} if rep["violation"] else set()
        self.assertNotIn("close", logged)

    def test_require_enabled_mixed_hidden_states(self):
        spec = ("mode bmc\nsteps 1\nvar armed\nvar fired\ninit not fired\n"
                "action fire: armed and not fired => next.fired\nforbid false\n")
        obs = 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\nfired = "$.fired"\n'
        state = {"fired": False}
        child = self._plan(handshake=[{"protocol": "xiryu-stdio/v1"}], reset=[{"state": state}],
                           step=[{"outcome": "rejected", "state": state}])
        report = self.drive(child, spec, obs, episodes=1, depth=1, require_enabled=True)
        self.assertEqual(report["status"], "CONFORMS")
        self.assertEqual(report["coverage"]["actions"]["fire"]["attempted_enabled"], 0)

    def test_protocol_violations_fail_closed(self):
        cases = [
            (self._plan(handshake=[{"protocol": "other/v9"}]), "speaks protocol"),
            (self._plan(handshake=[{**HS, "extra": 1}]), "unknown key(s) extra"),
            (self._plan(handshake=[{**HS, "env": ["book"]}]), "not env-role"),
            (self._plan(reset=["__RAW__{not json"]), "invalid JSON"),
            (self._plan(reset=['__RAW__{"state": 1, "state": 2}']), "invalid JSON"),
            (self._plan(reset=["__RAW__[1]"]), "must be a JSON object"),
            (self._plan(step=[{"outcome": "maybe", "state": S3}]), "`outcome` must be one of"),
            (self._plan(step=[{"outcome": "applied"}]), "missing key(s) state"),
            (self._plan(step=["__EXIT__"]), "exited before answering"),
            (self._plan(reset=["__BIG__"], __big__=cf.MAX_LINE_BYTES + 10), "exceeds"),
        ]
        for argv, needle in cases:
            with self.subTest(needle=needle):
                self.assertDriverError(argv, needle)

    def test_timeout_kills_and_fails_closed(self):
        t0 = time.monotonic()
        self.assertDriverError(self._plan(step=["__SLEEP__"]), "did not answer", timeout=0.5)
        self.assertLess(time.monotonic() - t0, 30)

    def test_unclean_exit_is_not_conforms(self):
        plan = {"handshake": [HS], "reset": [{"state": S3}], "step": [{"outcome": "rejected", "state": S3}],
                "__exit__": 9}
        self.assertDriverError(self.sc.argv(plan), "exited with code 9")

    def test_output_after_the_last_answer_is_not_conforms(self):
        base = IMPL.read_text(encoding="utf-8")
        for name, tail in (("partial", 'sys.stdout.write("GARBAGE no newline")'),
                           ("line", 'sys.stdout.write(json.dumps({"extra": 1}) + "\\n")')):
            with self.subTest(tail=name):
                impl = self.tmp / f"trail_{name}.py"
                impl.write_text(base + "\n" + tail + "\nsys.stdout.flush()\n", encoding="utf-8")
                self.assertDriverError([sys.executable, str(impl), "correct"], "after its last answer",
                                       episodes=3, depth=4)
                # Without the trailing output the same implementation conforms.
                ok = self.tmp / "plain.py"
                ok.write_text(base, encoding="utf-8")
                self.assertEqual(self.drive([sys.executable, str(ok), "correct"], episodes=3, depth=4,
                                        parallel_rate=0)["status"], "CONFORMS")

    def test_child_that_stops_reading_stdin_times_out(self):
        # Answers handshake, then emits valid reset/step answers forever without reading stdin:
        # the driver's request writes fill the pipe and must time out instead of hanging.
        impl = self.tmp / "noread.py"
        impl.write_text(textwrap.dedent(f'''\
            import json, sys
            sys.stdin.readline()
            print(json.dumps({{"protocol": "xiryu-stdio/v1"}}), flush=True)
            while True:
                print(json.dumps({{"state": {S3!r}}}), flush=True)
                print(json.dumps({{"outcome": "rejected", "state": {S3!r}}}), flush=True)
        '''), encoding="utf-8")
        t0 = time.monotonic()
        self.assertDriverError([sys.executable, str(impl)], "did not read", timeout=2.0, episodes=10000, depth=1)
        self.assertLess(time.monotonic() - t0, 120)

    def test_reset_answer_is_logged_on_projection_failure(self):
        bad = {**S3, "surprise": 1}
        rep = self.drive(self._plan(reset=[{"state": bad}]), episodes=1, depth=1, parallel_rate=0)
        self.assertEqual(rep["violation"]["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(rep["violation"]["log"], [{"op": "reset", "state": bad}])

    def test_stderr_tail_shows_the_end(self):
        plan = {"handshake": [HS], "reset": ["__NOISY_EXIT__"]}
        with self.assertRaises(runner.XiryuError) as cm:
            self.drive(self.sc.argv(plan), episodes=1, depth=1, parallel_rate=0)
        self.assertEqual(str(cm.exception).count("FATAL-AT-THE-END"), 2)  # Python, native

    def test_missing_command(self):
        self.assertDriverError([str(self.tmp / "no-such-impl")], "cannot start --cmd")


@unittest.skipIf(sys.platform == "win32", "POSIX process groups and shlex splitting")
class ProcessHygieneTest(unittest.TestCase):
    def test_writer_reused_and_joined(self):
        child = cf._Child(_mode("correct"), 5)
        try:
            writer = child._t_in
            child.request({"op": "handshake", "protocol": cf.PROTOCOL}, "handshake")
            for _ in range(3):
                self.assertIn("state", child.request({"op": "reset"}, "reset"))
                self.assertIs(child._t_in, writer)
                self.assertTrue(writer.is_alive())
            self.assertEqual(child.close(), 0)
        finally:
            child.kill()
        self.assertFalse(writer.is_alive())

    def test_cmd_is_an_argv_list_without_shell(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            rec = t / "argv.json"
            impl = t / "impl.py"
            impl.write_text(textwrap.dedent(f'''\
                import json, sys
                open({str(rec)!r}, "w").write(json.dumps(sys.argv[1:]))
                for line in sys.stdin:
                    sys.stdout.write(json.dumps({{"protocol": "other"}}) + "\\n"); sys.stdout.flush()
            '''), encoding="utf-8")
            marker = t / "pwned"
            cmd = _cmd(sys.executable, impl) + f" 'a; touch {marker}' '$(touch {marker})' '*'"
            p = _cli(str(SPEC_PATH), str(OBS_PATH), "--cmd", cmd, "--timeout", "5")
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertEqual(json.loads(rec.read_text()), [f"a; touch {marker}", f"$(touch {marker})", "*"])
            self.assertFalse(marker.exists())

    def test_process_group_is_killed_when_the_child_ignores_eof(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            pidf = t / "grandchild.pid"
            impl = t / "impl.py"
            impl.write_text(textwrap.dedent(f'''\
                import json, subprocess, sys, time
                g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
                open({str(pidf)!r}, "w").write(str(g.pid))
                for line in sys.stdin:
                    req = json.loads(line)
                    if req["op"] == "handshake":
                        print(json.dumps({{"protocol": "xiryu-stdio/v1"}}), flush=True)
                    elif req["op"] == "reset":
                        print(json.dumps({{"state": {S3!r}}}), flush=True)
                    else:
                        print(json.dumps({{"outcome": "rejected", "state": {S3!r}}}), flush=True)
                time.sleep(120)  # ignores EOF
            '''), encoding="utf-8")
            t0 = time.monotonic()
            p = _cli(str(SPEC_PATH), str(OBS_PATH), "--cmd", _cmd(sys.executable, impl), "--timeout", "1",
                     "--episodes", "1", "--depth", "1", "--parallel-rate", "0")
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("did not exit", p.stderr)
            self.assertEqual(p.stdout, "")
            self.assertLess(time.monotonic() - t0, 60)
            gpid = int(pidf.read_text())
            deadline = time.monotonic() + 10
            alive = True
            while alive and time.monotonic() < deadline:
                try:
                    os.kill(gpid, 0)
                    if sys.platform != "darwin":  # macOS has no /proc, wait for kill(pid, 0) to fail
                        with open(f"/proc/{gpid}/stat") as f:  # a zombie awaiting its reaper counts as gone
                            alive = f.read().split(") ", 1)[1][0] != "Z"
                except (ProcessLookupError, FileNotFoundError):
                    alive = False
                if alive:
                    time.sleep(0.05)
            self.assertFalse(alive, "grandchild survived the process-group kill")


@unittest.skipIf(os.name == "nt", "POSIX signals and process groups")
class InterruptTest(unittest.TestCase):
    """Issue #75: Ctrl-C (SIGINT) of a long `conformance --cmd` ends with one `[xiryu] ERROR:` line (as SIGTERM
    does), not a Python traceback, still by SIGINT (shell status 130), with the implementation process gone. So does
    `test triage`, which the native binary delegates: it forwards SIGINT, so with the whole process group signalled
    xiryu-forge/delegate.py receives it twice."""

    def _native(self) -> Path | None:
        for sub in ("release", "debug"):
            p = REPO / "xiryu-forge-rs" / "target" / sub / "xiryu"
            if p.is_file() and os.access(p, os.X_OK):
                return p
        return None

    def _alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
            with open(f"/proc/{pid}/stat") as f:  # a zombie awaiting its reaper counts as gone
                return f.read().split(") ", 1)[1][0] != "Z"
        except (ProcessLookupError, FileNotFoundError):
            return False
        except OSError:
            return True

    def test_duplicate_sigint_is_dropped_but_a_later_one_interrupts(self):
        """The handler behind the test below, deterministically: Ctrl-C reaches a delegated xiryu-forge/delegate.py twice (from
        the terminal and forwarded by the native binary); the copy must not interrupt the cleanup of the first."""
        import importlib.util
        import signal

        spec = importlib.util.spec_from_file_location("xiryu_cli_sigint", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            cli._install_sigint_handler()

            def interrupted() -> bool:
                try:
                    os.kill(os.getpid(), signal.SIGINT)
                    for _ in range(100000):  # give the handler a bytecode boundary to run at
                        pass
                except KeyboardInterrupt:
                    return True
                return False

            self.assertTrue(interrupted())
            self.assertFalse(interrupted())  # the duplicate, well within the window
            time.sleep(cli._SIGINT_DUPLICATE_WINDOW_S + 0.2)
            self.assertTrue(interrupted())  # a new Ctrl-C still interrupts
            # An ignored SIGINT (background job) stays ignored.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            cli._install_sigint_handler()
            self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGINT, prev)

    def test_forwarded_termination_does_not_reenter_cleanup(self):
        import signal
        import domain_engine

        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                prev = signal.signal(sig, signal.SIG_DFL)
                try:
                    with domain_engine._install_termination_handlers():
                        handler = signal.getsignal(sig)
                        calls = []

                        def terminate(signum):
                            calls.append(signum)
                            if len(calls) == 1:
                                handler(signum, None)  # native forwards during cleanup

                        with mock.patch.object(domain_engine, "_terminate_now", terminate):
                            handler(sig, None)
                        self.assertEqual(calls, [sig])
                finally:
                    signal.signal(sig, prev)

    def test_sigint_prints_one_error_line_and_leaves_no_child(self):
        import signal

        native = self._native()
        if native is None:
            self.fail("native xiryu binary not built")
        exes = [("native", [str(native), "conformance", str(SPEC_PATH), str(OBS_PATH)]),
                ("replay", [str(native), "distinguish", str(SPEC_PATH), str(OBS_PATH), "--mutant", "M1"])]

        def default_dispositions():
            # Do not inherit the test runner's ignored SIGINT (background job, CI wrappers).
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, signal.SIG_DFL)

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            # `test triage` still runs the Python driver.
            api = REPO / "examples" / "api"
            triage = ["test", "triage", "--domain", "workflow", "--runs", "1", "--out", str(t / "out"),
                      str(api / "payment_v2_design.dsl"), str(api / "payment_diff_obs.toml")]
            exes += [("xiryu-forge/delegate.py", [sys.executable, str(CLI), *triage]),
                     ("native, delegating", [str(native), *triage])]
            pidf, tmpf = t / "impl.pid", t / "tmpdir"
            impl = t / "impl.py"
            impl.write_text(f"import os, time\nopen({str(tmpf)!r}, 'w').write(os.environ['TMPDIR'])\n"
                            f"open({str(pidf)!r}, 'w').write(str(os.getpid()))\ntime.sleep(120)\n",
                            encoding="utf-8")
            for name, exe in exes:
                for sig, group in ((signal.SIGINT, True), (signal.SIGINT, False), (signal.SIGTERM, True)):
                    with self.subTest(exe=name, sig=sig.name, group=group):
                        pidf.unlink(missing_ok=True)
                        shutil.rmtree(t / "out", ignore_errors=True)
                        p = subprocess.Popen(
                            [*exe, "--cmd", _cmd(sys.executable, impl), "--timeout", "100"],
                            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", start_new_session=True, preexec_fn=default_dispositions,
                        )
                        impl_pid = None
                        try:
                            deadline = time.monotonic() + 60
                            while not (pidf.is_file() and pidf.read_text()):
                                self.assertIsNone(p.poll(), "conformance ended before the implementation started")
                                self.assertLess(time.monotonic(), deadline, "implementation did not start")
                                time.sleep(0.05)
                            impl_pid = int(pidf.read_text())
                            time.sleep(0.3)  # let the handshake request reach the implementation
                            if group:
                                os.killpg(p.pid, sig)
                            else:
                                os.kill(p.pid, sig)
                            out, err = p.communicate(timeout=60)
                            self.assertEqual(p.returncode, -sig, err)
                            self.assertEqual(out, "")
                            self.assertEqual(err, f"[xiryu] ERROR: terminated by signal {int(sig)}\n")
                            deadline = time.monotonic() + 10
                            while self._alive(impl_pid) and time.monotonic() < deadline:
                                time.sleep(0.05)
                            self.assertFalse(self._alive(impl_pid), "the implementation process survived")
                            self.assertFalse(Path(tmpf.read_text()).exists(), "its temporary folder survived")
                        finally:
                            if p.poll() is None:
                                os.killpg(p.pid, signal.SIGKILL)
                                p.communicate()
                            if impl_pid is not None and self._alive(impl_pid):
                                os.kill(impl_pid, signal.SIGKILL)


class CliArgumentTest(unittest.TestCase):
    def test_usage_errors_exit_2(self):
        cases = [
            ([str(SPEC_PATH), "--cmd", "x"], "needs OBS"),
            ([str(SPEC_PATH), str(OBS_PATH), "--cmd", ""], "--cmd is empty"),
            ([str(SPEC_PATH), str(OBS_PATH), "--cmd", "'unclosed"], "cannot be split"),
            ([str(SPEC_PATH), str(OBS_PATH), "--export-contracts", "-"], "takes only SPEC"),
            ([str(SPEC_PATH), "--export-contracts", "-", "--json"], "do not apply"),
            ([str(SPEC_PATH), str(OBS_PATH), "--cmd", "x", "--episodes", "0"], "--episodes"),
            ([str(SPEC_PATH), str(OBS_PATH), "--cmd", "x", "--parallel-rate", "2"], "--parallel-rate"),
            (["-", str(OBS_PATH), "--cmd", "x"], "SPEC must be a file"),
        ]
        for argv, needle in cases:
            with self.subTest(argv=argv):
                p = _cli(*argv)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertEqual(p.stdout, "")
                self.assertIn(needle, p.stderr)
        p = _cli(str(SPEC_PATH), str(OBS_PATH))
        self.assertEqual(p.returncode, 2)  # one of --cmd / --export-contracts is required

    def test_never_applied_needs_a_legal_spec_successor(self):
        # `set` has a true guard but no successor satisfies `assume`: rejecting it is the only option.
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            (t / "s.xry").write_text("mode bmc\nsteps 1\nvar x\nvar y\ninit not x and not y\nassume not x\n"
                                     "action set: true => next.x\naction on: not y => next.y\n"
                                     "forbid x\n", encoding="utf-8")
            (t / "o.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\ny = "$.y"\n', encoding="utf-8")
            (t / "impl.py").write_text(textwrap.dedent('''\
                import json, sys
                st = {"x": False, "y": False}
                for line in sys.stdin:
                    r = json.loads(line)
                    if r["op"] == "handshake": out = {"protocol": "xiryu-stdio/v1"}
                    elif r["op"] == "reset":
                        st = {"x": False, "y": False}; out = {"state": st}
                    elif r["action"] == "on" and not st["y"]:
                        st = {"x": False, "y": True}; out = {"outcome": "applied", "state": st}
                    else: out = {"outcome": "rejected", "state": st}
                    print(json.dumps(out), flush=True)
            '''), encoding="utf-8")
            for flags in ((), ("--require-enabled",)):
                with self.subTest(flags=flags):
                    p = _cli(str(t / "s.xry"), str(t / "o.toml"), "--cmd",
                             _cmd(sys.executable, t / "impl.py"), "--json", *flags)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    action = json.loads(p.stdout)["coverage"]["actions"]["set"]
                    self.assertGreater(action["rejected"], 0)
                    self.assertEqual(action["attempted_enabled"], 0)

    def _wide(self, t: Path, n: int) -> tuple[Path, Path, Path]:
        """`big` writes n bools but `assume not v0` leaves it no successor; `on` is an ordinary action."""
        vs = [f"v{i}" for i in range(n)]
        spec = t / "w.xry"
        spec.write_text(
            "mode bmc\nsteps 1\n" + "".join(f"var {v}\n" for v in vs) + "var w\n"
            + "init not w and " + " and ".join(f"not {v}" for v in vs) + "\nassume not v0\n"
            + "action big: true => " + " and ".join(f"next.{v}" for v in vs) + "\n"
            + "action on: not w => next.w\nforbid v0\n", encoding="utf-8")
        obs = t / "w.toml"
        obs.write_text('schema = "xiryu-obs/v1"\n[map]\n' + "".join(f'{v} = "$.{v}"\n' for v in vs + ["w"]),
                       encoding="utf-8")
        impl = t / "w_impl.py"
        impl.write_text(textwrap.dedent(f'''\
            import json, sys
            VS = {vs!r}
            def fresh(): return {{**{{v: False for v in VS}}, "w": False}}
            st = fresh()
            for line in sys.stdin:
                r = json.loads(line)
                if r["op"] == "handshake": out = {{"protocol": "xiryu-stdio/v1"}}
                elif r["op"] == "reset": st = fresh(); out = {{"state": st}}
                elif r["action"] == "on" and not st["w"]: st = {{**st, "w": True}}; out = {{"outcome": "applied", "state": st}}
                else: out = {{"outcome": "rejected", "state": st}}
                print(json.dumps(out), flush=True)
        '''), encoding="utf-8")
        return spec, obs, impl

    def _wide_drive(self, n: int, **kw) -> dict:
        with tempfile.TemporaryDirectory() as td:
            spec, obs, impl = self._wide(Path(td), n)
            return cf.drive(spec.read_text(encoding="utf-8"), obs.read_text(encoding="utf-8"),
                            [sys.executable, str(impl)], base_dir=spec.parent, source_name=spec.name,
                            parallel_rate=0, timeout=60.0, **kw)

    def test_no_legal_successor_is_not_enabled_even_for_wide_writes(self):
        # 17 written bools exceed the successor-enumeration cap; enabledness is still decided exactly.
        rep = self._wide_drive(17, episodes=1, depth=3)
        self.assertEqual(rep["status"], "CONFORMS", rep["violation"])
        self.assertEqual(rep["coverage"]["actions"]["big"]["attempted_enabled"], 0)

    def test_repeated_enabledness_preserves_state_and_budget(self):
        text = ("mode bmc\nsteps 1\nvar x\nvar y\ninit not x and not y\nassume not y\n"
                "action copy: true => next.y == x\naction clear: true => not next.y\nforbid y\n")
        model = cf._Model(cf._parse_spec(text, None, "cache.xry"), None, {})
        for x, action, expected in [(False, "copy", True), (True, "copy", False), (True, "clear", True)]:
            state = {"x": x, "y": False}
            start = model.budget[0]
            self.assertEqual(model.can_fire(action, state), expected)
            cost = start - model.budget[0]
            self.assertGreater(cost, 0)
            with mock.patch.object(model, "step_ok", side_effect=AssertionError("re-enumerated")):
                self.assertEqual(model.can_fire(action, dict(state)), expected)
            self.assertEqual(model.budget[0], start - 2 * cost)
        model.budget[0] = 0
        with self.assertRaises(cf._BudgetExceeded):
            model.can_fire("copy", {"x": True, "y": False})

    def test_budget_overrun_in_enabledness_is_no_verdict(self):
        with mock.patch.object(cf, "MAX_CHECKS", 20_000):
            with self.assertRaises(runner.XiryuError) as cm:
                self._wide_drive(16, episodes=1, depth=3)
        self.assertIn("exceeded 20000 state checks", str(cm.exception))

    def test_unexpected_exception_is_an_error_not_a_verdict(self):
        with mock.patch.object(cf._Driver, "step", side_effect=KeyError("boom")):
            with self.assertRaises(runner.XiryuError) as cm:
                cf.run_conformance_cli(str(SPEC_PATH), str(OBS_PATH), cmd=_cmd(sys.executable, IMPL, "correct"),
                                       parallel_rate=0, episodes=1, depth=1)
        self.assertIn("internal error (KeyError", str(cm.exception))

    def test_nothing_drivable_is_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            (t / "s.xry").write_text("mode bmc\nsteps 1\nvar x\ninit not x\n#: x.conformance.role: env\n"
                                     "action go: not x => next.x\nforbid x and not x\n", encoding="utf-8")
            (t / "o.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
            (t / "impl.py").write_text('import sys\nfor line in sys.stdin:\n'
                                       '    print(\'{"protocol": "xiryu-stdio/v1"}\', flush=True)\n', encoding="utf-8")
            p = _cli(str(t / "s.xry"), str(t / "o.toml"), "--cmd", _cmd(sys.executable, t / "impl.py"))
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("nothing to drive", p.stderr)

    def test_bad_role_annotation(self):
        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "s.xry"
            spec.write_text(SPEC.replace("x.conformance.role: env", "x.conformance.role: daemon"), encoding="utf-8")
            p = _cli(str(spec), "--export-contracts", "-")
            self.assertEqual(p.returncode, 2)
            self.assertIn("must be one of input, internal, env", p.stderr)

    def test_spec_without_actions(self):
        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "s.xry"
            spec.write_text("mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n", encoding="utf-8")
            obs = Path(td) / "o.toml"
            obs.write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
            p = _cli(str(spec), str(obs), "--cmd", "x")
            self.assertEqual(p.returncode, 2)
            self.assertIn("needs a spec with named `action` declarations", p.stderr)


def _eval_json(node, s, s2):
    """Independent evaluator of the exported xiryu-contracts/v1 AST."""
    if "const" in node:
        return node["const"]
    if "var" in node:
        st = s2 if node["next"] else s
        return st[node["var"]] == node["eq"] if "eq" in node else bool(st[node["var"]])
    if "not" in node:
        return not _eval_json(node["not"], s, s2)
    if "and" in node:
        return all(_eval_json(x, s, s2) for x in node["and"])
    if "or" in node:
        return any(_eval_json(x, s, s2) for x in node["or"])
    if "implies" in node:
        return (not _eval_json(node["implies"][0], s, s2)) or _eval_json(node["implies"][1], s, s2)
    if "iff" in node:
        return _eval_json(node["iff"][0], s, s2) == _eval_json(node["iff"][1], s, s2)
    raise AssertionError(node)


class ExportContractsTest(unittest.TestCase):
    def test_export_to_stdout(self):
        p = _cli(str(SPEC_PATH), "--export-contracts", "-")
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["schema"], "xiryu-contracts/v1")
        acts = {a["name"]: a for a in doc["actions"]}
        self.assertEqual(list(acts), ["book", "cancel", "close"])
        self.assertEqual(acts["book"]["pre"]["text"], "open and seats > 0")
        self.assertEqual(acts["book"]["post"]["text"], "next.seats == seats - 1")
        self.assertEqual(acts["book"]["writes"], ["seats"])
        self.assertEqual(acts["book"]["frame"], ["open"])
        self.assertEqual(acts["close"]["role"], "env")
        self.assertEqual(doc["forbid"][0]["kind"], "invariant")

    def test_export_to_file_prints_scope(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "c.json"
            p = _cli(str(SPEC_PATH), "--export-contracts", str(out))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(p.stdout.startswith("[conformance] Result: EXPORTED (3 action contract(s)"))
            self.assertIn("[xiryu] Scope: ", p.stdout)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["schema"], "xiryu-contracts/v1")

    def test_exported_ast_is_the_spec_relation(self):
        """Evaluate the exported pre/post ASTs on every state pair and compare with the spec's own semantics."""
        doc = json.loads(_cli(str(SPEC_PATH), "--export-contracts", "-").stdout)
        spec = cf.tr._load_spec(SPEC, EX, "booking.xry")
        doms = [[False, True] if d.kind == "bool" else list(d.values) for d in spec.decls]
        names = [d.name for d in spec.decls]
        states = [dict(zip(names, c)) for c in itertools.product(*doms)]
        by_name = {a.name: a for a in spec.actions}
        checked = 0
        for a in doc["actions"]:
            act = by_name[a["name"]]
            for s in states:
                self.assertEqual(_eval_json(a["pre"]["ast"], s, None), domain_tv._eval_a(act.guard, s, None))
                for s2 in states:
                    self.assertEqual(_eval_json(a["post"]["ast"], s, s2), domain_tv._eval_a(act.effect, s, s2))
                    checked += 1
        self.assertGreater(checked, 0)
        for item, ast in zip(doc["init"], spec.inits):
            for s in states:
                self.assertEqual(_eval_json(item["ast"], s, None), domain_tv._eval_a(ast, s, None))



# ------------------------------------------------------------------ maps (Issue #119)
# Every expected value below is enumerated by hand from the unexpanded spec text; the product's
# name tables are never used to build an expectation.
MAP_SPEC = """\
mode bmc
steps 4
# lock table
#: Lock table.
map locked : alice | bob -> bool = false
set seen : 1..2 = {2}
var busy
init not busy
#: Take a lock.
#: x.conformance.role: env
action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy
#: Release.
#: x.conformance.role: internal
action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy
forbid locked[alice] and locked[bob]
"""
MAP_VARS = ["locked[alice]", "locked[bob]", "seen[1]", "seen[2]", "busy"]
MAP_ACTIONS = ["lock(alice)", "lock(bob)", "unlock(alice)", "unlock(bob)"]


def _lit(var, positive=True):
    j = {"var": var, "next": False}
    return j if positive else {"not": j}


class MapContractExportTest(unittest.TestCase):
    def export(self, text: str = MAP_SPEC) -> dict:
        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "locks.xry"
            spec.write_text(text, encoding="utf-8")
            p = _cli(str(spec), "--export-contracts", "-")
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)

    def test_names_lines_roles_and_default_inits(self):
        doc = self.export()
        self.assertEqual([v["name"] for v in doc["variables"]], MAP_VARS)
        self.assertEqual(
            [(i["text"], i["line"], i.get("default_of"), i["ast"]) for i in doc["init"]],
            [
                ("not busy", 8, None, _lit("busy", False)),
                ("map locked : alice | bob -> bool = false", 5, "locked", _lit("locked[alice]", False)),
                ("map locked : alice | bob -> bool = false", 5, "locked", _lit("locked[bob]", False)),
                ("set seen : 1..2 = {2}", 6, "seen", _lit("seen[1]", False)),
                ("set seen : 1..2 = {2}", 6, "seen", _lit("seen[2]")),
            ],
        )
        got = {a["name"]: (a["role"], a["line"], a["template"], a["binding"], a["pre"]["text"], a["writes"],
                           a["reads"], a["frame"]) for a in doc["actions"]}
        lock_pre = "not locked[k] and not busy"
        unlock_pre = "locked[k]"
        self.assertEqual(list(got), MAP_ACTIONS)
        self.assertEqual(got, {
            "lock(alice)": ("env", 11, "lock", {"k": "alice"}, lock_pre, ["locked[alice]", "busy"],
                            ["locked[alice]", "busy"], ["locked[bob]", "seen[1]", "seen[2]"]),
            "lock(bob)": ("env", 11, "lock", {"k": "bob"}, lock_pre, ["locked[bob]", "busy"],
                          ["locked[bob]", "busy"], ["locked[alice]", "seen[1]", "seen[2]"]),
            "unlock(alice)": ("internal", 14, "unlock", {"k": "alice"}, unlock_pre, ["locked[alice]", "busy"],
                              ["locked[alice]"], ["locked[bob]", "seen[1]", "seen[2]"]),
            "unlock(bob)": ("internal", 14, "unlock", {"k": "bob"}, unlock_pre, ["locked[bob]", "busy"],
                            ["locked[bob]"], ["locked[alice]", "seen[1]", "seen[2]"]),
        })
        self.assertEqual([(f["text"], f["line"]) for f in doc["forbid"]], [("locked[alice] and locked[bob]", 15)])
        self.assertNotIn("@", json.dumps({k: v for k, v in doc.items() if k not in ("assurance", "semantics")}))

    def test_exported_relations_per_public_name(self):
        """Evaluate each instance's AST on every state pair against a hand-written relation."""
        doc = self.export()
        acts = {a["name"]: a for a in doc["actions"]}
        states = [dict(zip(MAP_VARS, c)) for c in itertools.product([False, True], repeat=len(MAP_VARS))]

        def same(s, s2, keep):
            return all(s[v] == s2[v] for v in keep)

        for key, other in (("alice", "bob"), ("bob", "alice")):
            mine, theirs = f"locked[{key}]", f"locked[{other}]"
            frame = [theirs, "seen[1]", "seen[2]"]
            rel = {
                f"lock({key})": (lambda s, m=mine: not s[m] and not s["busy"],
                                 lambda s, s2, m=mine, f=frame: s2[m] and s2["busy"] and same(s, s2, f)),
                f"unlock({key})": (lambda s, m=mine: s[m],
                                   lambda s, s2, m=mine, f=frame: not s2[m] and not s2["busy"] and same(s, s2, f)),
            }
            for name, (pre, post) in rel.items():
                with self.subTest(action=name):
                    for s in states:
                        self.assertEqual(_eval_json(acts[name]["pre"]["ast"], s, None), pre(s))
                        for s2 in states:
                            self.assertEqual(_eval_json(acts[name]["post"]["ast"], s, s2), post(s, s2))

    def test_role_is_not_defaulted_without_annotation(self):
        doc = self.export(MAP_SPEC.replace("#: Release.\n#: x.conformance.role: internal\n", ""))
        self.assertEqual({a["name"]: a["role"] for a in doc["actions"]},
                         {"lock(alice)": "env", "lock(bob)": "env", "unlock(alice)": "input", "unlock(bob)": "input"})

    def test_include_and_int_keys(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "decls.xry").write_text("map n : -1..0 -> 0..1 = 1\n", encoding="utf-8")
            spec = Path(td) / "main.xry"
            spec.write_text("mode bmc\nsteps 2\ninclude decls.xry\ninit n[0] == 1\n"
                            "action dec(k in n): n[k] == 1 => next.n[k] == 0\nforbid false\n", encoding="utf-8")
            p = _cli(str(spec), "--export-contracts", "-")
            self.assertEqual(p.returncode, 0, p.stderr)
            doc = json.loads(p.stdout)
        self.assertEqual([v["name"] for v in doc["variables"]], ["n[-1]", "n[0]"])
        self.assertEqual([(i["file"], i["line"], i.get("default_of")) for i in doc["init"]],
                         [("main.xry", 4, None), ("decls.xry", 1, "n"), ("decls.xry", 1, "n")])
        self.assertEqual([(a["name"], a["file"], a["line"], a["binding"]) for a in doc["actions"]],
                         [("dec(-1)", "main.xry", 5, {"k": -1}), ("dec(0)", "main.xry", 5, {"k": 0})])


MAP_OBS = """\
schema = "xiryu-obs/v1"
[map]
"locked[alice]" = "$.locks.alice"
"locked[bob]" = "$.locks.bob"
"seen[1]" = "$.seen.one"
"seen[2]" = "$.seen.two"
busy = "$.busy"
"""

# A fake implementation of MAP_SPEC. Every request line it receives is appended to argv[2].
_MAP_IMPL = textwrap.dedent(r"""
    import json, sys
    MODE, LOG = sys.argv[1], sys.argv[2]
    ENV = {"correct": ["lock(alice)", "lock(bob)"], "internal_env": ["@a0.0"], "unknown_env": ["lock(carol)"],
           "template_env": ["lock"], "wrong_key": ["lock(alice)", "lock(bob)"],
           "parallel": ["lock(alice)", "lock(bob)"]}[MODE]
    st = {}
    def reset():
        st.clear(); st.update({"locks": {"alice": False, "bob": False}, "seen": {"one": False, "two": True},
                               "busy": False})
    def fire(action):
        name, key = action.rstrip(")").split("(")
        if MODE == "wrong_key" and name == "lock":
            key = {"alice": "bob", "bob": "alice"}[key]
        if name == "lock" and not st["locks"][key] and not st["busy"]:
            st["locks"][key] = True; st["busy"] = True; return "applied"
        if name == "unlock" and st["locks"][key]:
            st["locks"][key] = False; st["busy"] = False; return "applied"
        return "rejected"
    for line in sys.stdin:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
        req = json.loads(line)
        if req["op"] == "handshake":
            out = {"protocol": "xiryu-stdio/v1", "env": ENV, "parallel": MODE == "parallel"}
        elif req["op"] == "reset":
            reset(); out = {"state": st}
        elif req["op"] == "parallel":
            out = {"results": [{"outcome": fire(a)} for a in req["actions"]], "state": st}
        else:
            out = {"outcome": fire(req["action"]), "state": st}
        sys.stdout.write(json.dumps(out) + "\n"); sys.stdout.flush()
""")


class MapStdioTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        (self.tmp / "locks.xry").write_text(MAP_SPEC, encoding="utf-8")
        (self.tmp / "obs.toml").write_text(MAP_OBS, encoding="utf-8")
        (self.tmp / "impl.py").write_text(_MAP_IMPL, encoding="utf-8")
        self.log = self.tmp / "wire.jsonl"

    def tearDown(self):
        self._td.cleanup()

    def run_mode(self, mode: str, *extra: str) -> subprocess.CompletedProcess[str]:
        return _cli(str(self.tmp / "locks.xry"), str(self.tmp / "obs.toml"),
                    "--cmd", _cmd(sys.executable, self.tmp / "impl.py", mode, self.log), "--json", *extra)

    def wire(self) -> list[dict]:
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()]

    def test_round_trip_in_public_names(self):
        p = self.run_mode("correct", "--episodes", "6", "--depth", "6")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rep = json.loads(p.stdout)
        self.assertEqual(rep["status"], "CONFORMS")
        wire = self.wire()
        self.assertEqual(wire[0]["actions"], [
            {"name": "lock(alice)", "role": "env"}, {"name": "lock(bob)", "role": "env"},
            {"name": "unlock(alice)", "role": "internal"}, {"name": "unlock(bob)", "role": "internal"},
        ])
        steps = [r["action"] for r in wire if r["op"] == "step"]
        self.assertTrue(steps)
        self.assertTrue(set(steps) <= set(MAP_ACTIONS), steps)
        self.assertNotIn("@", "".join(json.dumps(r) for r in wire))
        # Per public name: the report's counts are exactly the requests sent under that name.
        self.assertEqual(rep["roles"], {"lock(alice)": "env", "lock(bob)": "env",
                                        "unlock(alice)": "internal", "unlock(bob)": "internal"})
        self.assertEqual(rep["handshake"]["env"], ["lock(alice)", "lock(bob)"])
        self.assertEqual(rep["undriven_env"], [])
        self.assertEqual({a: c["attempted"] for a, c in rep["coverage"]["actions"].items()},
                         {a: steps.count(a) for a in MAP_ACTIONS})
        self.assertEqual(sum(c["applied"] for c in rep["coverage"]["actions"].values()), rep["stats"]["applied"])

    def test_parallel_requests_and_pairs_in_public_names(self):
        p = self.run_mode("parallel", "--episodes", "6", "--depth", "4", "--parallel-rate", "1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rep = json.loads(p.stdout)
        fired = [tuple(r["actions"]) for r in self.wire() if r["op"] == "parallel"]
        self.assertTrue(fired)
        self.assertTrue(all(set(f) <= set(MAP_ACTIONS) for f in fired), fired)
        pairs = {tuple(x["pair"]): x["fired"] for x in rep["coverage"]["parallel_pairs"]}
        self.assertTrue(all(set(k) <= set(MAP_ACTIONS) for k in pairs), pairs)
        self.assertEqual({k: v for k, v in pairs.items() if v}, {k: fired.count(k) for k in set(fired)})

    def test_wrong_key_is_a_violation_reported_in_public_names(self):
        p = self.run_mode("wrong_key", "--episodes", "4", "--depth", "4")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        v = json.loads(p.stdout)["violation"]
        self.assertEqual(v["reason_code"], "EFFECT_MISMATCH")
        last = v["log"][-1]
        self.assertIn(last["action"], ("lock(alice)", "lock(bob)"))
        # The implementation locked the other key: the observed state, per public name, is exactly that.
        other = "bob" if last["action"] == "lock(alice)" else "alice"
        self.assertEqual(v["observed"], {"locked[alice]": other == "alice", "locked[bob]": other == "bob",
                                         "seen[1]": False, "seen[2]": True, "busy": True})
        self.assertIn(f"`{last['action']}` effect", v["detail"])
        self.assertTrue(all(set(s) == set(MAP_VARS) for s in v["prev_belief_sample"]))

    def test_unresolvable_env_names_are_protocol_errors(self):
        for mode, name in (("internal_env", "@a0.0"), ("unknown_env", "lock(carol)"), ("template_env", "lock")):
            with self.subTest(mode=mode):
                p = self.run_mode(mode)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn(f"`env` names {name}, which are not env-role spec actions", p.stderr)

    def test_obs_names_cells_publicly(self):
        obs = self.tmp / "obs.toml"
        obs.write_text(MAP_OBS.replace('"locked[alice]"', '"@0.0"'), encoding="utf-8")
        p = self.run_mode("correct")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("undeclared abstract variable '@0.0'", p.stderr)
        obs.write_text(MAP_OBS.replace('"locked[bob]" = "$.locks.bob"\n', ""), encoding="utf-8")
        p = self.run_mode("correct")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("neither mapped nor `hidden`: locked[bob]", p.stderr)


# Issue #119 Phase 1b: the same contract written with quantifiers (lock also requires every lock free).
Q_MAP_SPEC = MAP_SPEC.replace(
    "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy",
    "action lock(k in locked): forall(j in locked: not locked[j]) and not busy => next.locked[k] and next.busy "
    "and forall(j in seen: unchanged(seen[j]))").replace(
    "forbid locked[alice] and locked[bob]", "forbid count(j in locked: locked[j]) == 2")


class QuantifiedMapStdioTest(MapStdioTest):
    """Every MapStdioTest case against Q_MAP_SPEC: the fake implementation conforms to it too."""

    def setUp(self):
        super().setUp()
        self.assertNotEqual(Q_MAP_SPEC, MAP_SPEC)
        (self.tmp / "locks.xry").write_text(Q_MAP_SPEC, encoding="utf-8")


class QuantifiedMapContractExportTest(unittest.TestCase):
    def test_expanded_relations_in_public_names(self):
        doc = MapContractExportTest.export(self, Q_MAP_SPEC)
        self.assertNotIn("@", json.dumps({k: v for k, v in doc.items() if k not in ("assurance", "semantics")}))
        acts = {a["name"]: a for a in doc["actions"]}
        self.assertEqual(acts["lock(alice)"]["pre"]["text"], "forall(j in locked: not locked[j]) and not busy")
        # `unchanged(seen[j])` reads seen[j] in every copy.
        self.assertEqual(acts["lock(alice)"]["reads"], ["locked[alice]", "locked[bob]", "seen[1]", "seen[2]", "busy"])
        self.assertEqual([f["text"] for f in doc["forbid"]], ["count(j in locked: locked[j]) == 2"])
        states = [dict(zip(MAP_VARS, c)) for c in itertools.product([False, True], repeat=len(MAP_VARS))]
        for s in states:
            self.assertEqual(_eval_json(doc["forbid"][0]["ast"], s, None), s["locked[alice]"] and s["locked[bob]"])
        for key, other in (("alice", "bob"), ("bob", "alice")):
            a = acts[f"lock({key})"]
            for s in states:
                self.assertEqual(_eval_json(a["pre"]["ast"], s, None),
                                 not s["locked[alice]"] and not s["locked[bob]"] and not s["busy"])
                for s2 in states:
                    want = (s2[f"locked[{key}]"] and s2["busy"]
                            and all(s[v] == s2[v] for v in (f"locked[{other}]", "seen[1]", "seen[2]")))
                    self.assertEqual(_eval_json(a["post"]["ast"], s, s2), want)


class MapNamesFromCompilerTablesTest(unittest.TestCase):
    """Names, parameters and keys come from the compiler's tables, not from re-reading the text."""

    def test_binding_with_tabs_and_spaces(self):
        for header in ("lock(k\tin\tlocked)", "lock (k  in  locked)", "lock( k in locked )"):
            with self.subTest(header=header), tempfile.TemporaryDirectory() as td:
                spec = Path(td) / "s.xry"
                spec.write_text(f"mode bmc\nsteps 1\nmap locked : alice | bob -> bool\n#: x.conformance.role: env\n"
                                f"action {header}: not locked[k] => next.locked[k]\nforbid false\n", encoding="utf-8")
                p = _cli(str(spec), "--export-contracts", "-")
                self.assertEqual(p.returncode, 0, p.stderr)
                acts = json.loads(p.stdout)["actions"]
                self.assertEqual([(a["name"], a["template"], a["binding"], a["role"], a["line"]) for a in acts],
                                 [("lock(alice)", "lock", {"k": "alice"}, "env", 5),
                                  ("lock(bob)", "lock", {"k": "bob"}, "env", 5)])

    def test_annotations_with_tabs(self):
        import annotation_reader

        text = ("mode bmc\nsteps 1\n#: Locks.\nmap locked\t:\talice | bob -> bool\n#: Take.\n"
                "action lock\t(k\tin\tlocked): not locked[k] => next.locked[k]\nforbid false\n")
        pub = cf.bc.parse_spec(text).public_names
        anns = annotation_reader.read_xry_annotations(text)
        self.assertEqual({pub[k]: a.doc_label for k, a in anns.by_var.items()},
                         {"locked[alice]": "Locks.", "locked[bob]": "Locks."})
        self.assertEqual({pub[k]: a.doc_label for k, a in anns.by_action.items()},
                         {"lock(alice)": "Take.", "lock(bob)": "Take."})
        # `map<TAB>` is not a declaration for the compiler, so it is not an annotation target either.
        with self.assertRaises(cf.bc.XrySpecError):
            annotation_reader.read_xry_annotations(text.replace("map locked", "map\tlocked"))

ENUM_SPEC = "mode bmc\nsteps 1\nmap m : a -> idle | busy = idle\naction go(k in m): m[k] == idle => next.m[k] == busy\nforbid false\n"
ENUM_OBS = 'schema = "xiryu-obs/v1"\n[map]\n"m[a]" = "$.x"\n'


class ObsMessagesUsePublicNamesTest(unittest.TestCase):
    """Projection messages name cells publicly at the point the name is inserted, and show the
    implementation's raw JSON (values and keys) as is, even when it looks like an internal name."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        (self.tmp / "s.xry").write_text(ENUM_SPEC, encoding="utf-8")
        (self.tmp / "obs.toml").write_text(ENUM_OBS, encoding="utf-8")
        self.sc = _Scripted(self.tmp)

    def tearDown(self):
        self._td.cleanup()

    def conformance(self, state):
        plan = {"handshake": [{"protocol": "xiryu-stdio/v1"}], "reset": [{"state": state}],
                "step": [{"outcome": "rejected", "state": state}]}
        return _cli(str(self.tmp / "s.xry"), str(self.tmp / "obs.toml"), "--cmd", _cmd(*self.sc.argv(plan)),
                    "--episodes", "1", "--depth", "1", "--json")

    def trace_refine(self, state):
        trace = self.tmp / "t.json"
        trace.write_text(json.dumps({"steps": [{"state": state}]}), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "trace", "refine", str(self.tmp / "s.xry"),
                               str(self.tmp / "obs.toml"), str(trace), "--json"],
                              cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=120)

    @staticmethod
    def detail(p) -> str:
        rep = json.loads(p.stdout)
        if "violation" in rep:
            return rep["violation"]["detail"]
        return json.dumps(rep["traces"], ensure_ascii=False)

    def test_raw_value_that_looks_internal_is_shown_as_is(self):
        for name, run in (("conformance", self.conformance), ("trace refine", self.trace_refine)):
            with self.subTest(command=name):
                p = run({"x": "@0.0"})
                self.assertEqual(p.returncode, 5, p.stdout + p.stderr)
                d = self.detail(p)
                self.assertIn("m[a]: value '@0.0' is outside", d)
                self.assertNotIn("'m[a]' is outside", d)

    def test_raw_key_that_looks_internal_is_shown_as_is(self):
        for name, run in (("conformance", self.conformance), ("trace refine", self.trace_refine)):
            with self.subTest(command=name):
                p = run({"x": "idle", "@0.0": 1})
                self.assertEqual(p.returncode, 5, p.stdout + p.stderr)
                d = self.detail(p)
                self.assertIn("@0.0", d)
                self.assertNotIn("m[a]", d)

    def test_type_error_names_the_cell_publicly(self):
        for name, run in (("conformance", self.conformance), ("trace refine", self.trace_refine)):
            with self.subTest(command=name):
                p = run({"x": True})
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("map m[a]: type error: m[a]: expected an enum value (string), got bool", p.stderr)
                self.assertNotIn("@0.0", p.stderr)

if __name__ == "__main__":
    unittest.main()
