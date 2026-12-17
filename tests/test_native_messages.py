"""Native messages (Issue #137 Phase 1b, from test_rust_message_parity.py).

The byte-for-byte native == xiryu-forge/delegate.py comparisons of that file (XryMessage, RefineMessage,
StructureMessage and CliWhitespace cases) are in the golden corpus `messages`. What stays here pins
what a golden does not hold: how a spec read from a stream is named (stdin redirected from a file and
from a pipe), the SQL lexer's Unicode word rules, and the Unicode tables shared by `py_text.py` and
`py_text.rs`."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path

from native_cli import REPO, native_xiryu, run_native

sys.path.insert(0, str(REPO / "xiryu-forge"))
import py_text  # noqa: E402

PY_TEXT_RS = REPO / "xiryu-forge-rs" / "crates" / "xiryu-decl-ir" / "src" / "py_text.rs"
TABLE_UNICODE = "15.1.0"
_BMC = "mode bmc\nsteps 2\n"
DESIGN = _BMC + "int x 0..2\nvar b\ninit x == 0\nforbid x == 2\naction s: x == 0 => next.x == 1\n"


class SourceLocationTest(unittest.TestCase):
    """`SPEC ERROR` locations name the spec as xiryu.py did: `structure` by file name (the path as
    given for a stream such as /dev/stdin), `refine` by the path as given, `check` / `meta` by
    `line N` for a stream. The /dev/stdin cases are POSIX; the path cases run everywhere."""

    BAD = _BMC + "var x\nforbid y\n"
    MSG = "Undeclared variable 'y' in 'y'"

    def _run(self, tmp: Path, args: list[str], stdin_path: Path | None, pipe: bool):
        with open(stdin_path if stdin_path and not pipe else os.devnull, "rb") as fh:
            p = subprocess.run([str(native_xiryu()), *args], cwd=str(tmp), capture_output=True, timeout=120,
                               stdin=None if pipe else fh, input=stdin_path.read_bytes() if pipe else None)
        return p.returncode, p.stderr.decode("utf-8")

    def test_locations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "sub").mkdir()
            bad = tmp / "sub" / "bad.xry"
            bad.write_text(self.BAD, encoding="utf-8")
            d = tmp / "d.xry"
            d.write_text(DESIGN, encoding="utf-8")
            m = tmp / "map.txt"
            m.write_text("x := x\nb := b\n", encoding="utf-8")
            cases = [
                (["structure", "./sub//bad.xry"], None, "bad.xry:4"),
                (["refine", "./sub//bad.xry", str(d), str(m)], None, "sub/bad.xry:4"),
                (["refine", str(d), "sub/../sub/bad.xry", str(m)], None, "sub/../sub/bad.xry:4"),
            ]
            if os.name != "nt":  # Windows has no /dev/stdin: the path cases above are its reduced form.
                cases += [
                    (["structure", "/dev/stdin"], bad, "/dev/stdin:4"),
                    (["check", "/dev/stdin"], bad, "line 4"),
                    (["meta", "/dev/stdin"], bad, "line 4"),
                    (["refine", "/dev/stdin", str(d), str(m)], bad, "/dev/stdin:4"),
                    # POSIX keeps exactly two leading slashes (`//dev` is not `/dev` to Python's pathlib).
                    (["structure", "//dev/stdin"], bad, None),
                    (["refine", "//dev/stdin", str(d), str(m)], bad, "//dev/stdin:4"),
                    (["structure", "///dev/stdin"], bad, "/dev/stdin:4"),
                ]
            ran = 0
            for args, stdin, want in cases:
                for pipe in ((False, True) if stdin else (False,)):
                    with self.subTest(args=args, pipe=pipe):
                        rc, err = self._run(tmp, args, stdin, pipe)
                        # `structure //dev/stdin`: the file name of a file, the path of a pipe.
                        where = want or ("//dev/stdin:4" if pipe else "stdin:4")
                        if os.name == "nt":
                            err = err.replace("\\", "/")
                        self.assertEqual((rc, err), (2, f"[xiryu] SPEC ERROR: {where}: {self.MSG}\n"))
                        ran += 1
            self.assertEqual(ran, 3 if os.name == "nt" else 17)


class SqlLexerTest(unittest.TestCase):
    """The SQL lexer reads words with Python 3.13's `str.isalpha()` / `str.isalnum()` (`py_text`):
    a word outside an identifier position may be any Unicode letter, a table name must be ASCII."""

    CASES = {
        "mark": "CREATE TABLE a\u093e (id INT PRIMARY KEY);\n",
        "circled": "CREATE TABLE \u24b6 (id INT PRIMARY KEY);\n",
        "unassigned": "CREATE TABLE u\u1c89 (id INT PRIMARY KEY);\n",
        "cjk": "CREATE TABLE \u65e5\u672c (id INT PRIMARY KEY);\n",
        "arabic_digit": "CREATE TABLE u (id INT PRIMARY KEY, n INT DEFAULT \u0663);\n",
        "superscript": "CREATE TABLE u (id INT PRIMARY KEY, n INT DEFAULT \u00b2);\n",
        "skipped_word": "CREATE TABLE u (id INT PRIMARY KEY) WITH (\u00e9 = 1);\n",
        # Letters added in Unicode 15.1 (U+2EBF0) and 15.0 (Kawi U+11F04) are words on every Python
        # (a table name must still be ASCII).
        "skipped_word_15_1": "CREATE TABLE u (id INT PRIMARY KEY) WITH (\U0002ebf0 = 1);\n",
        "kawi_table": "CREATE TABLE \U00011f04 (id INT PRIMARY KEY);\n",
    }

    def test_non_ascii_words_and_digits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for name, text in self.CASES.items():
                with self.subTest(case=name):
                    path = Path(td) / f"{name}.sql"
                    path.write_text(text, encoding="utf-8")
                    p = run_native(["domain", "sql-extract", path.name], cwd=td)
                    out = p.stdout.replace("\r\n", "\n") if os.name == "nt" else p.stdout
                    self.assertEqual((p.returncode, out, p.stderr), EXPECTED_SQL_LEXER[name])


# The native result of each case (what xiryu.py and the native binary both gave before Phase 1b).
EXPECTED_SQL_LEXER = {'mark': (2, '', "[xiryu] ERROR: mark.sql:1: unexpected character 'ा' (near: ा (id INT PRIMARY KEY);)\n"),
 'circled': (2, '', "[xiryu] ERROR: circled.sql:1: unexpected character 'Ⓐ' (near: Ⓐ (id INT PRIMARY KEY);)\n"),
 'unassigned': (2,
                '',
                "[xiryu] ERROR: unassigned.sql:1: unexpected character '\\u1c89' (near: \\u1c89 (id INT PRIMARY "
                'KEY);)\n'),
 'cjk': (2,
         '',
         "[xiryu] ERROR: cjk.sql:1: invalid table or schema '日本'; must match [A-Za-z_][A-Za-z0-9_]* (near: CREATE "
         'TABLE 日本 ( id INT PRIMARY KEY ))\n'),
 'arabic_digit': (2, '', "[xiryu] ERROR: arabic_digit.sql:1: unexpected character '٣' (near: ٣);)\n"),
 'superscript': (2, '', "[xiryu] ERROR: superscript.sql:1: unexpected character '²' (near: ²);)\n"),
 'skipped_word': (0, 'dialect postgres\n\ntable u {\n  col id pk\n}\n\nmigration {\n}\n', ''),
 'skipped_word_15_1': (0, 'dialect postgres\n\ntable u {\n  col id pk\n}\n\nmigration {\n}\n', ''),
 'kawi_table': (2,
                '',
                "[xiryu] ERROR: kawi_table.sql:1: invalid table or schema '\\U00011f04'; must match "
                '[A-Za-z_][A-Za-z0-9_]* (near: CREATE TABLE \\U00011f04 ( id INT PRIMARY KEY ))\n')}


def _rust_table(name: str) -> list[tuple[int, int]]:
    text = PY_TEXT_RS.read_text(encoding="utf-8")
    body = re.search(rf"const {name}: &\[[^\]]*\] = &\[(.*?)\n\];", text, re.S)
    assert body is not None, name
    if name == "DECIMAL_ZEROS":
        return [(int(z, 16), int(z, 16) + 9) for z in re.findall(r"0x([0-9A-F]+)", body.group(1))]
    return [(int(a, 16), int(b, 16)) for a, b in re.findall(r"\(0x([0-9A-F]+), 0x([0-9A-F]+)\)", body.group(1))]


def _py_table(name: str) -> list[tuple[int, int]]:
    table = getattr(py_text, name)
    return [(z, z + 9) for z in table] if name == "DECIMAL_ZEROS" else [tuple(r) for r in table]


def _ranges(pred) -> list[tuple[int, int]]:
    """The non-ASCII code points for which `pred(ch)` holds in this Python, as inclusive ranges."""
    out: list[tuple[int, int]] = []
    start = None
    for cp in range(0x80, 0x110000):
        if pred(chr(cp)):
            if start is None:
                start = cp
        elif start is not None:
            out.append((start, cp - 1))
            start = None
    if start is not None:
        out.append((start, 0x10FFFF))
    return out


def _points(ranges: list[tuple[int, int]]) -> set[int]:
    return {cp for lo, hi in ranges for cp in range(lo, hi + 1)}


def _pinned_repr(s: str) -> str:
    """`repr(s)` as Python would write it if its `str.isprintable()` were `py_text.isprintable`."""
    quote = '"' if "'" in s and '"' not in s else "'"
    out = []
    for ch in s:
        cp = ord(ch)
        if ch in ("\\", quote):
            out.append("\\" + ch)
        elif ch in "\t\n\r":
            out.append({"\t": "\\t", "\n": "\\n", "\r": "\\r"}[ch])
        elif py_text.isprintable(ch):
            out.append(ch)
        else:
            out.append(f"\\x{cp:02x}" if cp <= 0xFF else f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}")
    return quote + "".join(out) + quote


class PyTextTablesTest(unittest.TestCase):
    """`xiryu-forge/py_text.py` and the native `py_text.rs` hold the same tables, pinned to Unicode
    15.1 (Python 3.13), so neither frontend depends on the Unicode database of the Python that runs
    it. Python's own `repr` still does: `printable` (every CLI message line) makes up for it."""

    NAMES = ("NON_PRINTABLE", "ALPHA", "ALNUM", "DECIMAL_ZEROS", "UNASSIGNED_14")
    PREDICATES = {
        "NON_PRINTABLE": lambda ch: not ch.isprintable(),
        "ALPHA": str.isalpha,
        "ALNUM": str.isalnum,
        "DECIMAL_ZEROS": str.isdecimal,
    }

    def test_rust_and_python_tables_are_equal(self) -> None:
        for name in self.NAMES:
            with self.subTest(table=name):
                self.assertEqual(_rust_table(name), _py_table(name))

    def test_tables_against_this_python(self) -> None:
        """On Python 3.13 the tables are its own; on another Python every property that differs lies
        in `UNASSIGNED_14`, which holds exactly the code points Unicode 14.0 (Python 3.11) leaves
        unassigned (and so every one a later Unicode assigns)."""
        unassigned_14 = _points(_py_table("UNASSIGNED_14"))
        cn_here = {cp for cp in range(0x80, 0x110000) if unicodedata.category(chr(cp)) == "Cn"}
        if unicodedata.unidata_version == "14.0.0":
            self.assertEqual(unassigned_14, cn_here)
        else:
            self.assertLessEqual(cn_here, unassigned_14)
        for name, pred in self.PREDICATES.items():
            with self.subTest(table=name):
                diff = _points(_py_table(name)) ^ _points(_ranges(pred))
                if unicodedata.unidata_version == TABLE_UNICODE:
                    self.assertEqual(diff, set())
                else:
                    self.assertLessEqual(diff, unassigned_14, sorted(hex(c) for c in diff - unassigned_14)[:10])
        for lo, _ in _py_table("DECIMAL_ZEROS"):
            self.assertEqual([py_text.decimal(chr(lo + i)) for i in range(10)], list(range(10)), hex(lo))

    def test_printable_repr_is_the_same_on_every_python(self) -> None:
        """For every code point, `printable(repr(ch))` with this Python's `repr` equals it with the
        pinned `repr` (`_pinned_repr`, what the native `py_repr` writes): the bytes a message shows
        do not depend on the Python."""
        bad = []
        for cp in range(0x110000):
            ch = chr(cp)
            if py_text.printable(repr(ch)) != py_text.printable(_pinned_repr(ch)):
                bad.append(hex(cp))
        self.assertEqual(bad[:10], [])
        for s in ("it's", "'\"", "a\\b\t", "\U0002ebf0'\u1c89\x1f\u200b"):
            self.assertEqual(py_text.printable(repr(s)), py_text.printable(_pinned_repr(s)))


class NativeRunnerIsByteExactTest(unittest.TestCase):
    """`native_cli.run_native` keeps the bytes a binary wrote: `\\r\\n` and `\\n` are different output
    (so no test here compares through a newline translation)."""

    def test_crlf_and_lf_are_distinguished(self) -> None:
        import native_cli
        code = "import sys; sys.stdout.buffer.write(b'e\\r\\n'); sys.stderr.buffer.write(b'f\\n')"
        p = native_cli.run_exe(Path(sys.executable), ["-c", code])
        self.assertEqual((p.stdout, p.stderr), ("e\r\n", "f\n"))
        self.assertNotEqual(p.stdout, "e\n")


if __name__ == "__main__":
    unittest.main()
