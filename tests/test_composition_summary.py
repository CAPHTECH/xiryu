"""#520. Join the exact two protocol replays to the generated differences."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from helpers import EXAMPLES, requires_cadical, requires_kernel
from native_cli import run_native


DRIVER = """
from stdio_driver import serve
mode = sys.argv[1]
state = {}
def reset():
    state['v_reserved'] = mode == 'full'
def step(action):
    if mode == 'error' or (mode == 'late_error' and action == 'v_reserve'):
        return 'error', 'service unavailable'
    if mode == 'invalid':
        state['extra'] = True
    if action == 'v_reserve' or (action == 'v_rush' and mode in ('model', 'late_error')):
        state['v_reserved'] = True
    elif action == 'v_release' and mode == 'old':
        state['v_reserved'] = False
    else:
        return 'rejected', None
    return 'applied', None
serve(reset, step, state.copy)
"""
FAILED = "CONFORMANCE_VIOLATED"
CONTINUE = "--continue-on-violation"


@requires_cadical
@requires_kernel
class CompositionSummary(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.pair = self.root / "pair"
        self.driver = self.root / "driver.py"
        adapter = EXAMPLES / "conformance/payment"
        self.driver.write_text(f"import sys\nsys.path.insert(0, {str(adapter)!r})\n" + DRIVER)

    def generate(self, initial=False, refusals=True):
        src = (EXAMPLES / "composition/stock.xry").read_text()
        src = src.replace("forbid false", "action rush: false => next.reserved\nforbid false")
        new = (src.replace("init not reserved", "init reserved") if initial else
               src.replace("rush: false", "rush: not reserved").replace("release: reserved", "release: false"))
        for name, body in (("old", src), ("model", new)):
            (self.root / f"{name}.xry").write_text(body)
            (self.root / f"{name}.json").write_text(json.dumps(
                dict(components={"v": f"{name}.xry"}, require=["v.reserve"])))
        p = run_native(["test", "plan", "generate", "--compose", self.root/"model.json",
                        "--against", self.root/"old.json", "--observe", "v", "--cover-differences",
                        "--out", self.pair, *(["--refusals"] if refusals else [])])
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def replay(self, side, driver, code, *flags):
        d = self.pair / side
        cmd = shlex.join([sys.executable, "-B", str(self.driver), driver])
        report = self.root / (side + "-report.json")
        p = run_native(["conformance", "--domain", "protocol", d/"model.dsl", d/"obs.toml",
                        "--plan", d/"plan.json", "--cmd", cmd, "--json-out", report, *flags])
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return report

    def summary(self, old, model, code=0):
        p = run_native(["test", "plan", "summarize", self.pair, old, model])
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        if code == 2:
            self.assertFalse(p.stdout)
            self.assertTrue(p.stderr)
            return
        d = json.loads(p.stdout)
        self.assertEqual(d["schema"], "xiryu-compose-summary/v1")
        self.assertEqual(d["result"], {0: "CONFORMS", 1: FAILED, 3: "INCOMPLETE", 5: "INVALID_TRACE"}[code])
        return d

    def test_each_difference_retains_its_witness_and_pair_of_results(self):
        suite = self.generate()
        self.assertEqual(json.loads((self.pair/"suite.json").read_text()), suite)
        old = self.replay("old", "old", 0)
        model = self.replay("model", "model", 0, CONTINUE)
        self.driver.unlink()
        snapshot = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        r = self.summary(old, model)
        self.assertEqual((r["owners"], r["case_count"], r["difference_count"]), (["v"], 2, 4))
        self.assertEqual(r["counts"]["CONFORMS"], 4)
        expected = [(c["id"], d["only_in"], d["witness"]) for c in suite["cases"] for d in c["differences"]]
        self.assertEqual([(d["case_id"], d["only_in"], d["witness"]) for d in r["differences"]], expected)
        for d in r["differences"]:
            self.assertEqual((d["result"], d["old"]["status"], d["model"]["status"]), ("CONFORMS", "PASS", "PASS"))
        self.assertEqual(snapshot, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_default_stop_and_continued_violations(self):
        self.generate()
        model = self.replay("model", "model", 0)
        r = self.summary(self.replay("old", "model", 1), model, 1)
        self.assertEqual((r["counts"][FAILED], r["counts"]["INCOMPLETE"]), (2, 2))
        a, _, b, _ = r["differences"]
        self.assertEqual((a["old"]["reason"], a["old"]["failure_step"]), ("GUARD_FALSE", 1))
        self.assertEqual((b["result"], b["old"]["status"]), ("INCOMPLETE", "NOT_RUN"))
        r = self.summary(self.replay("old", "model", 1, CONTINUE), model, 1)
        self.assertEqual(r["counts"][FAILED], 4)
        last = r["differences"][-1]["old"]
        self.assertEqual((last["reason"], last["failure_step"], last["failure_action"]),
                         ("ENABLED_REJECTED", 2, "v_release"))

    def test_coverage_and_invalid_trace_take_precedence(self):
        self.generate(refusals=False)
        model = self.replay("model", "model", 0)
        r = self.summary(self.replay("old", "old", 3, "--require-action-coverage"), model, 3)
        self.assertEqual(r["counts"]["CONFORMS"], 2)
        self.assertEqual(r["old"], "COVERAGE_INSUFFICIENT")
        r = self.summary(self.replay("old", "invalid", 5, CONTINUE), self.replay("model", "old", 1), 5)
        self.assertEqual(r["differences"][0]["result"], "INVALID_TRACE")
        self.assertEqual(r["differences"][1]["result"], "INCOMPLETE")

    def test_reset_differences_are_one_case(self):
        self.generate(initial=True)
        model = self.replay("model", "full", 0)
        r = self.summary(self.replay("old", "old", 0), model)
        self.assertEqual((r["case_count"], r["counts"]["CONFORMS"]), (1, 2))
        r = self.summary(self.replay("old", "full", 1), model, 1)
        self.assertEqual(r["differences"][0]["old"]["failure_step"], 0)

    def test_terminal_implementation_error_after_local_failure(self):
        self.generate()
        model = self.replay("model", "model", 0)
        for flags in ([], [CONTINUE]):
            old = self.replay("old", "error", 1, *flags)
            r = self.summary(old, model, 1)
            self.assertEqual(r["differences"][0]["old"]["reason"], "IMPLEMENTATION_ERROR")
            self.assertEqual(r["differences"][-1]["old"]["status"], "NOT_RUN")
        old = self.replay("old", "late_error", 1, CONTINUE)
        r = self.summary(old, model, 1)
        self.assertEqual(r["differences"][0]["old"]["reason"], "GUARD_FALSE")
        self.assertEqual(r["differences"][-1]["old"]["reason"], "IMPLEMENTATION_ERROR")
        self.assertEqual(r["differences"][-1]["old"]["failure_action"], "v_reserve")
        doc = json.loads(old.read_bytes())
        doc["violation"].update(episode=0, reason_code="GUARD_FALSE")
        old.write_text(json.dumps(doc))
        self.summary(old, model, 2)

    def test_missing_coverage_cannot_be_turned_into_success(self):
        self.generate()
        old = self.replay("old", "old", 3, "--require-action-coverage")
        model = self.replay("model", "model", 0)
        doc = json.loads(old.read_bytes())
        self.assertEqual(doc["coverage"]["actions_never_applied"], ["v_rush"])
        doc.update(status="CONFORMS", exit_code=0)
        doc["coverage"]["actions_never_applied"] = []
        old.write_text(json.dumps(doc))
        self.summary(old, model, 2)
        doc["coverage"]["actions"]["v_rush"].update(applied=1, rejected=0)
        old.write_text(json.dumps(doc))
        self.summary(old, model, 2)

    def test_integer_enum_and_unrequested_external_action(self):
        for side, end in (("old", 1), ("model", 2)):
            (self.root/f"{side}.dsl").write_text(
                "mode bmc\nsteps 2\nint n 0..2\nenum phase = ready | done\ninit n == 0 and phase == ready\n"
                f"action go: n == 0 => next.n == {end} and next.phase == done\n"
                "action outside: phase == done => next.n == 0 and next.phase == ready\nforbid false\n")
            (self.root/f"{side}.json").write_text(json.dumps(dict(
                components={"v": dict(domain="protocol", spec=f"{side}.dsl")},
                require=["v.go"], external=["v.outside"])))
        p = run_native(["test", "plan", "generate", "--compose", self.root/"model.json",
                        "--against", self.root/"old.json", "--observe", "v", "--cover-differences",
                        "--out", self.pair])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.driver.write_text(f"import sys\nsys.path.insert(0, {str(EXAMPLES/'conformance/payment')!r})\n" + """
