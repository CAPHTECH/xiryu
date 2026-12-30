"""#492. Each CLI invocation runs in a new process. See incremental_spec.rs."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from helpers import EXAMPLES, result_line, run_xiryu


class IncrementalComposition(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "system.json"
        self.cache = root / ".xiryu-cache" / "system.json.cache.json"
        self.doc = {"components": {name: f"{name}.xry" for name in "abc"},
                    "require": [f"{name}.reserve" for name in "abc"]}
        for name in "abc":
            shutil.copy(EXAMPLES / "composition/stock.xry", root / f"{name}.xry")

    def cli(self, *args):
        self.path.write_text(json.dumps(self.doc), encoding="utf8")
        return run_xiryu("compose", *args, str(self.path))

    def success(self, checked, reused, states, *flags, strategy="local"):
        proc = self.cli("--incremental", "--json", *flags)
        self.assertEqual(proc.returncode, 0, proc)
        self.assertEqual(json.loads(proc.stdout), {
            "schema": "xiryu-compose-incremental/v1", "strategy": strategy,
            "result": "SAFE", "exit_code": 0, "required_actions": 3,
            "checked_states": states, "checked": list(checked), "reused": list(reused),
        })
        return proc

    def test_cross_process_reuse_and_invalidation(self):
        # Q2: altering one component file leaves the manifest unchanged.
        self.assertEqual(self.cli("--strategy", "auto").returncode, 0)
        self.assertFalse(self.cache.parent.exists())
        self.success("abc", "", 6)
        self.assertTrue(self.cache.is_file())
        self.success("", "abc", 0, "--strategy=auto")
        source = self.path.with_name("b.xry")
        source.write_text(source.read_text().replace("action release:", "action reset:"))
        self.success("b", "ac", 2)
        self.doc["guards"] = {"a.reserve": {"b.reserved": True}}
        self.success("a", "bc", 4, strategy="contracts")
        self.success("", "abc", 0, strategy="contracts")
        # b changes a transitively. Both still reach both values.
        shutil.copy(EXAMPLES / "composition/stock.xry", source)
        self.success("ab", "c", 6, strategy="contracts")
        self.success("abc", "", 8, "--depth", "20", strategy="contracts")

    def test_unusable_evidence_is_a_miss(self):
        # Q3-Q5: dropping, truncating or replacing the cache cannot certify SAFE.
        self.success("abc", "", 6)
        self.cache.unlink()
        self.success("abc", "", 6)
        for data in (b"{", b"\xff", b'{"result":"SAFE"}'):
            self.cache.write_bytes(data)
            self.success("abc", "", 6)
            self.success("", "abc", 0)
        plain = self.cli("--incremental")
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (0, "SAFE"))
        self.assertIn("reused", plain.stdout.lower())

    def test_full_paths_do_not_publish_partial_results(self):
        # Q1/Q5: compare all evidence including failures with uncached auto.
        self.success("abc", "", 6)
        snapshot = self.cache.read_bytes()
        for changes, flags, code in [
            ({}, ["--max-tuples", "1"], 3),
            ({}, ["--graph"], 0),
            ({}, [str(self.path)], 0),
            ({"external": ["a.reserve"]}, [], 0),
            ({"initial": {"a.reserved": True}}, [], 2),
            ({"forbid": {"bad": {"a.reserved": True}}}, [], 1),
            ({"guards": {"c.reserve": {"c.reserved": True}}}, [], 1),
        ]:
            with self.subTest(changes=changes, flags=flags):
                before = self.doc.copy()
                self.doc.update(changes)
                expected = self.cli("--json", "--strategy", "auto", *flags)
                actual = self.cli("--json", "--incremental", *flags)
                self.assertEqual(expected.returncode, code, expected)
                self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                                 (code, expected.stdout, expected.stderr))
                self.assertEqual(self.cache.read_bytes(), snapshot)
                self.doc = before

    def test_cache_io_and_strategy_options(self):
        # Q5: explicit full conflicts in either order. A write failure preserves
        # the independent positive verdict without claiming a cache hit.
        for flags in [("--incremental", "--strategy=full"), ("--strategy", "full", "--incremental"),
                      ("--strategy", "full", "--strategy", "auto", "--incremental")]:
            bad = self.cli(*flags)
            self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        self.assertFalse(self.cache.parent.exists())
        self.cache.parent.write_text("keep")
        proc = self.success("abc", "", 6)
        self.assertIn("cache", proc.stderr.lower())
        self.assertEqual(self.cache.parent.read_text(), "keep")
