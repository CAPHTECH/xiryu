"""Native `domain sql-extract` / `domain extract` and the standalone `xiryu-forge sql-extract` /
`config-extract` commands (Issue #137 Phase 1b, from test_rust_sql_extract_parity.py and
test_rust_config_extract_parity.py).

The outputs and error messages those parity tests compared (showcase migrations, dialect cases, the
fail-closed error matrices, duplicate JSON keys, BOM / multibyte input, relative paths, shipped config
fixtures) are in the golden corpus `extract`, as native `xiryu domain ...` runs. What stays here: the
standalone forge commands agreeing with the native frontend, `-o`, and inputs a golden case cannot
carry (an undecodable file name, the JSON-vs-YAML parse report)."""
from __future__ import annotations

import ast
import os
import sys
import tempfile
import unittest
from pathlib import Path

from native_cli import REPO, forge_bin, run_exe, run_native

FIXTURES_DIR = REPO / "examples" / "infra" / "fixtures"
SAFE_DIR = REPO / "examples" / "db" / "sql_pr_safe"


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


class NativeSqlExtractTest(unittest.TestCase):
    def test_standalone_forge_matches_native_and_writes_output(self) -> None:
        args = ["--releases", SAFE_DIR / "releases.toml", "--horizon", "14", SAFE_DIR]
        nat = run_native(["domain", "sql-extract", *args])
        self.assertEqual(nat.returncode, 0, nat.stderr)
        self.assertIn("dialect postgres\n", _lf(nat.stdout))
        self.assertIn("horizon 14\n", _lf(nat.stdout))
        cli = run_exe(forge_bin(), ["sql-extract", *args])
        self.assertEqual((cli.returncode, _lf(cli.stdout)), (0, _lf(nat.stdout)), cli.stderr)
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out.sqlm"
            wrote = run_exe(forge_bin(), ["sql-extract", *args, "-o", out])
            self.assertEqual(wrote.returncode, 0, wrote.stderr)
            self.assertIn("[domain-sql-extract] Wrote", wrote.stdout)
            self.assertEqual(out.read_text(encoding="utf-8"), _lf(nat.stdout))

    def test_undecodable_file_name_in_a_directory_fails_closed(self) -> None:
        """A migration whose name is not UTF-8 is never silently left out (Linux; other systems cannot
        create such a name, so there the reduced form checks that the directory walk reads the valid file)."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "mig"
            d.mkdir()
            (d / "001_init.sql").write_text("CREATE TABLE u (id INT PRIMARY KEY, n INT);\n", encoding="utf-8")
            if sys.platform.startswith("linux"):
                with open(os.path.join(os.fsencode(d), b"002_\xff.sql"), "wb") as f:
                    f.write(b"DROP TABLE u;\n")
                p = run_native(["domain", "sql-extract", d])
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertTrue(p.stderr.startswith("[xiryu] ERROR: "), p.stderr)
                self.assertEqual(p.stdout, "")
            else:
                p = run_native(["domain", "sql-extract", d])
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("table u {", _lf(p.stdout))


class NativeConfigExtractTest(unittest.TestCase):
    def test_broken_json_reports_the_json_error_then_yaml(self) -> None:
        """Issue #75: input that looks like JSON (a Terraform plan) and is neither JSON nor YAML is reported
        as a JSON parse error, then the YAML one; valid YAML flow style still parses."""
        yaml_part = " (not YAML either: YAML parse error at line 1: unclosed '[' or '{')\n"
        cases = (
            ('{"resource": {"aws_s3_bucket": {"b": {"acl": "private",}}\n',
             "JSON parse error at line 1: Expecting property name enclosed in double quotes"),
            ('{\n  "planned_values": {\n    "root_module": [1, 2,\n}\n', "JSON parse error at line 4: Expecting value"),
            ("[1, 2\n", "JSON parse error at line 2: Expecting ',' or ']' delimiter"),
        )
        with tempfile.TemporaryDirectory() as td:
            for text, want in cases:
                with self.subTest(text=text):
                    (Path(td) / "plan.json").write_text(text, encoding="utf-8")
                    p = run_native(["domain", "extract", "auto", "plan.json"], cwd=td)
                    self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", f"[xiryu] ERROR: {want}{yaml_part}"))
        flow = b"{services: {web: {image: nginx}}}\n"  # YAML flow mapping, not JSON
        p = run_native(["domain", "extract", "auto", "-"], stdin_bytes=flow)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("domain extract compose", p.stdout.splitlines()[0])

    def test_standalone_forge_matches_native_writes_output_and_rejects_bad_format(self) -> None:
        src = FIXTURES_DIR / "compose_safe.yml"
        nat = run_native(["domain", "extract", "compose", src, "--emit-pools"])
        self.assertEqual(nat.returncode, 0, nat.stderr)
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "sub" / "out.dsl"
            p = run_exe(forge_bin(), ["config-extract", "compose", src, "--emit-pools", "-o", out])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("[domain-extract] Wrote", p.stdout)
            self.assertEqual(out.read_text(encoding="utf-8"), _lf(nat.stdout))
        bad = run_exe(forge_bin(), ["config-extract", "bogus", src])
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        self.assertIn("[xiryu] ERROR:", bad.stderr)


class ExtractorWrapperShapeTest(unittest.TestCase):
    """`sql_extract.py` / `config_extract.py` stay thin forge wrappers (Issue #137 P2a).

    The pure-Python extractors were deleted; the Rust forge is the only implementation. This fails if a
    helper, a constant or an inline fallback grows back: the top-level names must equal the allowlist, and
    every function body must be `[docstring] import rust_bridge; return rust_bridge.<op>(...)`."""

    ALLOWED = {
        "sql_extract.py": {
            "SqlExtractError", "SUPPORTED_DIALECTS", "SUPPORTED_POLICIES", "MAX_HORIZON",
            "extract_sql_migration",
        },
        "config_extract.py": {
            "ConfigExtractError", "SUPPORTED_FORMATS", "SAFE_IGNORABLE_K8S_KINDS", "detect_format",
            "extract_compose", "extract_k8s", "extract_terraform", "extract_config",
        },
    }
    ALLOWED_IMPORTS = {"__future__", "collections.abc", "pathlib", "runner"}

    def test_only_constants_error_class_and_forge_wrappers(self) -> None:
        for name, allowed in self.ALLOWED.items():
            with self.subTest(module=name):
                tree = ast.parse((REPO / "xiryu-forge" / name).read_text(encoding="utf-8"))
                defined: set[str] = set()
                for node in tree.body[1:]:  # [0] is the module docstring
                    if isinstance(node, ast.ImportFrom):
                        self.assertIn(node.module, self.ALLOWED_IMPORTS)
                    elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                        self.assertIsInstance(target, ast.Name)
                        defined.add(target.id)
                    elif isinstance(node, ast.ClassDef):
                        self.assertEqual(len(node.body), 1, f"{node.name} must hold only its docstring")
                        defined.add(node.name)
                    elif isinstance(node, ast.FunctionDef):
                        body = node.body[1:] if ast.get_docstring(node) else node.body
                        self.assertEqual(len(body), 2, f"{node.name} must only delegate to rust_bridge")
                        self.assertEqual(ast.unparse(body[0]), "import rust_bridge")
                        ret = body[1]
                        self.assertIsInstance(ret, ast.Return)
                        self.assertIsInstance(ret.value, ast.Call)
                        self.assertTrue(ast.unparse(ret.value.func).startswith("rust_bridge."), node.name)
                        defined.add(node.name)
                    else:
                        self.fail(f"unexpected top-level statement in {name}: {ast.unparse(node)[:80]}")
                self.assertEqual(defined, allowed)


if __name__ == "__main__":
    unittest.main()
