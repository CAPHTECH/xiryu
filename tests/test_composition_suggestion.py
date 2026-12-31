"""#508 Q4. Keep the original observation and certify a minimum extension.

compose --suggest-observations needs --observe and two models. Preserve
the normal comparison and observation, including their safety results.
Use --max-tuples independently for each comparison and the candidate count.
Each cutoff gives INCOMPLETE (3), a proposal gives CHANGED (1), otherwise
preserve the ordinary observation verdict. The identical-graph proof can
establish NONE directly. Implicitly consulting extra owners is opt-in.
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_xiryu

EDITORIAL = REPO / "research/composition-change"
SUGGEST = "--suggest-observations"


class SuggestionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, init in [("idle", "not on"), ("active", "on")]:
            (self.root / f"{name}.xry").write_text(
                f"mode bmc\nsteps 3\nvar on\ninit {init}\naction tick: false => next.on\nforbid false\n")

    def save(self, name, doc):
        path = self.root / name
        path.write_text(json.dumps(doc))
        return path

    def compare(self, old, new, owners, status, code, *flags, added=(), reason=None):
        def run(selected, *extra):
            proc = run_xiryu("compose", "--json", *extra, *flags,
                             *["--observe=" + name for name in selected], str(old), str(new))
            self.assertIn(proc.returncode, (0, 1, 3), proc)
            data = json.loads(proc.stdout)
            self.assertEqual(data["exit_code"], proc.returncode)
            return data

        baseline = run(owners)
        self.assertEqual(baseline["schema"], "xiryu-compose-observation/v1")
        self.assertNotIn("suggestion", baseline)
        doc = run(owners, SUGGEST)
        self.assertEqual(doc["schema"], "xiryu-compose-suggestion/v1")
        for key in ("old", "model", "delta", "full_result", "observation"):
            self.assertEqual(doc[key], baseline[key])
        self.assertEqual(doc["exit_code"], code)
        self.assertEqual(doc["result"], {"INCOMPLETE": "INCOMPLETE", "FOUND": "CHANGED"}
                         .get(status, baseline["result"]))
        suggestion = doc["suggestion"]
        self.assertEqual(suggestion["result"], status)
        self.assertEqual(suggestion["added"], list(added))
        self.assertEqual(suggestion["reason"], reason)
        if status == "FOUND":
            self.assertEqual(doc["observation"]["result"], "EQUIVALENT")
            replay = run([*owners, *added])["observation"]
            self.assertEqual(replay["result"], "DIFFERENT")
            for key in ("only_in", "witness"):
                self.assertEqual(suggestion[key], replay[key])
        else:
            self.assertIsNone(suggestion["only_in"])
            self.assertIsNone(suggestion["witness"])
        self.assertFalse((self.root / ".xiryu-cache").exists())
        return doc

    @requires_cadical
    @requires_kernel
    def test_reopen_and_reverse(self):
        old, new = EDITORIAL / "original.json", EDITORIAL / "reopened.json"
        for a, b, side in [(old, new, "model"), (new, old, "old")]:
            doc = self.compare(a, b, ["site", "site"], "FOUND", 1, added=["draft"])
            self.assertEqual(doc["suggestion"]["only_in"], side)
            self.assertEqual([f["actions"] for f in doc["suggestion"]["witness"]],
                             [[], ["draft.approve"], ["site.publish"], ["draft.reopen"]])
        self.compare(old, new, ["draft", "site"], "ALREADY_DIFFERENT", 1)
        self.compare(old, new, ["site"], "INCOMPLETE", 3, "--max-tuples=1", reason="ProductLimit")
        proc = run_xiryu("compose", "--observe", "site", SUGGEST, str(old), str(new))
        self.assertEqual((proc.returncode, result_line(proc.stdout)), (1, "CHANGED"))
        for fragment in ["EQUIVALENT", "FOUND", "draft.reopen", '"added":["draft"]']:
            self.assertIn(fragment, proc.stdout)

    @requires_cadical
    @requires_kernel
    def test_need_both_and_policy_only(self):
        for file in ["site.dsl", "draft.dsl"]:
            shutil.copy(EDITORIAL / file, self.root)
        docs = []
        for name in ("original.json", "reopened.json"):
            data = json.loads((EDITORIAL / name).read_text())
            data["components"]["v"] = "idle.xry"
            docs.append(self.save(name, data))
        # Neither draft nor site alone distinguishes the versions.
        self.compare(*docs, ["v"], "FOUND", 1, added=["draft", "site"])
        policy = json.loads(docs[0].read_text())
        policy["forbid"] = {}
        out = self.compare(docs[0], self.save("policy.json", policy), ["v"], "NONE", 1)
        self.assertEqual(out["delta"]["changed_rules"], ["live_draft"])
        self.compare(docs[0], docs[0], ["site"], "NONE", 0)

    def test_candidate_budget_and_tie(self):
        # Each product has just its initial tuple. The third candidate z differs.
        data = {"components": {x: "idle.xry" for x in "zvba"}, "forbid": {"never": {"v.on": True}}}
        old = self.save("old.json", data)
        data["components"]["z"] = "active.xry"
        new = self.save("new.json", data)
        cut = self.compare(old, new, ["v"], "INCOMPLETE", 3, "--max-tuples=2", reason="CandidateLimit")
        self.assertEqual((cut["full_result"], cut["observation"]["result"]), ("CHANGED", "EQUIVALENT"))
        self.compare(old, new, ["v"], "FOUND", 1, "--max-tuples=3", added=["z"])
        data["components"]["b"] = "active.xry"
        self.compare(old, self.save("tie.json", data), ["v"], "FOUND", 1, added=["b"])

    def test_invalid_request(self):
        model = str(EDITORIAL / "original.json")
        for args in [(model, model), ("--observe", "site", model), ("--observe", "site", "--graph", model, model)]:
            proc = run_xiryu("compose", "--json", SUGGEST, *args)
            self.assertEqual((proc.returncode, proc.stdout), (2, ""))
            self.assertIn("ERROR", proc.stderr)
        self.assertIn(SUGGEST, run_xiryu("compose", "--help").stdout)
