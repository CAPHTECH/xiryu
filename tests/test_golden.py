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

    def test_spec_ir(self) -> None:
        self.check("spec_ir")

    def test_guard(self) -> None:
        self.check("guard")

    def test_check_json(self) -> None:
        self.check("check_json")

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

    def test_trace(self) -> None:
        self.check("trace")

    def test_distinguish(self) -> None:
        self.check("distinguish")

    def test_conformance(self) -> None:
        self.check("conformance")

    def test_test_plan(self) -> None:
        self.check("test_plan")

    def test_test_review(self) -> None:
        self.check("test_review")

    def test_every_corpus_has_a_test(self) -> None:
        helpers = {"every_corpus_has_a_test", "normalization", "update_records_what_changed_and_why",
                   "a_solver_dependent_verdict_is_never_stored", "verdict_lines_by_command_family",
                   "update_writes_nothing_unless_every_corpus_is_storable", "windows_normalization",
                   "stable_level", "a_swapped_meta_classification_is_never_stored", "os_errors_keep_their_class",
                   "windows_backslashes_only_in_paths", "directory_cases_expect_eacces_on_windows",
                   "directory_open_error_per_platform"}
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
            self.assertIsNone(regen.stable_record(vac, [inc], text))
        # The verdict is part of every level, so check mode also compares it at level `rc`.
        stored = regen.stable_record(vac, [self._run(3, "[xiryu] Result: VACUOUS\n[xiryu] Scope: b\n")], True)
        self.assertEqual(stored, {"level": "rc", "rc": 3, "verdict": ["[xiryu] Result: VACUOUS"]})
        self.assertNotEqual(regen.project(inc, "rc", True), stored)
        # Only the witness may differ below `exact`: one trace vs another with the same verdict is `tagged`.
        a = self._run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=1\n")
        b = self._run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=2\n")
        self.assertEqual(regen.stable_record(a, [b], True)["level"], "tagged")
        self.assertIsNone(regen.stable_record(a, [a, self._run(1, "[xiryu] Result: VACUOUS\n")], True))

    def test_verdict_lines_by_command_family(self) -> None:
        out = ("=== a.xry ===\n[xiryu] Result: VIOLATION\n  Step 0: a\n[xiryu] Scope: x\n[xiryu] Summary: exit 1\n"
               "[xiryu-tt] Result: VERIFIED\nQED [t]\nREFINES\nREFINEMENT VIOLATION: Init\n[structure] Result: FAIL\n"
               "[trace] Result: CONFORMS\n[guard] Result: PASS\n[conformance] Result: CONFORMS\n"
               "[meta] Base spec: VERIFIED (x)\n[meta] PASS (caught): 'a'\n[meta] Summary: total=1\n"
               "[meta] FAIL: none\n[domain] Case 1: x\n[domain] Gate PASSED: wf\n[domain] Declarative gate FAILED: d\n")
        self.assertEqual(regen.verdict_lines(out, ""), [
            "[xiryu] Result: VIOLATION", "[xiryu] Summary: exit 1", "[xiryu-tt] Result: VERIFIED", "QED [t]", "REFINES",
            "REFINEMENT VIOLATION: Init", "[structure] Result: FAIL", "[trace] Result: CONFORMS", "[guard] Result: PASS",
            "[conformance] Result: CONFORMS", "[meta] Base spec: VERIFIED (x)", "[meta] PASS (caught): 'a'",
            "[meta] Summary: total=1",
            "[meta] FAIL: none", "[domain] Gate PASSED: wf", "[domain] Declarative gate FAILED: d"])
        doc = '{"exit_code":1,"results":[{"spec":"a","status":"VIOLATION","trace":[{"status":9}]}]}'
        self.assertEqual(regen.verdict_lines(doc, ""), [
            "json:/exit_code=1", "json:/results[0]/status=\"VIOLATION\"", "json:/results[0]/trace[0]/status=9"])

    # Lines as the native `meta` prints them (xiryu-forge-rs/src/decl_meta.rs), for the A/B swap below.
    META = ("[meta] Base spec: VERIFIED (x)\n[meta] PASS (caught): 'c'\n"
            "[meta] VACUOUS (not counted as caught): 'A'\n"
            "[meta] INCONCLUSIVE (mutant -> UNKNOWN; not counted as caught{detail}): 'B'\n"
            "[meta] Traceability (Constraint -> Witnessed Violated Requirements):\n[meta]   c  ->  {witness}\n"
            "[meta] Summary: total=3 caught=1 vacuous=1 inconclusive=1\n")
    META_JSON = '{{"status":"FAIL","weakening":[{{"label":"A","status":"{a}","violated_properties":[{w}]}},' \
                '{{"label":"B","status":"{b}","violated_properties":[]}}]}}'

    def _meta_run(self, a: str, b: str, detail: str = "", witness: str = "AE1") -> dict:
        lines = self.META.format(detail=detail, witness=witness)
        if a != "VACUOUS":  # A and B swapped: the same counts, the same exit code
            lines = (lines.replace("[meta] VACUOUS (not counted as caught): 'A'", "[meta] VACUOUS (not counted as caught): 'B'")
                     .replace("caught{0}): 'B'".format(detail), "caught{0}): 'A'".format(detail)))
        doc = self.META_JSON.format(a=a, b=b, w='"' + witness + '"')
        return {"rc": 1, "stdout": lines, "stderr": "", "files": {"rs.json": regen.sha256(doc)},
                "file_verdicts": regen.json_verdicts(doc, "file:rs.json:")}

    def test_a_swapped_meta_classification_is_never_stored(self) -> None:
        # Codex review of a0d6749: mutant A VACUOUS / B INCONCLUSIVE in one run and the other way round under a
        # perturbed solver, with the same summary counts and exit code, was stored at level `rc` and matched
        # the stored golden. Each mutant's classification is now part of the verdict, in the printed lines
        # and in the JSON report the command writes.
        normal = self._meta_run("VACUOUS", "INCONCLUSIVE")
        swapped = self._meta_run("INCONCLUSIVE", "VACUOUS")
        self.assertNotEqual(normal["stdout"], swapped["stdout"])
        for text in (True, False):
            with self.subTest(text=text):
                self.assertIsNone(regen.stable_record(normal, [normal, swapped, normal], text))
                stored = regen.stable_record(normal, [normal, normal, normal], text)
                self.assertNotEqual(regen.project(swapped, stored["level"], text), stored)  # check mode rejects it
        # Only the JSON report swapped (the printed lines agree): still refused.
        json_only = {**normal, "file_verdicts": swapped["file_verdicts"], "files": swapped["files"]}
        self.assertIsNone(regen.stable_record(normal, [json_only], True))
        # What may differ between solver runs: the witness (which property a counterexample violated) and the
        # solver's detail of an INCONCLUSIVE mutant. Those runs are stored, below `exact`, with every
        # classification in the verdict.
        other = self._meta_run("VACUOUS", "INCONCLUSIVE", detail="; solver gave up after 3 restarts", witness="AE2")
        rec = regen.stable_record(normal, [other], True)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["level"], "rc")
        self.assertIn("[meta] VACUOUS (not counted as caught): 'A'", rec["verdict"])
        self.assertIn("[meta] INCONCLUSIVE (mutant -> UNKNOWN; not counted as caught): 'B'", rec["verdict"])
        self.assertIn('file:rs.json:/weakening[0:"A"]/status="VACUOUS"', rec["verdict"])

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

    def test_windows_normalization(self) -> None:
        # Lines the native binary printed on the Windows CI runner (run 49506825435), normalized with the
        # Windows rules on any OS: CRLF, the temporary directory (8.3 short name, JSON-escaped), a relative
        # path in a JSON string, and the OS error text.
        tmp = r"C:\Users\RUNNER~1\AppData\Local\Temp\xiryu-golden-yhcq0558"
        for got, want in (
            ('{"spec":"C:\\\\Users\\\\RUNNER~1\\\\AppData\\\\Local\\\\Temp\\\\xiryu-golden-yhcq0558\\\\v.xry"}\r\n',
             '{"spec":"<TMP>/v.xry"}\n'),
            ('{"spec":"examples\\\\declarative\\\\order_starvation.dsl","detail":"a\\nb"}',
             '{"spec":"examples/declarative/order_starvation.dsl","detail":"a\\nb"}'),
            (f"[xiryu] ERROR: cannot read {tmp}\\none.xry: The system cannot find the file specified.\r\n",
             "[xiryu] ERROR: cannot read <TMP>/none.xry: <OS-ERROR:ENOENT>\n"),
        ):
            # The relative path is one the case's argv names (`case_paths`).
            self.assertEqual(regen.normalize(got, tmp, nt=True, paths=["examples/declarative/order_starvation.dsl"]),
                             want)
        report = '{"schema": "xiryu-conformance/v1", "pbt": {"directory": "tri\\\\seed-4"}, "text": "a\\\\b"}'
        self.assertEqual(regen.normalize(report, None, nt=True), report.replace("tri\\\\", "tri/"))
        self.assertEqual(regen.normalize(report, None, nt=False), report)
        self.assertEqual(regen.normalize(report.replace("conformance", "other"), None, nt=True), report.replace("conformance", "other"))
        # What the implementation answered is compared as it is.
        state = '{"schema": "xiryu-conformance/v1", "state": {"version": "1.2.3", "elapsed_ms": 42}}'
        self.assertEqual(regen.normalize(state, None), state)
        self.assertEqual(regen.case_paths({"args": ["check", "--json", "examples/declarative/order_starvation.dsl",
                                                    "{TMP}/a.xry", "-o", "out.json"]}),
                         ["examples/declarative/order_starvation.dsl"])
        # The same error as stored from Linux / macOS (with Rust's suffix or without) and on Windows.
        for text, nt in (("cannot include 'm.xry': No such file or directory", False),
                         ("cannot include 'm.xry': No such file or directory (os error 2)", False),
                         ("cannot include 'm.xry': The system cannot find the file specified.", True),
                         ("cannot include 'm.xry': The system cannot find the file specified. (os error 2)", True),
                         ("cannot include 'm.xry': The system cannot find the path specified. (os error 3)", True)):
            with self.subTest(text=text):
                self.assertEqual(regen.normalize(text, None, nt=nt), "cannot include 'm.xry': <OS-ERROR:ENOENT>")
        # Only after `: ` and at the end of the message: other text is left alone.
        self.assertEqual(regen.normalize("Permission denied by policy", None), "Permission denied by policy")

    def test_os_errors_keep_their_class(self) -> None:
        # Codex review of a0d6749: ENOENT, EACCES and EISDIR all became `<OS-ERROR>`, so a golden of "file not
        # found" also accepted "permission denied". The class is kept; only its spelling is not.
        posix = {"No such file or directory (os error 2)": "ENOENT", "Permission denied (os error 13)": "EACCES",
                 "Is a directory (os error 21)": "EISDIR", "Not a directory (os error 20)": "ENOTDIR",
                 "File exists (os error 17)": "EEXIST"}
        windows = {"The system cannot find the file specified. (os error 2)": "ENOENT",
                   "Access is denied. (os error 5)": "EACCES", "The directory name is invalid. (os error 267)": "ENOTDIR",
                   "Cannot create a file when that file already exists. (os error 183)": "EEXIST"}
        seen = set()
        for table, nt in ((posix, False), (windows, True)):
            for text, cls in table.items():
                with self.subTest(text=text):
                    got = regen.normalize(f"cannot read <TMP>/missing.xry: {text}", None, nt=nt)
                    self.assertEqual(got, f"cannot read <TMP>/missing.xry: <OS-ERROR:{cls}>")
                    seen.add(got)
        self.assertEqual(len(seen), 5)  # ENOENT / EACCES / EISDIR / ENOTDIR / EEXIST: distinct; the spellings collapse
        a = regen.normalize("x: No such file or directory (os error 2)", None, nt=False)
        self.assertNotEqual(a, regen.normalize("x: Permission denied (os error 13)", None, nt=False))
        self.assertEqual(a, regen.normalize("x: The system cannot find the file specified. (os error 2)", None, nt=True))
        # A text this table does not know is classified by its `os error N` (Windows codes with the Windows rules).
        self.assertEqual(regen.normalize("x: The pipe is busy. (os error 32)", None, nt=True), "x: <OS-ERROR:EBUSY>")
        self.assertEqual(regen.normalize("x: Odd text (os error 99999)", None, nt=True), "x: Odd text (os error 99999)")

    def test_directory_cases_expect_eacces_on_windows(self) -> None:
        # QA run 49685790980 (Native Windows Smoke, eabbdf5): these six cases printed `<OS-ERROR:EACCES>` where
        # the golden (Linux) has EISDIR. Windows is held to exactly that, the other OSes to the golden.
        import record_trace_corpus
        cases = {c["id"]: c for c in regen.load_cases("trace", platform_only=False)}
        golden = regen.load_golden("trace")["cases"]
        marked = sorted(cid for cid, c in cases.items() if c.get("nt_os_error"))
        self.assertEqual(marked, ["cli#49", "cli#51", "cli#58", "cli#59", "cli#62", "cli#63"])
        self.assertEqual(marked, sorted(cid for cid, c in cases.items()
                                        if cid.startswith("cli#") and record_trace_corpus.opens_a_directory(c["args"])))
        seen_on_windows = {
            "cli#49": "[xiryu] ERROR: cannot write <TMP>/d: <OS-ERROR:EACCES>\n",
            "cli#51": "[xiryu] ERROR: cannot write : <OS-ERROR:EACCES>\n",
            "cli#58": "[xiryu] ERROR: cannot read <TMP>/d: <OS-ERROR:EACCES>\n",
            "cli#59": "[xiryu] ERROR: cannot read <TMP>/d: <OS-ERROR:EACCES>\n",
            "cli#62": "[xiryu] ERROR: cannot read .: <OS-ERROR:EACCES>\n",
            "cli#63": "[xiryu] ERROR: cannot read .: <OS-ERROR:EACCES>\n",
        }
        for cid in marked:
            want = golden[cid]
            self.assertIn("<OS-ERROR:EISDIR>", want["stderr"])
            self.assertEqual(regen.platform_golden(cases[cid], want, nt=False), want)
            on_nt = regen.platform_golden(cases[cid], want, nt=True)
            self.assertEqual(on_nt, {**want, "stderr": seen_on_windows[cid]})
            # A Windows run with any other class (here POSIX's own) still fails.
            self.assertNotEqual(on_nt, want)
        # How the Windows text becomes that class.
        self.assertEqual(regen.normalize("cannot read <TMP>/d: Access is denied. (os error 5)", None, nt=True),
                         "cannot read <TMP>/d: <OS-ERROR:EACCES>")
        # Every other case is the same golden on every OS; a mark the golden does not bear is refused.
        unmarked = next(cid for cid in golden if cid not in marked)
        self.assertIs(regen.platform_golden(cases[unmarked], golden[unmarked], nt=True), golden[unmarked])
        with self.assertRaises(ValueError):
            regen.platform_golden({**cases["cli#49"], "id": "x", "nt_os_error": {"ENOENT": "EACCES"}},
                                  golden["cli#49"], nt=True)

    def test_directory_open_error_per_platform(self) -> None:
        # The ground for `nt_os_error`: CPython itself (what xiryu-forge/delegate.py printed through `e.strerror`) gets
        # EACCES (PermissionError) for opening a directory on Windows and EISDIR (IsADirectoryError) elsewhere,
        # for reading and for writing; `Path("")` is the working directory. Runs on every OS.
        import errno
        import os
        import tempfile
        import record_trace_corpus
        nt = os.name == "nt"
        want_cls, want_exc = ("EACCES", PermissionError) if nt else ("EISDIR", IsADirectoryError)
        self.assertEqual(record_trace_corpus.NT_DIRECTORY_OS_ERROR, {"EISDIR": "EACCES"})
        with tempfile.TemporaryDirectory() as td:
            for path in (Path(td), Path("")):
                for mode in ("rb", "wb"):
                    with self.subTest(path=str(path), mode=mode):
                        with self.assertRaises(OSError) as cm:
                            with open(path, mode):
                                pass
                        self.assertIsInstance(cm.exception, want_exc)
                        self.assertEqual(errno.errorcode[cm.exception.errno], want_cls)

    def test_windows_backslashes_only_in_paths(self) -> None:
        # Codex review of a0d6749: every JSON-escaped backslash between word characters became `/`, so a value
        # `a\\b` (not a path) matched `a/b`. Only paths are rewritten: `<TMP>` / `<REPO>` paths, drive and UNC
        # paths, and the relative paths of the case's argv.
        backslash, slash = '{"name":"a\\\\b"}', '{"name":"a/b"}'
        self.assertEqual(regen.normalize(backslash, None, nt=True), backslash)
        self.assertNotEqual(regen.normalize(backslash, None, nt=True, paths=["x/y.dsl"]),
                            regen.normalize(slash, None, nt=True, paths=["x/y.dsl"]))
        self.assertEqual(regen.normalize('{"n":"\\\\b"}', None, nt=True), '{"n":"\\\\b"}')  # starts with `\`
        for got, want in (('{"p":"C:\\\\x\\\\y.xry"}', '{"p":"C:/x/y.xry"}'), ("C:\\x\\y.xry: bad", "C:/x/y.xry: bad"),
                          ("\\\\srv\\share\\a.xry", "//srv/share/a.xry"),
                          ('{"p":"\\\\\\\\srv\\\\share\\\\a"}', '{"p":"//srv/share/a"}')):
            with self.subTest(got=got):
                self.assertEqual(regen.normalize(got, None, nt=True), want)

    def test_stable_level(self) -> None:
        run = lambda rc, out: {"rc": rc, "stdout": out, "stderr": "", "files": {}}  # noqa: E731
        a = run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=1\n")
        same = run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=1\n")
        other = run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=2\n")
        self.assertEqual(regen.stable_level(a, [same, same, same], True), "exact")
        # One configuration of several printing another trace is enough to store the case below `exact`.
        self.assertEqual(regen.stable_level(a, [same, other, same], True), "tagged")
        self.assertIsNone(regen.stable_level(a, [same, run(3, "")], True))
        self.assertGreaterEqual(len(regen.PERTURBATIONS), 3)
        self.assertNotIn(regen.CHECK_PERTURBATION, regen.PERTURBATIONS)


if __name__ == "__main__":
    unittest.main()
