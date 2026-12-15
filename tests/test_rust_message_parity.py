"""Issue #127: messages that differed between `xiryu.py` and the native `xiryu` binary.

Every case runs the native binary and `xiryu.py` (with the Rust forge backend and with the pure
Python one) and compares exit code, stdout and stderr byte for byte. Some cases also pin the
message, so that both frontends cannot drift together.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from test_rust_xiryu_cli_parity import _find_native_xiryu, _run_py_backend, _run_rs

REPO = Path(__file__).resolve().parents[1]
PY_TEXT_RS = REPO / "xiryu-forge-rs" / "src" / "py_text.rs"
TABLE_UNICODE = "15.1.0"


def _bmc(body: str) -> str:
    return "mode bmc\nsteps 2\n" + body


class _ParityCase(unittest.TestCase):
    def setUp(self) -> None:
        self.native = _find_native_xiryu()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def write(self, name: str, text: str) -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def same(self, args: list[str], rc: int | None = None, stderr: str | None = None):
        """Native == xiryu.py (Rust forge backend) == xiryu.py (pure Python), byte for byte."""
        args = [str(a) for a in args]
        rs = _run_rs(self.native, args)
        for backend in ("rust", "python"):
            py = _run_py_backend(args, backend)
            self.assertEqual((rs.returncode, rs.stdout, rs.stderr), (py.returncode, py.stdout, py.stderr),
                             f"native vs xiryu.py ({backend} forge) for {args!r}")
        if rc is not None:
            self.assertEqual(rs.returncode, rc, rs)
        if stderr is not None:
            self.assertEqual(rs.stderr.replace(str(self.tmp) + "/", ""), stderr)
        return rs


class XryMessageParityTest(_ParityCase):
    def check(self, body: str, rc: int | None = 2, stderr: str | None = None):
        return self.same(["check", self.write("s.xry", _bmc(body))], rc, stderr)

    def test_identifier_characters_are_ascii(self) -> None:
        # Names are ASCII: any other character ends the token (U+1C89 is unassigned in Unicode 15.1
        # and assigned in 16.0; the message no longer depends on either frontend's Unicode table).
        self.check("var a\nforbid a\u1c89\n",
                   stderr="[xiryu] SPEC ERROR: s.xry:4: Unexpected character '\\u1c89' in expression 'a\\u1c89'\n")
        self.check("var a\nforbid a\u00e9\n",
                   stderr="[xiryu] SPEC ERROR: s.xry:4: Unexpected character '\u00e9' in expression 'a\u00e9'\n")
        for body in ("var a\nforbid a\u03b1\n", "var a\nforbid \u00e9\n", "var a\nforbid a\u0663\n",
                     "var a\nforbid a\u093e\n", "set m : 0..1\nforbid \u00e9[0]\n", "set m : 0..1\nforbid a\u00e9[0]\n",
                     "map m : a -> bool\nforbid m[a]\u00e9\n", "var a\nforbid a\u24b6\n"):
            with self.subTest(body=body):
                self.check(body)

    def test_repr_escapes_like_python(self) -> None:
        self.check("var a\nforbid a\u200b\n",
                   stderr="[xiryu] SPEC ERROR: s.xry:4: Unexpected character '\\u200b' in expression 'a\\u200b'\n")
        self.check("var a\nforbid a\U000e0001\n",
                   stderr="[xiryu] SPEC ERROR: s.xry:4: Unexpected character '\\U000e0001' in expression "
                          "'a\\U000e0001'\n")
        for ch in ("\u00ad", "\u2060", "\ufeff", "\U0010ffff", "\ue000"):
            with self.subTest(ch=repr(ch)):
                self.check(f"var a\nforbid a{ch}\n")
        # Unicode spaces separate tokens in both frontends.
        for ch in ("\u00a0", "\u3000"):
            with self.subTest(ch=repr(ch)):
                self.check(f"var a\nforbid a{ch}\n", rc=1)

    def test_int_range_messages(self) -> None:
        nines = "9" * 30
        self.check(f"int c 0..{nines}\nforbid c == 1\n",
                   stderr=f"[xiryu] SPEC ERROR: s.xry:3: 'c' has too many values; an enum/int may have at most "
                          f"1024: 'int c 0..{nines}'\n")
        self.check("int c 0..2000\nforbid c == 1\n",
                   stderr="[xiryu] SPEC ERROR: s.xry:3: 'c' has 2001 values; an enum/int may have at most 1024: "
                          "'int c 0..2000'\n")
        long_name = "c" * 90
        enum = "enum e = " + " | ".join(f"v{i}" for i in range(1100))
        for body in ("int c 0..99999999999999\nforbid c == 1\n", "int c 0..999999999999999\nforbid c == 1\n",
                     "int c -5..-7\nforbid false\n", "int c 0..3x\nforbid false\n",
                     f"int {long_name} 0..2000\nforbid false\n", enum + "\nforbid false\n",
                     f"int c 99999999999999999999999999999999999999999..{nines}\nforbid false\n",
                     # The form is Python's regex: no spaces around `..`, no `+`, Unicode digits.
                     "int c 0 .. 3\nforbid c == 1\n", "int c +0..3\nforbid c == 1\n"):
            with self.subTest(body=body[:40]):
                self.check(body)
        self.check("int c\t0..3\nforbid c == 1\n", rc=1)
        # `\d` is Unicode in Python's `re`: `٣` is 3 (a verdict, not an error).
        self.check("int c 0..\u0663\nforbid c == 3\n", rc=1)


class RefineMessageParityTest(_ParityCase):
    DESIGN = _bmc("int x 0..2\nvar b\ninit x == 0\nforbid x == 2\naction s: x == 0 => next.x == 1\n")
    MAP_DESIGN = _bmc("int x 0..2\nmap q : a -> bool\nvar b\ninit x == 0\nforbid x == 2\n"
                      "action s: x == 0 => next.x == 1\n")
    REQ = _bmc("map n : a -> 0..2\nmap f : a -> bool\ninit n[a] == 0\nforbid n[a] == 2\n"
               "action s: n[a] == 0 => next.n[a] == 1\n")
    PLAIN_REQ = _bmc("int n 0..2\nvar f\ninit n == 0\nforbid n == 2\naction s: n == 0 => next.n == 1\n")

    def refine(self, design: str, req: str, mapping: str, stderr: str | None = None):
        files = [self.write(n, t) for n, t in (("d.xry", design), ("r.xry", req), ("map.txt", mapping))]
        return self.same(["refine", *files], 2, stderr)

    def test_integer_right_side_resolves_map_cells(self) -> None:
        # The design has no maps: `x[a]` on a plain int is "not a map", as for boolean right sides.
        self.refine(self.DESIGN, self.REQ, "n[a] := x[a]\nf[a] := b\n",
                    "[xiryu] SPEC ERROR: map.txt:1: 'x' is not a map, so 'x[a]' cannot index it\n")
        self.refine(self.DESIGN, self.REQ, "n[a] := unknown[z]\nf[a] := b\n",
                    "[xiryu] SPEC ERROR: map.txt:1: Undeclared map 'unknown' in 'unknown[z]'\n")
        for design, req, mapping in ((self.DESIGN, self.REQ, "n[a] := x + q[a]\nf[a] := b\n"),
                                     (self.DESIGN, self.REQ, "rank := x[a]\nn[a] := x\nf[a] := b\n"),
                                     (self.DESIGN, self.PLAIN_REQ, "n := x[a]\nf := b\n"),
                                     (self.MAP_DESIGN, self.REQ, "n[a] := x[a]\nf[a] := b\n"),
                                     (self.MAP_DESIGN, self.REQ, "n[a] := x + q[a]\nf[a] := b\n")):
            with self.subTest(mapping=mapping):
                self.refine(design, req, mapping)

    def test_missing_mapping_has_no_file_name(self) -> None:
        self.refine(self.DESIGN, self.REQ, "n[a] := x\n", "[xiryu] SPEC ERROR: Missing mapping for: f[a]\n")
        self.refine(self.DESIGN, self.PLAIN_REQ, "n := x\n", "[xiryu] SPEC ERROR: Missing mapping for: f\n")


class StructureMessageParityTest(_ParityCase):
    MAPS = _bmc("map m : a | b -> bool = false\nint c 0..3\ninit c == 0\nforbid c == 3\n"
                "action go(k in m): not m[k] => next.m[k]\naction inc: c < 2 => next.c == c + 1\n")
    # `nextx` is a bool variable whose name starts with `next`.
    PLAIN = _bmc("var nextx\nvar y\ninit not nextx\nforbid y\naction go: not nextx => next.nextx\n")

    def structure(self, text: str, *args: str, rc: int = 2, stderr: str | None = None):
        return self.same(["structure", self.write("s.xry", text), *args], rc, stderr)

    def test_symmetry_errors(self) -> None:
        for arg, msg in (
            ("m[a]:m[a]", "--symmetry requires distinct variables (`v != w`), got 'm[a]:m[a]'"),
            ("m[a]:m[b],m[a]:m[b]",
             "--symmetry variables must be pairwise disjoint (involution), duplicate in 'm[a]:m[b],m[a]:m[b]'"),
            ("m[a]:m[b],", "invalid --symmetry spec 'm[a]:m[b],': empty pair entry"),
            ("m[a]:m[b]:m[a]", "invalid --symmetry pair 'm[a]:m[b]:m[a]': expected `v:w`"),
            (" ", "--symmetry requires at least one `v:w` variable pair"),
            ("m[a]:", "invalid --symmetry pair 'm[a]:': expected non-empty `v:w`"),
            ("m[a]:c", "--symmetry pair 'm[a]:c' has incompatible kinds/domains ('m[a]' vs 'c')"),
            ("zz:m[b]", "--symmetry: unknown state variable 'zz'"),
            ("m[a:m[b]", "invalid --symmetry spec 'm[a:m[b]': unbalanced brackets"),
        ):
            with self.subTest(arg=arg):
                self.structure(self.MAPS, "--symmetry", arg, stderr=f"[xiryu] ERROR: {msg}\n")
        self.structure(self.PLAIN, "--symmetry", "y:y")

    def test_integer_expression_errors(self) -> None:
        self.structure(self.MAPS, "--conserve", "1 m[b]",
                       stderr="[xiryu] SPEC ERROR: --conserve: unexpected trailing token 'm[b]' in integer "
                              "expression '1 m[b]'\n")
        self.structure(self.MAPS, "--monotone", "m[a] + 1",
                       stderr="[xiryu] SPEC ERROR: line 1: Arithmetic/ordered comparison is only supported on "
                              "`int` variables, not bool 'm[a]'\n")
        for args in (["--conserve", " 1 c "], ["--conserve", ""], ["--conserve", "#"], ["--conserve", "c +"],
                     ["--monotone", ""], ["--monotone", "1 c"], ["--terminal", " "]):
            with self.subTest(args=args):
                self.structure(self.MAPS, *args)
        for args in (["--monotone", "y + 1"], ["--monotone", "nextx + 1"], ["--monotone", "next.nextx"],
                     ["--conserve", "1 y"]):
            with self.subTest(args=args):
                self.structure(self.PLAIN, *args)

    def test_monotone_bool_variable_named_next(self) -> None:
        # Decided from the tokens, not from the message text: `nextx` is a latch (a verdict).
        rs = self.structure(self.PLAIN, "--checks", "none", "--monotone", "nextx", rc=0)
        self.assertIn("[structure] monotone: MONOTONE (latch: true -> true): nextx ", rs.stdout)

    def test_first_malformed_actions_entry_is_reported(self) -> None:
        for args, msg in (
            (["--actions", "go(a),,x", "--actions", ","],
             "invalid --actions entry 'go(a),,x': action names must be non-empty"),
            (["--actions", "go(a", "--actions", ","], "invalid --actions entry 'go(a': unbalanced brackets"),
            (["--actions", "go(a)", "--actions", "zz"],
             "unknown action 'zz' in --actions (declared: go(a), go(b), inc)"),
        ):
            with self.subTest(args=args):
                self.structure(self.MAPS, *args, stderr=f"[xiryu] ERROR: {msg}\n")
        # The spec is read first, as in xiryu.py.
        rs = _run_rs(self.native, ["structure", "--actions", ",", str(self.tmp / "missing.xry")])
        self.assertNotIn("--actions", rs.stderr)


class CliWhitespaceParityTest(_ParityCase):
    """CLI expressions use Python's `str.isspace()` / `str.strip()` (`\\x1c`..`\\x1f` are spaces)."""

    SPEC = _bmc("var x\naction a: true => unchanged(x)\nforbid false\n")

    def test_python_whitespace_in_cli_expressions(self) -> None:
        spec = self.write("w.xry", self.SPEC)
        deep = "not " * 99 + "not\x1fx"
        for expr in ("not\x1fx", "\x1fx", "x\x1c", "\x1d", "x\x1e", "\u3000x", "not\u2028x", deep):
            for flag in ("--monotone", "--terminal", "--conserve", "--symmetry"):
                with self.subTest(flag=flag, expr=expr[:12]):
                    self.same(["structure", spec, "--checks", "none", flag, expr])
        maps = self.write("m.xry", _bmc("map m : a | b -> bool = false\nforbid false\n"
                                        "action go(k in m): not m[k] => next.m[k]\n"))
        self.same(["structure", maps, "--checks", "none", "--monotone", "m[\x1fa]"], rc=0)
        files = [self.write(n, t) for n, t in (("d.xry", RefineMessageParityTest.DESIGN),
                                               ("r.xry", RefineMessageParityTest.DESIGN), ("map.txt", "x := x\nb := b\n"))]
        for expr in ("\x1f", "\x1fb"):
            with self.subTest(refine_terminal=expr):
                self.same(["refine", "--check-deadlock-free", "--terminal", expr, *files])


