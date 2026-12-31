"""#498. Process boundaries and publication policies for refinement Q7-Q9."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_xiryu

ROOT = REPO / "research/composition-abstraction"
MODE = "--strategy=refine-cached"


@requires_kernel
@requires_cadical
class PartitionReuse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "policy.json"
        self.cache = self.root / ".xiryu-cache/policy.json.partitions.json"
        self.doc = json.loads((ROOT / "approved.json").read_text())
        for owner, component in self.doc["components"].items():
            shutil.copy(ROOT / component["spec"], self.root / (owner + ".dsl"))
            component["spec"] = owner + ".dsl"

    def cli(self, *flags):
        self.path.write_text(json.dumps(self.doc), encoding="utf8")
        return run_xiryu("compose", "--json", *map(str, flags), str(self.path))

    def completed(self, reused, *flags):
        # Q8. Check concrete traces against the complete original graph.
        full = self.cli()
        self.assertIn(full.returncode, (0, 1), full)
        ref = json.loads(full.stdout)
        proc = self.cli(MODE, *flags)
        self.assertEqual(proc.returncode, full.returncode, proc)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-compose-refinement-cached/v1")
        self.assertEqual(doc["reused"], reused)
        self.assertEqual((doc["result"], doc["exit_code"]), (ref["result"], full.returncode))
        self.assertEqual(doc["violations"], ref["model"]["violations"])
        self.assertEqual(len(doc["round_states"]), len(doc["splits"]) + 1)
        return doc

    def test_reuse_and_current_policy(self):
        # Q7. Site's guard changes while draft's local transition system stays.
        first = self.completed([])
        self.assertEqual(first["round_states"], [4, 4])
        saved = json.loads(self.cache.read_text())
        self.assertEqual(set(saved), {"schema", "entries"})
        self.assertEqual(saved["schema"], "xiryu-compose-partitions/v1")
        self.assertEqual(list(saved["entries"]), ["draft"])
        self.assertEqual(set(saved["entries"]["draft"]), {"key", "blocks"})
        warm = self.completed(["draft"])
        self.assertEqual((warm["round_states"], warm["splits"]), ([4], []))
        self.assertEqual(self.cli("--strategy=refine", "--max-tuples", 8).returncode, 3)
        self.assertEqual(self.completed(["draft"], "--max-tuples", 8)["round_states"], [4])
        self.doc["guards"]["site.publish"]["draft.state"] = "pending"
        changed = self.completed(["draft"], "--max-tuples", 14)
        self.assertEqual(changed["round_states"], [6])
        self.assertEqual(len(changed["violations"]["live_draft"]), 4)
        # Q8. The old partition now costs one more tuple than a fresh start.
        self.assertEqual(self.cli("--max-tuples", 13).returncode, 3)
        cold = self.completed([], "--max-tuples", 13)
        self.assertEqual(cold["round_states"], [4])
        self.assertEqual(cold["result"], "VIOLATION")
        # Q9. The completed attempt needed no extra splits. A later run
        # with room for the discarded partition must still start fresh.
        self.assertEqual(json.loads(self.cache.read_text())["entries"], {})
        again = self.completed([], "--max-tuples", 14)
        self.assertEqual(again["round_states"], [4])

    def test_new_rule_and_bad_cache_are_not_evidence(self):
        self.completed([])
        valid = self.cache.read_text()
        for corrupt in ("{", "null", valid.replace("partitions/v1", "partitions/unknown")):
            self.cache.write_text(corrupt)
            self.assertEqual(self.completed([])["round_states"], [4, 4])
        for blocks in ([], [-1] * 6, [0] * 6, [False] * 6, [2**50] * 6):
            cache = json.loads(valid)
            cache["entries"]["draft"]["blocks"] = blocks
            self.cache.write_text(json.dumps(cache))
            self.assertEqual(self.completed([])["round_states"], [4, 4])
        # Q7. The saved partition ignored styling. Current rules must see it.
        self.doc["forbid"]["styled"] = {"draft.styled": True}
        trace = self.completed([])["violations"]["styled"]
        self.assertEqual([s["actions"] for s in trace], [[], ["draft.style"]])

    def test_preserve_cache_on_fallback_and_other_strategies(self):
        self.completed([])
        saved = self.cache.read_bytes()
        for updates, args, code in [
            ({}, ["--max-tuples", 1], 3), ({}, ["--depth", 0], 3),
            ({}, ["--graph"], 0), ({}, [self.path], 0),
            ({"forbid": {}}, [], 0), ({"external": ["site.publish"]}, [], 0),
            ({"sync": [["draft.submit", "site.publish"]]}, [], 1),
            ({"initial": {"draft.state": "approved"}}, [], 2),
        ]:
            with self.subTest(args=args, updates=updates):
                before = self.doc
                self.doc = {**before, **updates}
                full = self.cli(*args)
                result = self.cli(MODE, *args)
                self.assertEqual(full.returncode, code, full)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (code, full.stdout, full.stderr))
                self.assertEqual(self.cache.read_bytes(), saved)
                self.doc = before
        self.cache.write_text("sentinel")
        for flags in [[], ["--strategy=auto"], ["--strategy=refine"], ["--incremental"]]:
            self.assertEqual(self.cli(*flags).returncode, 0)
            self.assertEqual(self.cache.read_text(), "sentinel")

    def test_options_plain_output_and_write_failure(self):
        self.assertIn("refine-cached", run_xiryu("compose", "--help").stdout)
        for flags in [(MODE, "--incremental"), ("--incremental", MODE, "--strategy=auto")]:
            bad = self.cli(*flags)
            self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        self.assertFalse(self.cache.parent.exists())
        self.completed([])
        plain = run_xiryu("compose", "--strategy", "refine-cached", str(self.path))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (0, "SAFE"))
        self.assertIn('Partitions reused: ["draft"]', plain.stdout)
        self.assertIn("refin", result_line(plain.stdout, "[xiryu] Scope: "))
        self.cache.unlink()
        self.cache.parent.rmdir()
        self.cache.parent.write_text("cannot create cache directory")
        proc = self.cli(MODE)
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["result"]), (0, "SAFE"))
        self.assertIn("[xiryu] WARNING", proc.stderr)