from stdio_driver import serve
s = {}
def step(name):
    s.update(v_n=int(sys.argv[1]), v_phase='done')
    return 'applied', None
serve(lambda: s.update(v_n=0, v_phase='ready'), step, s.copy)
""")
        paths = []
        for side, end in (("old", "1"), ("model", "2")):
            path = self.replay(side, end, 3, "--require-action-coverage")
            doc = json.loads(path.read_bytes())
            self.assertEqual(doc["coverage"]["actions_never_applied"], ["v_outside"])
            path.write_text(json.dumps(doc, sort_keys=True))
            paths.append(path)
        r = self.summary(*paths, code=3)
        self.assertEqual(r["counts"]["CONFORMS"], 2)

    def test_reject_wrong_pair_and_inconsistent_evidence(self):
        self.generate()
        old = self.replay("old", "old", 0)
        model = self.replay("model", "model", 0)
        self.summary(old, model)
        self.summary(model, old, 2)
        self.summary(model, model, 2)
        original = old.read_bytes()
        for edit in (lambda d: d.update(exit_code=1), lambda d: d.update(status=FAILED, exit_code=1),
                     lambda d: d["plan"].update(sha256="0"*64),
                     lambda d: d["plan"]["document"]["cases"].reverse(),
                     lambda d: d["plan"]["results"].reverse(),
                     lambda d: d["plan"]["results"].pop(),
                     lambda d: d["plan"]["results"][0].update(status="NOT_RUN", observations=[]),
                     lambda d: d["plan"]["results"][0]["observations"].pop(),
                     lambda d: d["plan"]["results"][0]["observations"][1].update(action="v_release"),
                     lambda d: d["plan"]["results"][0]["observations"][1].update(outcome="applied")):
            with self.subTest(edit=edit.__code__.co_firstlineno):
                d = json.loads(original)
                edit(d)
                old.write_text(json.dumps(d))
                self.summary(old, model, 2)
        old.write_bytes(b'{"status":"CONFORMS",' + original[1:])
        self.summary(old, model, 2)
        old.write_bytes(original)
        mapping = self.pair/"old/mapping.json"
        mapping.write_text(mapping.read_text().replace("v.rush", "v.reserve"))
        self.summary(old, model, 2)

    def test_missing_or_inconsistent_generation_record(self):
        self.generate()
        old = self.replay("old", "old", 0)
        model = self.replay("model", "model", 0)
        path = self.pair/"suite.json"
        src = path.read_bytes()
        for edit in (lambda d: d.update(difference_count=0),
                     lambda d: d["cases"][0]["differences"][0].update(only_in="other"),
                     lambda d: d["cases"][0]["differences"][0]["witness"][1]["state"].update({"v.reserved": True})):
            d = json.loads(src)
            edit(d)
            path.write_text(json.dumps(d))
            self.summary(old, model, 2)
        path.unlink()
        self.summary(old, model, 2)