class SourceLocationParityTest(_ParityCase):
    """`SPEC ERROR` locations name the spec as xiryu.py does: `structure` by file name (the path as
    given for a stream such as /dev/stdin), `refine` by the path as given, `check` / `meta` by
    `line N` for a stream."""

    BAD = _bmc("var x\nforbid y\n")

    def run_both(self, args: list[str], stdin_path: Path | None, pipe: bool):
        """Native == xiryu.py with stdin redirected from `stdin_path` (a file, or a pipe)."""
        env = {k: v for k, v in os.environ.items() if k not in ("XIRYU_NO_RUST_FORGE", "XIRYU_REQUIRE_RUST_FORGE")}
        out = []
        for cmd in ([str(self.native)], [sys.executable, str(REPO / "xiryu.py")]):
            with open(stdin_path if stdin_path and not pipe else os.devnull, "rb") as fh:
                p = subprocess.run([*cmd, *args], cwd=str(self.tmp), env=env, capture_output=True, timeout=120,
                                   stdin=None if pipe else fh,
                                   input=stdin_path.read_bytes() if pipe else None)
            out.append((p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")))
        self.assertEqual(out[0], out[1], args)
        return out[0]

    def test_locations(self) -> None:
        sub = self.tmp / "sub"
        sub.mkdir()
        bad = sub / "bad.xry"
        bad.write_text(self.BAD, encoding="utf-8")
        d = self.write("d.xry", RefineMessageParityTest.DESIGN)
        m = self.write("map.txt", "x := x\nb := b\n")
        msg = "Undeclared variable 'y' in 'y'"
        for args, stdin, want in (
            (["structure", "/dev/stdin"], bad, "/dev/stdin:4"),
            (["structure", "./sub//bad.xry"], None, "bad.xry:4"),
            (["check", "/dev/stdin"], bad, "line 4"),
            (["meta", "/dev/stdin"], bad, "line 4"),
            (["refine", "/dev/stdin", str(d), str(m)], bad, "/dev/stdin:4"),
            (["refine", "./sub//bad.xry", str(d), str(m)], None, "sub/bad.xry:4"),
            (["refine", str(d), "sub/../sub/bad.xry", str(m)], None, "sub/../sub/bad.xry:4"),
        ):
            for pipe in ((False, True) if stdin else (False,)):
                with self.subTest(args=args, pipe=pipe):
                    rc, _, err = self.run_both(args, stdin, pipe)
                    self.assertEqual((rc, err), (2, f"[xiryu] SPEC ERROR: {want}: {msg}\n"))


class SqlLexerParityTest(unittest.TestCase):
    """The SQL lexer reads words with Python's `str.isalpha()` / `str.isalnum()`."""

    def test_non_ascii_words_and_digits(self) -> None:
        sys.path.insert(0, str(REPO / "xiryu-forge"))
        import rust_bridge
        import sql_extract
        from test_rust_sql_extract_parity import _find_forge

        forge = _find_forge()
        cases = {
            "mark": "CREATE TABLE a\u093e (id INT PRIMARY KEY);\n",
            "circled": "CREATE TABLE \u24b6 (id INT PRIMARY KEY);\n",
            "unassigned": "CREATE TABLE u\u1c89 (id INT PRIMARY KEY);\n",
            "cjk": "CREATE TABLE \u65e5\u672c (id INT PRIMARY KEY);\n",
            "arabic_digit": "CREATE TABLE u (id INT PRIMARY KEY, n INT DEFAULT \u0663);\n",
            "superscript": "CREATE TABLE u (id INT PRIMARY KEY, n INT DEFAULT \u00b2);\n",
            "skipped_word": "CREATE TABLE u (id INT PRIMARY KEY) WITH (\u00e9 = 1);\n",
        }
        with tempfile.TemporaryDirectory() as td:
            for name, text in cases.items():
                with self.subTest(case=name):
                    path = Path(td) / f"{name}.sql"
                    path.write_text(text, encoding="utf-8")
                    results = []
                    for run in (lambda: sql_extract.extract_sql_migration([path]),
                                lambda: rust_bridge.sql_extract_rust([path], forge_bin_path=forge)):
                        try:
                            with mock.patch.object(rust_bridge, "active_forge_bin", return_value=None):
                                results.append(("ok", run()))
                        except sql_extract.SqlExtractError as e:
                            results.append(("error", str(e)))
                    self.assertEqual(results[0], results[1])
                    self.assertEqual(results[0][0], "ok" if name == "skipped_word" else "error", results[0])


def _rust_table(name: str) -> list[tuple[int, int]]:
    text = PY_TEXT_RS.read_text(encoding="utf-8")
    body = re.search(rf"const {name}: &\[[^\]]*\] = &\[(.*?)\n\];", text, re.S)
    assert body is not None, name
    if name == "DECIMAL_ZEROS":
        return [(int(z, 16), int(z, 16) + 9) for z in re.findall(r"0x([0-9A-F]+)", body.group(1))]
    return [(int(a, 16), int(b, 16)) for a, b in re.findall(r"\(0x([0-9A-F]+), 0x([0-9A-F]+)\)", body.group(1))]


def _ranges(pred) -> list[tuple[int, int]]:
    """The non-ASCII code points for which `pred(ch)` holds in this Python, as inclusive ranges
    (how the tables of `py_text.rs` are generated, under Python 3.13)."""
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


class PyTextTablesTest(unittest.TestCase):
    """The Unicode tables of `py_text.rs` are Python 3.13's (Unicode 15.1). Under another Python
    they may differ only at code points whose assignment changed between the two versions."""

    PREDICATES = {
        "NON_PRINTABLE": lambda ch: not ch.isprintable(),
        "ALPHA": str.isalpha,
        "ALNUM": str.isalnum,
        "DECIMAL_ZEROS": str.isdecimal,
    }

    def test_tables_match_this_python(self) -> None:
        version = tuple(int(x) for x in unicodedata.unidata_version.split("."))
        pinned = tuple(int(x) for x in TABLE_UNICODE.split("."))
        nonprint_151 = _points(_rust_table("NON_PRINTABLE"))
        for name, pred in self.PREDICATES.items():
            with self.subTest(table=name):
                table = _points(_rust_table(name))
                here = _points(_ranges(pred))
                diff = table ^ here
                if version == pinned:
                    self.assertEqual(diff, set())
                elif version < pinned:
                    # Assigned in 15.1, unassigned (Cn) in this Python.
                    self.assertEqual({cp for cp in diff if unicodedata.category(chr(cp)) != "Cn"}, set())
                else:
                    # Unassigned (non-printable) in 15.1, assigned in this Python.
                    self.assertTrue(diff <= nonprint_151, sorted(diff - nonprint_151)[:10])
        # Every decimal-digit run is ten long and starts at the digit 0.
        for lo, _ in _rust_table("DECIMAL_ZEROS"):
            if unicodedata.category(chr(lo)) != "Cn":
                self.assertEqual([unicodedata.decimal(chr(lo + i)) for i in range(10)], list(range(10)), hex(lo))


if __name__ == "__main__":
    unittest.main()
