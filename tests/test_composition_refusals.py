"""#510 Q5-Q7. Observe attempts without changing the underlying reports."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_xiryu

EDITORIAL = REPO / "research/composition-change"
OLD, NEW = EDITORIAL / "original.json", EDITORIAL / "reopened.json"
REFUSALS = "--refusals"
SUGGEST = "--suggest-observations"


class RefusalsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def compare(self, old, new, owner, code, *flags):
        def run(*extra):
            p = run_xiryu("compose", "--json", "--observe", owner, *extra, *flags, str(old), str(new))
            self.assertIn(p.returncode, (0, 1, 3), p)
            doc = json.loads(p.stdout)
            self.assertEqual(doc["exit_code"], p.returncode)
            return doc

        base, doc = run(), run(REFUSALS)
        self.assertEqual(doc["exit_code"], code)
        self.assertEqual(doc["schema"], "xiryu-compose-refusals/v1")
        for key in ("old", "model", "full_result", "delta"):
            self.assertEqual(doc[key], base[key])
        self.assertEqual(doc["observation"]["owners"], base["observation"]["owners"])
        self.assertEqual("suggestion" in doc, SUGGEST in flags)
        self.assertFalse((self.root / ".xiryu-cache").exists())
        return base, doc

    @requires_cadical
    @requires_kernel
    def test_hidden_publish_can_prevent_reopening(self):
        # After approve, a silent publish makes reopen unavailable only in OLD.
        for a, b, side in [(OLD, NEW, "old"), (NEW, OLD, "model")]:
            base, doc = self.compare(a, b, "draft", 1)
            self.assertEqual(base["observation"]["result"], "EQUIVALENT")
            self.assertEqual(doc["result"], "CHANGED")
            self.assertEqual(doc["observation"], {
                "owners": ["draft"], "result": "DIFFERENT", "reason": None, "only_in": side,
                "witness": [
                    {"actions": [], "outcome": "initial", "state": {"draft.state": "editing"}},
                    {"actions": ["draft.approve"], "outcome": "applied", "state": {"draft.state": "approved"}},
                    {"actions": ["draft.reopen"], "outcome": "refused", "state": {"draft.state": "approved"}},
                ]})
        _, same = self.compare(OLD, OLD, "draft", 0)
        self.assertEqual((same["result"], same["observation"]["result"]), ("MATCH", "EQUIVALENT"))
        _, cut = self.compare(OLD, NEW, "draft", 3, "--max-tuples=1")
        self.assertEqual((cut["result"], cut["observation"]["reason"]), ("INCOMPLETE", "ProductLimit"))
        self.assertIsNone(cut["observation"]["witness"])
        p = run_xiryu("compose", REFUSALS, "--observe=draft", str(OLD), str(NEW))
        self.assertEqual((p.returncode, result_line(p.stdout)), (1, "CHANGED"))
        self.assertIn("refused", p.stdout)
        self.assertIn("draft.reopen", p.stdout)

    @requires_cadical
    @requires_kernel
    def test_extension_search_also_uses_attempts(self):
        # Applied-only needs draft AND site. With refusals, draft alone suffices.
        (self.root / "idle.xry").write_text(
            "mode bmc\nsteps 3\nvar on\ninit not on\naction tick: false => next.on\nforbid false\n")
        for file in ["draft.dsl", "site.dsl"]:
            shutil.copy(EDITORIAL / file, self.root)
        paths = []
        for src in [OLD, NEW]:
            data = json.loads(src.read_text())
            data["components"]["v"] = "idle.xry"
            paths.append(self.root / src.name)
            paths[-1].write_text(json.dumps(data))
        base, doc = self.compare(*paths, "v", 1, SUGGEST)
        self.assertEqual(base["suggestion"]["added"], ["draft", "site"])
        self.assertEqual(doc["observation"]["result"], "EQUIVALENT")
        suggestion = doc["suggestion"]
        self.assertEqual((suggestion["result"], suggestion["added"], suggestion["only_in"]),
                         ("FOUND", ["draft"], "old"))
        _, replay = self.compare(*paths, "v", 1, "--observe=draft", SUGGEST)
        self.assertEqual(replay["suggestion"]["result"], "ALREADY_DIFFERENT")
        self.assertEqual(suggestion["witness"], replay["observation"]["witness"])
        self.assertEqual(suggestion["witness"][-1]["outcome"], "refused")

    def test_disabled_is_different_from_undeclared_and_still_blocked(self):
        paths = []
        for name, extra in [("old", ""), ("new", "action extra: false => next.on\n")]:
            (self.root / f"{name}.xry").write_text(
                "mode bmc\nsteps 3\nvar on\ninit not on\naction tick: false => next.on\n" + extra + "forbid false\n")
            paths.append(self.root / f"{name}.json")
            paths[-1].write_text(json.dumps({"components": {"v": f"{name}.xry"}, "require": ["v.tick"]}))
        base, doc = self.compare(*paths, "v", 1)
        self.assertEqual((base["result"], doc["result"]), ("BLOCKED", "CHANGED"))
        for key in ("old", "model"):
            self.assertEqual(doc[key]["blocked"], ["v.tick"])
        obs = doc["observation"]
        self.assertEqual((obs["result"], obs["only_in"]), ("DIFFERENT", "model"))
        self.assertEqual(obs["witness"][-1], {"actions": ["v.extra"], "outcome": "refused",
                                             "state": {"v.on": False}})

    def test_invalid_scope(self):
        for args in [(OLD, NEW), ("--observe", "draft", NEW),
                     ("--observe", "missing", OLD, NEW), ("--graph", "--observe", "draft", OLD, NEW)]:
            p = run_xiryu("compose", REFUSALS, "--json", *map(str, args))
            self.assertEqual((p.returncode, p.stdout), (2, ""))
            self.assertIn("ERROR", p.stderr)
        self.assertIn(REFUSALS, run_xiryu("compose", "--help").stdout)
