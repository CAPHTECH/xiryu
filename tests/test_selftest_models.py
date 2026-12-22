"""Independent finite tables for lowering, refinement and negative controls."""
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from helpers import REPO
from native_cli import run_native

sys.path.insert(0, str(REPO / "selftest"))
from model import ROOT, compile_flow, replay, state
import domain_tv

REF = ROOT / "refinement"


class Compiler(unittest.TestCase):
    def compare(self, text):
        a, b = compile_flow(text)
        states = list(product(("idle", "active"), (False, True), range(4)))
        values = {s: dict(state(s[0], started=s[1]), cnt_retries=s[2]) for s in states}
        actions = {act.name: act for act in a.actions}
        self.assertEqual(set(actions), {"act_start", "act_stage", "act_retry"})
        self.assertEqual({t.label for t in b.transitions}, {"start", "stage", "retry"})
        for key, current in values.items():
            phase, started, n = key
            initial = key == ("idle", False, 0)
            bad = n > 2 or (n > 0 and not started)
            self.assertEqual(all(domain_tv._eval_a(e, current, None) for e in a.inits), initial, key)
            self.assertEqual(domain_tv.eval_b(b.init, current, None), initial, key)
            self.assertEqual(any(domain_tv._eval_a(e, current, None) for e in a.forbids), bad, key)
            self.assertEqual(domain_tv.eval_b(b.bad, current, None), bad, key)
            expected = {
                "start": {("active", True, n)} if phase == "idle" else set(),
                "stage": {("active", started, n)} if phase == "idle" else set(),
                "retry": {("active", True, n + 1)} if phase == "active" and started and n < 2 else set(),
            }
            for t in b.transitions:
                act = actions[t.name]
                expressions = [*a.transitions, act.guard, act.effect]
                left = {k for k, v in values.items() if all(
                    domain_tv._eval_a(e, current, v) for e in expressions)}
                right = {k for k, v in values.items() if domain_tv.eval_b(t.rel, current, v)}
                self.assertEqual(left, expected[t.label], f"core {key} {t.label}")
                self.assertEqual(right, expected[t.label], f"semantics {key} {t.label}")

    def test_guard_mutations(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "audit.json"
            p = run_native(["meta", "--domain", "workflow", "--strict", "--verify-mutants-tv",
                            "--json-out", path, ROOT / "compiler/retries.dsl"])
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            report = json.loads(path.read_bytes())
            self.assertEqual(report["base_status"], "VERIFIED")
            rows = report["weakening_mutants"]
            for change in ("drop when", "drop guard conjunct: started", "drop guard conjunct: retries < 2"):
                row, = [r for r in rows if r["label"].endswith(f"[{change}]")]
                self.assertEqual((row["status"], row["raw_status"]), ("CAUGHT", "VIOLATION"), row)

    def test_table(self):
        text = (ROOT / "compiler/retries.dsl").read_text()
        self.compare(text)
        for mutant in (text.replace("< 2", "< 1"), text.replace(" inc retries", "")):
            with self.assertRaisesRegex(AssertionError, "core .*retry"):
                self.compare(mutant)
        self.compare(text)


class Refinement(unittest.TestCase):
    def test_refine(self):
        design = (REF / "design.dsl").read_text()
        mapping = (REF / "map.txt").read_text()
        abstract = {"created": "pending", "waiting": "pending", "approved": "authorized", "paid": "captured"}
        allowed = {("pending", "authorized"), ("authorized", "captured")}
        edges = [("created", "waiting"), ("waiting", "approved"), ("approved", "paid")]
        for source, dest in edges:
            pair = abstract[source], abstract[dest]
            self.assertTrue(pair[0] == pair[1] or pair in allowed)
        with tempfile.TemporaryDirectory() as d:
            spec, path = Path(d) / "design.dsl", Path(d) / "map.txt"

            def run(text, rules=mapping):
                spec.write_text(text)
                path.write_text(rules)
                return run_native(["refine", "--domain", "workflow", spec, REF / "requirements.dsl", path])

            def check_step(p):
                self.assertEqual((p.returncode, p.stdout.splitlines()[0]),
                                 (1, "REFINEMENT VIOLATION: Step(collect)"), "missed illegal capture")
                src, before, dest, after = [json.loads(line.split(" = ")[1])["state"]
                                             for line in p.stdout.splitlines()[1:5]]
                self.assertEqual((src, dest), ("waiting", "paid"))
                self.assertEqual((before, after), (abstract[src], abstract[dest]))
                self.assertNotEqual(before, after)
                self.assertNotIn((before, after), allowed)

            good = run(design)
            self.assertEqual((good.returncode, good.stdout.strip()), (0, "REFINES"))
            check_step(run(design.replace("collect: approved", "collect: waiting")))
            with self.assertRaisesRegex(AssertionError, "missed illegal capture"):
                check_step(good)
            init = run(design.replace("initial created", "initial approved"))
            self.assertEqual(init.returncode, 1)
            self.assertIn("REFINEMENT VIOLATION: Init", init.stdout)
            self.assertIn('map(s) = {"state": "authorized"}', init.stdout)
            self.assertEqual(run(design, mapping.replace("-> pending", "-> authorized")).returncode, 1)
            self.assertEqual(run(design, "state := (").returncode, 2)
            self.assertEqual(run(design).returncode, 0)


class Models(unittest.TestCase):
    def test_reachability(self):
        paths = {
            "attribution": ["reject", "accept"],
            "pipeline": ["parse -> solve -> accept_first -> accept_second -> finish",
                         "parse -> solve -> witness", "bad_input", "parse -> bad_protocol",
                         "parse -> solve -> reject_first", "parse -> solve -> accept_first -> reject_second"],
            "mutation": ["prepare -> measure -> suggest -> verify -> choose",
                         "prepare -> measure -> suggest -> uncertain"],
            "feedback": ["sample -> reference -> confirm -> repeat -> publish",
                         "sample -> reference -> confirm -> repeat -> reject",
                         "sample -> reference -> confirm -> disable", "diagnose -> rank -> review"],
            "sdk": ["collect -> normal -> read_next", "collect -> one_retry -> read_stopped",
                    "collect -> absent", "collect -> malformed", "collect -> coverage",
                    "collect -> env", "collect -> projection", "collect -> version", "collect -> timeout"],
            "verdict": ["safe", "unsafe", "bad_input", "empty", "cti", "bad_proof", "true_theorem",
                        "false_theorem", "missing", "normal", "one_retry", "unavailable",
                        "env", "coverage", "projection"],
        }
        for area, sequences in paths.items():
            spec = ROOT / area / "requirements.dsl"
            caps = [arg for seq in sequences for arg in ("--capability", seq)]
            for cmd in (["check"], ["capability", *caps]):
                p = run_native([*cmd, "--domain", "workflow", spec])
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_bypasses(self):
        with tempfile.TemporaryDirectory() as d:
            spec = Path(d) / "changed.dsl"
            source = (ROOT / "pipeline/requirements.dsl").read_text()
            spec.write_text(source.replace("finish: certified", "finish: solving"))
            p = run_native(["check", "--domain", "workflow", spec])
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("VIOLATION", p.stdout)
            source = (ROOT / "conformance/requirements.dsl").read_text()
            spec.write_text(source.replace("ready ->", "violated ->"))
            p = run_native(["capability", "--domain", "workflow", "--capability", "run_normal", spec])
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("UNSATISFIED", p.stdout)
            source = (ROOT / "feedback/requirements.dsl").read_text()
            for before, after in [("set rechecked, exported", "set exported"),
                                  ("set review_needed", "set review_needed, credited"),
                                  ("set independent, disjoint, fixed_order", "set independent, disjoint")]:
                with self.subTest(bypass=before):
                    spec.write_text(source.replace(before, after))
                    p = run_native(["check", "--domain", "workflow", spec])
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("VIOLATION", p.stdout)

    def test_sdk_mutants(self):
        def snap(name, calls):
            return dict(state(name), cnt_calls=calls)

        initial = snap("idle", 0)
        collect = ("collect", snap("collected", 0))
        stopped = ("one_retry", snap("stopped", 1))
        good = [collect, stopped, ("read_stopped", snap("stopped", 1))]
        replay("sdk", initial, good)
        for action, trace in [
            ("collect", [("collect", snap("collected", 1))]),
            ("one_retry", [collect, ("one_retry", snap("passed", 1))]),
            ("read_stopped", [collect, stopped, ("read_stopped", snap("stopped", 2))]),
        ]:
            with self.assertRaisesRegex(AssertionError, "sdk: " + action):
                replay("sdk", initial, trace)
        replay("sdk", initial, good)


if __name__ == "__main__":
    unittest.main()
