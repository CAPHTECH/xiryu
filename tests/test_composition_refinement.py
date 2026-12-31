"""#494, #496. CLI controls for Q1-Q6 of compose/refinement_spec.rs."""
import json
from pathlib import Path
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_xiryu

ROOT = REPO / "research" / "composition-abstraction"
SAFE = ROOT / "approved.json"
BAD = ROOT / "pending.json"
SCHEMA = "xiryu-compose-refinement/v1"
PATH = [["draft.submit"], ["site.publish"], ["draft.reject"]]


def compose(*args):
    return run_xiryu("compose", "--json", *map(str, args))


@requires_kernel
@requires_cadical
class CompositionRefinement(unittest.TestCase):
    def edited(self, **fields):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        doc = json.loads(SAFE.read_text())
        for component in doc["components"].values():
            component["spec"] = str((ROOT / component["spec"]).resolve())
        doc.update(fields)
        path = Path(tmp.name) / "model.json"
        path.write_text(json.dumps(doc))
        return path

    def refined(self, path, verdict):
        # Q2: check the existing concrete verdict and the new protocol together.
        code = 0 if verdict == "SAFE" else 1
        full = compose(path)
        actual = compose("--strategy=refine", path)
        for proc in (full, actual):
            self.assertEqual(proc.returncode, code, proc)
            doc = json.loads(proc.stdout)
            self.assertEqual((doc["result"], doc["exit_code"]), (verdict, code))
        self.assertEqual(doc["schema"], SCHEMA)
        self.assertEqual(doc["violations"], json.loads(full.stdout)["model"]["violations"])
        return doc

    def fallback(self, code, *args):
        # Q4-Q5: preserve the entire report, including any graph or errors.
        full = compose(*args)
        actual = compose("--strategy", "refine", *args)
        self.assertEqual(full.returncode, code, full)
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                         (code, full.stdout, full.stderr))

    def test_publication_guard_distinguishes_spurious_and_real(self):
        # #485: editing / submitted x offline / online. Refining draft
        # separates pending and approved, but still discards the style flag.
        safe = self.refined(SAFE, "SAFE")
        self.assertEqual(safe["round_states"], [4, 4])
        self.assertEqual(safe["splits"], [
            {"target": "rule:live_draft", "owner": "draft", "step": 2, "actions": PATH}
        ])
        self.assertEqual(safe["violations"], {})
        bad = self.refined(BAD, "VIOLATION")
        self.assertEqual((bad["round_states"], bad["splits"]), ([4], []))
        trace = bad["violations"]["live_draft"]
        self.assertEqual([s["actions"] for s in trace], [[]] + PATH)
        self.assertIs(trace[-1]["state"]["draft.styled"], False)
        self.assertEqual(trace[-1]["violations"], ["live_draft"])

    def test_a_real_violation_survives_rejection_of_another_path(self):
        path = self.edited(guards={"site.publish": {"draft.state": "approved"}})
        doc = self.refined(path, "VIOLATION")
        self.assertEqual(doc["splits"][0]["step"], 2)
        self.assertEqual([s["actions"] for s in doc["violations"]["live_draft"]],
                         [[], ["draft.submit"], ["draft.approve"], ["site.publish"], ["draft.reopen"]])

    def test_an_abstract_required_action_is_insufficient(self):
        guards = json.loads(SAFE.read_text())["guards"]
        guards["draft.reject"] = {"site.state": "offline"}
        path = self.edited(guards=guards, require=["site.publish"])
        self.assertEqual(self.refined(path, "SAFE")["splits"][0]["target"], "require:site.publish")
        guards["draft.approve"] = {"site.state": "online"}
        blocked = self.edited(guards=guards, require=["site.publish"])
        self.fallback(1, blocked)
        self.assertEqual(json.loads(compose(blocked).stdout)["result"], "BLOCKED")

    def test_compatibility(self):
        self.fallback(0, "--graph", SAFE)
        self.fallback(1, SAFE, BAD)
        self.fallback(3, "--max-tuples", 1, SAFE)
        self.fallback(3, "--depth", 0, BAD)
        self.fallback(0, self.edited(external=["site.publish"]))
        self.fallback(2, self.edited(initial={"draft.state": "approved"}))
        self.fallback(0, self.edited(forbid={}))
        for flags in [("--strategy=refine", "--incremental"), ("--incremental", "--strategy", "refine")]:
            proc = compose(*flags, SAFE)
            self.assertEqual((proc.returncode, proc.stdout), (2, ""))
        self.assertIn("refine", run_xiryu("compose", "--help").stdout)
        plain = run_xiryu("compose", "--strategy", "refine", str(BAD))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (1, "VIOLATION"))
        self.assertIn("refin", result_line(plain.stdout, "[xiryu] Scope: "))
        self.assertIn("draft.styled", plain.stdout)

    def test_auto_retries_tuple_limit_only(self):
        # Q6. At 14 tuples both concrete graphs cut off, but both
        # abstractions finish. The default-budget witnesses are checked above.
        budget = ("--max-tuples", 14)
        for path, code in [(SAFE, 0), (BAD, 1)]:
            with self.subTest(path=path):
                full = compose(*budget, path)
                self.assertEqual(full.returncode, 3)
                self.assertEqual(json.loads(full.stdout)["model"]["status"], "TupleLimit")
                expected = compose("--strategy=refine", *budget, path)
                self.assertEqual(expected.returncode, code)
                self.assertEqual(json.loads(expected.stdout)["schema"], SCHEMA)
                actual = compose("--strategy=auto", *budget, path)
                self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                                 (code, expected.stdout, expected.stderr))
        plain = run_xiryu("compose", "--strategy", "auto", "--max-tuples", "14", str(BAD))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (1, "VIOLATION"))
        self.assertIn("refin", result_line(plain.stdout, "[xiryu] Scope: "))

    def test_auto_keeps_full_outside_retry_scope(self):
        # Q6. Explicit refine can finish at depth 4, so this discriminates
        # the two cutoffs. At 15 tuples the approved graph already fits.
        self.assertEqual(compose("--strategy=refine", "--depth", 4, SAFE).returncode, 0)
        path = self.edited()
        budget = ("--max-tuples", 14)
        for code, args in [
            (0, ("--max-tuples", 15, SAFE)), (1, (BAD,)),
            (3, ("--depth", 4, SAFE)), (3, ("--max-tuples", 10, BAD)),
            (3, (*budget, "--graph", path)), (3, (*budget, SAFE, BAD)),
            (3, (*budget, self.edited(external=["site.publish"]))),
        ]:
            with self.subTest(args=args):
                full = compose(*args)
                self.assertEqual(full.returncode, code, full)
                actual = compose("--strategy=auto", *args)
                self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                                 (code, full.stdout, full.stderr))
        for opts in [("--incremental",), ("--incremental", "--strategy=auto")]:
            actual = compose(*opts, *budget, path)
            self.assertEqual((actual.returncode, actual.stdout), (3, compose(*budget, path).stdout))
        self.assertEqual(compose("--strategy=auto", *budget, path).returncode, 0)
        self.assertFalse((path.parent / ".xiryu-cache").exists())

    def test_auto_keeps_partial_evidence_if_retry_cannot_finish(self):
        # Q6. A real violation is already visible, but required reopen
        # cannot fire from editing. Do not promote a partial report.
        guards = json.loads(BAD.read_text())["guards"]
        guards["draft.reopen"] = {"draft.state": "editing"}
        path = self.edited(guards=guards, require=["draft.reopen"])
        self.assertEqual(json.loads(compose(path).stdout)["result"], "BLOCKED")
        full = compose("--max-tuples", 14, path)
        self.assertEqual(full.returncode, 3)
        self.assertIn("live_draft", json.loads(full.stdout)["model"]["violations"])
        actual = compose("--strategy=auto", "--max-tuples", 14, path)
        self.assertEqual((actual.returncode, actual.stdout), (3, full.stdout))
