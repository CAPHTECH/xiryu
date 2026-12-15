"""The native `xiryu` binary still prints its goldens (tests/golden/, Issue #137 Phases 1a and 1b).

Each corpus runs every case through the native binary and compares exit code and output with the
stored golden at the level it was stored at (see tests/golden/regen.py). A missing native binary
fails the test; it is never skipped. A deliberate output change is recorded with
`python3 tests/golden/regen.py --corpus <c> --update --reason "..."` (tests/golden/README.md).
"""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "golden"))
import regen  # noqa: E402


class GoldenTest(unittest.TestCase):
    def check(self, corpus: str) -> None:
        native = regen.find_native_xiryu()
        problems = regen.check_corpus(corpus, native)
        self.assertEqual(problems, [], f"{len(problems)} golden mismatches in {corpus}:\n" + "\n".join(problems[:20]))

    def test_messages(self) -> None:
        self.check("messages")

    def test_maps(self) -> None:
        self.check("maps")

    def test_quantifiers(self) -> None:
        self.check("quantifiers")

    def test_extract(self) -> None:
        self.check("extract")

    def test_examples(self) -> None:
        self.check("examples")

    def test_declarative(self) -> None:
        self.check("declarative")

    def test_every_corpus_has_a_test(self) -> None:
        helpers = {"every_corpus_has_a_test", "normalization", "update_records_what_changed_and_why",
                   "a_solver_dependent_verdict_is_never_stored", "verdict_lines_by_command_family",
                   "update_writes_nothing_unless_every_corpus_is_storable"}
        tested = {n[len("test_"):] for n in dir(self) if n.startswith("test_")} - helpers
        self.assertEqual(tested, set(regen.CORPORA))

    def test_normalization(self) -> None:
        tmp = Path("/x/tmpdir")
        self.assertEqual(regen.normalize(f"{tmp}/a.xry:3 in 0.25s", tmp), "<TMP>/a.xry:3 in <T>s")
        self.assertEqual(regen.normalize(f"{regen.REPO}/examples/a.xry", None), "<REPO>/examples/a.xry")
        self.assertEqual(regen.tagged_lines("[xiryu] Result: VIOLATION\n  Step 0: a\n[xiryu] Scope: x\n"),
                         ["[xiryu] Result: VIOLATION", "[xiryu] Scope: x"])

    def test_update_records_what_changed_and_why(self) -> None:
        corpus = "maps"
        old = regen.load_golden(corpus)["cases"]
        keep, change, drop = sorted(old)[:3]
        new = {k: v for k, v in old.items() if k != drop}
        new[change] = {**old[change], "rc": old[change]["rc"] + 1}
        new["new#0"] = {"level": "rc", "rc": 0}
        doc = regen.apply_update(corpus, new, "why")
        self.assertEqual(doc["cases"], new)
        self.assertEqual(doc["updates"][-1], {"reason": "why", "added": ["new#0"], "removed": [drop], "changed": [change]})
        self.assertNotIn(keep, doc["updates"][-1]["changed"])
        self.assertEqual(regen.apply_update(corpus, old, "none")["updates"][-1],
                         {"reason": "none", "added": [], "removed": [], "changed": []})
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):  # refused before anything runs
            regen.main(["--update", "--corpus", corpus])
        self.assertIn("--update needs --reason", err.getvalue())

    @staticmethod
    def _run(rc: int, stdout: str, stderr: str = "") -> dict:
        return {"rc": rc, "stdout": stdout, "stderr": stderr, "files": {}}

    def test_a_solver_dependent_verdict_is_never_stored(self) -> None:
        # VACUOUS and INCONCLUSIVE share exit code 3: equal exit codes must not make the case storable.
        vac = self._run(3, "[xiryu] Result: VACUOUS\n[xiryu] Scope: a\n")
        inc = self._run(3, "[xiryu] Result: INCONCLUSIVE\n  Step 0: x\n[xiryu] Scope: a\n")
        for text in (True, False):
            self.assertIsNone(regen.stable_record(vac, inc, text))
        # The verdict is part of every level, so check mode also compares it at level `rc`.
        stored = regen.stable_record(vac, self._run(3, "[xiryu] Result: VACUOUS\n[xiryu] Scope: b\n"), True)
        self.assertEqual(stored, {"level": "rc", "rc": 3, "verdict": ["[xiryu] Result: VACUOUS"]})
        self.assertNotEqual(regen.project(inc, "rc", True), stored)
        # Only the witness may differ below `exact`: one trace vs another with the same verdict is `tagged`.
        a = self._run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=1\n")
        b = self._run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=2\n")
        self.assertEqual(regen.stable_record(a, b, True)["level"], "tagged")
        self.assertIsNone(regen.stable_record(a, self._run(1, "[xiryu] Result: VACUOUS\n"), True))

    def test_verdict_lines_by_command_family(self) -> None:
        out = ("=== a.xry ===\n[xiryu] Result: VIOLATION\n  Step 0: a\n[xiryu] Scope: x\n[xiryu] Summary: exit 1\n"
               "[xiryu-tt] Result: VERIFIED\nQED [t]\nREFINES\nREFINEMENT VIOLATION: Init\n[structure] Result: FAIL\n"
               "[trace] Result: CONFORMS\n[guard] Result: PASS\n[conformance] Result: CONFORMS\n"
               "[meta] Base spec: VERIFIED (x)\n[meta] PASS (caught): 'a'\n[meta] Summary: total=1\n"
               "[meta] FAIL: none\n[domain] Case 1: x\n[domain] Gate PASSED: wf\n[domain] Declarative gate FAILED: d\n")
        self.assertEqual(regen.verdict_lines(out, ""), [
            "[xiryu] Result: VIOLATION", "[xiryu] Summary: exit 1", "[xiryu-tt] Result: VERIFIED", "QED [t]", "REFINES",
            "REFINEMENT VIOLATION: Init", "[structure] Result: FAIL", "[trace] Result: CONFORMS", "[guard] Result: PASS",
            "[conformance] Result: CONFORMS", "[meta] Base spec: VERIFIED (x)", "[meta] Summary: total=1",
            "[meta] FAIL: none", "[domain] Gate PASSED: wf", "[domain] Declarative gate FAILED: d"])
        doc = '{"exit_code":1,"results":[{"spec":"a","status":"VIOLATION","trace":[{"status":9}]}]}'
        self.assertEqual(regen.verdict_lines(doc, ""), [
            "json:/exit_code=1", "json:/results[0]/status=\"VIOLATION\"", "json:/results[0]/trace[0]/status=9"])

    def test_update_writes_nothing_unless_every_corpus_is_storable(self) -> None:
        from unittest import mock

        writes = []

        def update(corpus, jobs=None):
            cases = regen.load_golden(corpus)["cases"]
            return ({**cases, "x#0": {"level": "rc", "rc": 0}}, [] if corpus == "maps" else ["--- y: unstable"])

        out = io.StringIO()
        with mock.patch.object(regen, "update_corpus", update), \
                mock.patch.object(regen, "dump_json", lambda path, doc: writes.append(path)), \
                contextlib.redirect_stdout(out):
            rc = regen.main(["--update", "--reason", "r", "--corpus", "maps", "--corpus", "quantifiers"])
        self.assertEqual((rc, writes), (1, []), out.getvalue())
        self.assertIn("no golden file was changed", out.getvalue())
        with mock.patch.object(regen, "update_corpus", lambda c, jobs=None: update("maps")), \
                mock.patch.object(regen, "dump_json", lambda path, doc: writes.append(path)), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = regen.main(["--update", "--reason", "r", "--corpus", "maps", "--corpus", "quantifiers"])
        self.assertEqual((rc, [p.name for p in writes]), (0, ["maps.golden.json", "quantifiers.golden.json"]))


if __name__ == "__main__":
    unittest.main()
