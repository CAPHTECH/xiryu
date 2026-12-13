"""Differential A/B parity tests between Rust `xiryu-forge sql-extract` and pure Python."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO

import runner
import rust_bridge
import sql_extract

XIRYU_PY = str(REPO / "xiryu.py")


def _find_forge() -> Path:
    bin_path = rust_bridge.resolve_forge_bin()
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
        raise AssertionError(
            f"xiryu-forge binary not built or not executable: {bin_path} "
            "(run `cd xiryu-forge-rs && cargo build --release`)"
        )
    rust_bridge._require_forge(bin_path)
    return bin_path


def _extract_python(
    inputs,
    *,
    dialect: str | None = None,
    releases_path: Path | str | None = None,
    allow_rollback: bool = False,
    horizon: int | None = None,
    checks=None,
) -> str:
    with mock.patch.object(rust_bridge, "active_forge_bin", return_value=None):
        return sql_extract.extract_sql_migration(
            inputs,
            dialect=dialect,
            releases_path=releases_path,
            allow_rollback=allow_rollback,
            horizon=horizon,
            checks=checks,
        )


def _run_cli(cmd: list[str], *, use_rust: bool | None = None, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if use_rust is True:
        env.pop("XIRYU_NO_RUST_FORGE", None)
        env["XIRYU_REQUIRE_RUST_FORGE"] = "1"
    elif use_rust is False:
        env.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        env["XIRYU_NO_RUST_FORGE"] = "1"
    return subprocess.run(
        cmd,
        cwd=str(REPO),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


class RustSqlExtractParityTest(unittest.TestCase):
    def _assert_extract_parity(
        self,
        inputs,
        *,
        dialect: str | None = None,
        releases_path: Path | str | None = None,
        allow_rollback: bool = False,
        horizon: int | None = None,
        checks=None,
        check_standalone: bool = True,
    ) -> str:
        forge_bin = _find_forge()
        py_sqlm = _extract_python(
            inputs,
            dialect=dialect,
            releases_path=releases_path,
            allow_rollback=allow_rollback,
            horizon=horizon,
            checks=checks,
        )
        rs_sqlm = rust_bridge.sql_extract_rust(
            inputs,
            dialect=dialect,
            releases_path=releases_path,
            allow_rollback=allow_rollback,
            horizon=horizon,
            checks=checks,
            forge_bin_path=forge_bin,
        )
        self.assertEqual(py_sqlm, rs_sqlm)

        if check_standalone:
            raw_inputs = [str(inputs)] if isinstance(inputs, (str, Path)) else [str(x) for x in inputs]
            cli_args = [str(forge_bin), "sql-extract"]
            if dialect is not None:
                cli_args.extend(["--dialect", dialect])
            if releases_path is not None:
                cli_args.extend(["--releases", str(releases_path)])
            if allow_rollback:
                cli_args.append("--allow-rollback")
            if horizon is not None:
                cli_args.extend(["--horizon", str(horizon)])
            if checks is not None:
                if isinstance(checks, str):
                    cli_args.extend(["--checks", checks])
                else:
                    for c in checks:
                        cli_args.extend(["--checks", c])
            cli_args.extend(raw_inputs)
            proc = _run_cli(cli_args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.replace("\r\n", "\n"), rs_sqlm)

            with tempfile.TemporaryDirectory() as td:
                out_p = Path(td) / "out.sqlm"
                proc_out = _run_cli([*cli_args, "-o", str(out_p)])
                self.assertEqual(proc_out.returncode, 0, proc_out.stderr)
                self.assertEqual(out_p.read_text(encoding="utf-8"), rs_sqlm)
                self.assertIn("[domain-sql-extract] Wrote", proc_out.stdout)

        return rs_sqlm

    def test_showcase_directories_parity(self) -> None:
        safe_dir = REPO / "examples" / "db" / "sql_pr_safe"
        safe_rel = safe_dir / "releases.toml"
        out_safe = self._assert_extract_parity([safe_dir], releases_path=safe_rel, horizon=14)
        self.assertIn("dialect postgres\n", out_safe)
        self.assertIn("horizon 14\n", out_safe)

        unsafe_dir = REPO / "examples" / "db" / "sql_pr_unsafe"
        unsafe_rel = unsafe_dir / "releases.toml"
        out_unsafe = self._assert_extract_parity([unsafe_dir], releases_path=unsafe_rel)
        self.assertIn("drop_column", out_unsafe)

    def test_pg_expand_contract_toml_and_pragmas_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mig_dir = root / "migrations"
            mig_dir.mkdir()
            (mig_dir / "001_init.sql").write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE "public".users (
                      "id" BIGINT PRIMARY KEY,
                      "email" VARCHAR(255) NOT NULL,
                      "deleted_at" TIMESTAMP NULL -- xiryu: soft_delete
                    );
                    """
                ),
                encoding="utf-8",
            )
            (mig_dir / "002_expand.sql").write_text(
                textwrap.dedent(
                    """\
                    ALTER TABLE users ADD COLUMN email_v2 VARCHAR(255) DEFAULT 'pending';
                    ALTER TABLE users ADD CONSTRAINT chk_email CHECK (email_v2 IS NOT NULL) NOT VALID;
                    """
                ),
                encoding="utf-8",
            )
            (mig_dir / "003_backfill.sql").write_text(
                textwrap.dedent(
                    """\
                    UPDATE users SET email_v2 = email WHERE email_v2 IS NULL;
                    ALTER TABLE users VALIDATE CONSTRAINT chk_email;
                    CREATE UNIQUE INDEX CONCURRENTLY idx_users_email_v2 ON users (email_v2);
                    -- xiryu: rolling_deploy v1 -> v2 (pods: 3, min_ready: 2)
                    ALTER TABLE users DROP COLUMN email;
                    """
                ),
                encoding="utf-8",
            )
            rel = root / "releases.toml"
            rel.write_text(
                textwrap.dedent(
                    """\
                    dialect = "postgres"
                    allow_rollback = true
                    horizon = 16
                    checks = ["read_write_safety", "backfill_safety", "soft_delete_integrity"]
                    initial_release = "v1"

                    [[releases]]
                    name = "v1"
                    reads = ["users.id", "users.email"]
                    writes = ["users.id", "users.email"]
                    soft_deletes = ["users"]

                    [[releases]]
                    name = "v2"
                    reads = ["users.id", "users.email_v2"]
                    writes = ["users.email_v2"]
                    """
                ),
                encoding="utf-8",
            )
            out = self._assert_extract_parity(
                [mig_dir],
                releases_path=rel,
                allow_rollback=True,
                horizon=16,
                checks=["read_write_safety,backfill_safety", "soft_delete_integrity"],
            )
            self.assertIn("migration allow_rollback {", out)
            self.assertIn("col deleted_at nullable soft_delete", out)
            self.assertIn("rolling_deploy v1 -> v2", out)

    def test_mysql_online_ddl_modify_change_and_json_manifest_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = root / "releases.json"
            rel.write_text(
                json.dumps(
                    {
                        "dialect": "mysql",
                        "initial_release": "v1",
                        "tables": [
                            {
                                "name": "orders",
                                "columns": [
                                    {"name": "id", "pk": True, "type": "BIGINT"},
                                    {"name": "note", "not_null": True, "type": "VARCHAR(100)"},
                                    {"name": "code", "not_null": False, "type": "INT"},
                                ],
                            }
                        ],
                        "releases": [
                            {"name": "v1", "reads": ["orders.id", "orders.note"], "writes": ["orders.id"]},
                            {"name": "v2", "reads": ["orders.id", "orders.note_v2"], "writes": ["orders.note_v2"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sql_file = root / "001_mysql.sql"
            sql_file.write_text(
                textwrap.dedent(
                    """\
                    ALTER TABLE `orders` ADD COLUMN `status` VARCHAR(32) DEFAULT 'new', ALGORITHM=INSTANT, LOCK=NONE;
                    ALTER TABLE `orders` MODIFY COLUMN `note` VARCHAR(100) NULL, LOCK=NONE;
                    ALTER TABLE `orders` CHANGE COLUMN `code` `code_v2` INT NULL, LOCK=NONE;
                    CREATE INDEX `idx_orders_status` ON `orders` (`status`) ALGORITHM=INPLACE LOCK=NONE;
                    """
                ),
                encoding="utf-8",
            )
            out = self._assert_extract_parity([sql_file], dialect="mysql", releases_path=rel)
            self.assertIn("dialect mysql\n", out)
            self.assertIn("drop_not_null orders.note\n", out)
            self.assertIn("rename_column orders.code -> code_v2\n", out)
            self.assertIn("lock_none", out)

    def test_stdin_cli_and_standalone_parity(self) -> None:
        forge_bin = _find_forge()
        sql_text = (
            "CREATE TABLE items (id INT PRIMARY KEY, sku VARCHAR(64) NOT NULL);\n"
            "CREATE UNIQUE INDEX CONCURRENTLY idx_items_sku ON items (sku);\n"
        )
        p_py = _run_cli(
            [sys.executable, XIRYU_PY, "domain", "sql-extract", "-", "--dialect", "postgres", "--horizon", "8"],
            use_rust=False,
            stdin_text=sql_text,
        )
        p_rs = _run_cli(
            [sys.executable, XIRYU_PY, "domain", "sql-extract", "-", "--dialect", "postgres", "--horizon", "8"],
            use_rust=True,
            stdin_text=sql_text,
        )
        p_cli = _run_cli(
            [str(forge_bin), "sql-extract", "-", "--dialect", "postgres", "--horizon", "8"],
            stdin_text=sql_text,
        )
        self.assertEqual(p_py.returncode, 0, p_py.stderr)
        self.assertEqual(p_rs.returncode, 0, p_rs.stderr)
        self.assertEqual(p_cli.returncode, 0, p_cli.stderr)
        self.assertEqual(p_py.stdout.replace("\r\n", "\n"), p_rs.stdout.replace("\r\n", "\n"))
        self.assertEqual(p_cli.stdout.replace("\r\n", "\n"), p_rs.stdout.replace("\r\n", "\n"))

    def test_concurrently_is_postgres_only_and_outside_transactions(self):
        base = "CREATE TABLE u (id INT PRIMARY KEY, a INT);\n"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "index.sql"
            for unique in ("", "UNIQUE "):
                index = f"CREATE {unique}INDEX CONCURRENTLY idx ON u (a);\n"
                path.write_text(base + index, encoding="utf-8")
                self.assertIn("concurrently", self._assert_extract_parity([path], dialect="postgres"))
                for dialect, sql, reason in (
                    ("mysql", index, "CONCURRENTLY is only supported in PostgreSQL"),
                    ("postgres", "BEGIN;\n" + index + "COMMIT;\n", "cannot run inside a transaction block"),
                ):
                    with self.subTest(unique=unique, dialect=dialect):
                        path.write_text(base + sql, encoding="utf-8")
                        with self.assertRaisesRegex(sql_extract.SqlExtractError, reason) as py:
                            _extract_python([path], dialect=dialect)
                        with self.assertRaisesRegex(sql_extract.SqlExtractError, reason) as rs:
                            rust_bridge.sql_extract_rust([path], dialect=dialect, forge_bin_path=_find_forge())
                        self.assertEqual(str(py.exception), str(rs.exception))

    def test_fail_closed_error_matrix_parity(self) -> None:
        forge_bin = _find_forge()
        self.assertTrue(issubclass(sql_extract.SqlExtractError, runner.XiryuError))

        cases: list[tuple[str, str, str, dict]] = [
            (
                "c1_serial_alter",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\nALTER TABLE u ADD COLUMN seq SERIAL;\n",
                {"expected_fragment": "SERIAL"},
            ),
            (
                "c2_volatile_default",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\nALTER TABLE u ADD COLUMN ts TIMESTAMP DEFAULT now();\n",
                {"expected_fragment": "DEFAULT"},
            ),
            (
                "c3_generated_col",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY, a INT);\nALTER TABLE u ADD COLUMN b INT GENERATED ALWAYS AS (a * 2) STORED;\n",
                {"expected_fragment": "GENERATED"},
            ),
            (
                "c4_inline_unique",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\nALTER TABLE u ADD COLUMN slug TEXT UNIQUE;\n",
                {"expected_fragment": "UNIQUE"},
            ),
            (
                "c5_validate_same_tx",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY, n INT);\nBEGIN;\nALTER TABLE u ADD CONSTRAINT c1 CHECK (n IS NOT NULL) NOT VALID;\nALTER TABLE u VALIDATE CONSTRAINT c1;\nCOMMIT;\n",
                {"expected_fragment": "VALIDATE CONSTRAINT"},
            ),
            (
                "c10_pg_multi_action_validate",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY, n INT, m INT);\nALTER TABLE u ADD CONSTRAINT c1 CHECK (n IS NOT NULL) NOT VALID;\nALTER TABLE u ADD COLUMN z INT, VALIDATE CONSTRAINT c1;\n",
                {"expected_fragment": "VALIDATE CONSTRAINT"},
            ),
            (
                "c6_mysql_check_lock_none",
                "mysql",
                "CREATE TABLE u (id INT PRIMARY KEY, n INT);\nALTER TABLE u ADD CONSTRAINT c1 CHECK (n IS NOT NULL), LOCK=NONE;\n",
                {"expected_fragment": "MySQL ADD CHECK"},
            ),
            (
                "c7_mysql_type_change",
                "mysql",
                "CREATE TABLE u (id INT PRIMARY KEY, n INT);\nALTER TABLE u MODIFY COLUMN n BIGINT, LOCK=NONE;\n",
                {"expected_fragment": "data-type change"},
            ),
            (
                "c8_mysql_backslash",
                "mysql",
                "CREATE TABLE u (id INT PRIMARY KEY, s VARCHAR(20) DEFAULT 'a\\'b');\n",
                {"expected_fragment": "backslash"},
            ),
            (
                "c9_mysql_double_quote",
                "mysql",
                'CREATE TABLE u (id INT PRIMARY KEY, "s" TEXT);\n',
                {"expected_fragment": "double-quoted"},
            ),
            (
                "c11_mariadb_comment",
                "mysql",
                "/*M!100300 SELECT 1 */;\nCREATE TABLE u (id INT PRIMARY KEY);\n",
                {"expected_fragment": "comment"},
            ),
            (
                "mysql_algo_copy",
                "mysql",
                "CREATE TABLE u (id INT PRIMARY KEY);\nALTER TABLE u ADD COLUMN tmp_col INT NULL, ALGORITHM=COPY;\n",
                {"expected_fragment": "ALGORITHM=COPY"},
            ),
            (
                "nul_byte",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\0\n",
                {"expected_fragment": "NUL"},
            ),
            (
                "bare_cr",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\rCREATE TABLE v (id INT PRIMARY KEY);\n",
                {"expected_fragment": "CR"},
            ),
            (
                "unclosed_begin",
                "postgres",
                "BEGIN;\nCREATE TABLE u (id INT PRIMARY KEY);\n",
                {"expected_fragment": "BEGIN"},
            ),
            (
                "commit_without_begin",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\nCOMMIT;\n",
                {"expected_fragment": "COMMIT"},
            ),
            (
                "commit_and_chain",
                "postgres",
                "BEGIN;\nCREATE TABLE u (id INT PRIMARY KEY);\nCOMMIT AND CHAIN;\n",
                {"expected_fragment": "CHAIN"},
            ),
            (
                "drop_table",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\nDROP TABLE u;\n",
                {"expected_fragment": "DROP TABLE"},
            ),
            (
                "do_block",
                "postgres",
                "DO $$ BEGIN PERFORM 1; END $$;\n",
                {"expected_fragment": "DO"},
            ),
            (
                "create_trigger",
                "postgres",
                "CREATE TABLE u (id INT PRIMARY KEY);\nCREATE TRIGGER tr BEFORE INSERT ON u FOR EACH ROW EXECUTE FUNCTION f();\n",
                {"expected_fragment": "TRIGGER"},
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            for name, dialect, sql_body, opts in cases:
                with self.subTest(case=name):
                    p = Path(td) / f"{name}.sql"
                    p.write_bytes(sql_body.encode("utf-8"))
                    with self.assertRaises(sql_extract.SqlExtractError) as py_ctx:
                        _extract_python([p], dialect=dialect)
                    with self.assertRaises(sql_extract.SqlExtractError) as rs_ctx:
                        rust_bridge.sql_extract_rust([p], dialect=dialect, forge_bin_path=forge_bin)
                    frag = opts["expected_fragment"]
                    self.assertIn(frag.lower(), str(py_ctx.exception).lower(), str(py_ctx.exception))
                    self.assertIn(frag.lower(), str(rs_ctx.exception).lower(), str(rs_ctx.exception))
                    self.assertEqual(str(py_ctx.exception), str(rs_ctx.exception))

            # Parameter and limit validation parity
            ok_p = Path(td) / "ok.sql"
            ok_p.write_text("CREATE TABLE u (id INT PRIMARY KEY);\n", encoding="utf-8")
            for bad_kwargs in (
                {"dialect": "sqlite"},
                {"horizon": -1},
                {"horizon": 33},
                {"horizon": True},
                {"allow_rollback": "yes"},
                {"checks": ["nonexistent_policy"]},
                {"checks": ""},
            ):
                with self.subTest(bad_kwargs=bad_kwargs):
                    with self.assertRaises(sql_extract.SqlExtractError) as py_ctx:
                        _extract_python([ok_p], **bad_kwargs)
                    with self.assertRaises(sql_extract.SqlExtractError) as rs_ctx:
                        rust_bridge.sql_extract_rust([ok_p], forge_bin_path=forge_bin, **bad_kwargs)
                    self.assertEqual(str(py_ctx.exception), str(rs_ctx.exception))

            # Too many tables limit parity
            many_tables = "\n".join(f"CREATE TABLE t{i} (id INT PRIMARY KEY);" for i in range(5)) + "\n"
            many_p = Path(td) / "many_tables.sql"
            many_p.write_text(many_tables, encoding="utf-8")
            with self.assertRaises(sql_extract.SqlExtractError) as py_lim:
                _extract_python([many_p])
            with self.assertRaises(sql_extract.SqlExtractError) as rs_lim:
                rust_bridge.sql_extract_rust([many_p], forge_bin_path=forge_bin)
            self.assertEqual(str(py_lim.exception), str(rs_lim.exception))

            # Missing path and empty dir
            missing_p = Path(td) / "does_not_exist.sql"
            empty_dir = Path(td) / "empty_dir"
            empty_dir.mkdir()
            for bad_in in ([missing_p], [empty_dir]):
                with self.subTest(bad_in=bad_in):
                    with self.assertRaises(sql_extract.SqlExtractError) as py_in:
                        _extract_python(bad_in)
                    with self.assertRaises(sql_extract.SqlExtractError) as rs_in:
                        rust_bridge.sql_extract_rust(bad_in, forge_bin_path=forge_bin)
                    self.assertEqual(str(py_in.exception), str(rs_in.exception))

    def test_duplicate_json_keys_bom_utf8_and_double_stdin_parity(self) -> None:
        forge_bin = _find_forge()
        # B3: UTF-8 BOM, full-width punct/space, CJK table name, emoji, euro sign, and operator + non-ASCII (=é)
        multibyte_cases = [
            ("bom", b"\xef\xbb\xbfCREATE TABLE u (id INT PRIMARY KEY);\n"),
            ("fullwidth_semi", "CREATE TABLE u (id INT PRIMARY KEY)；\n".encode("utf-8")),
            ("cjk_ident", "CREATE TABLE 日本 (id INT PRIMARY KEY);\n".encode("utf-8")),
            ("fullwidth_space", "CREATE\u3000TABLE u (id INT PRIMARY KEY);\n".encode("utf-8")),
            ("emoji", "CREATE TABLE u (id INT PRIMARY KEY); 😀\n".encode("utf-8")),
            ("euro", "CREATE TABLE u (id INT PRIMARY KEY, n TEXT DEFAULT €);\n".encode("utf-8")),
            ("op_nonascii", "CREATE TABLE u (id INT PRIMARY KEY) =é;\n".encode("utf-8")),
            ("nonascii_lead", "§ééé;\n".encode("utf-8")),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, raw in multibyte_cases:
                with self.subTest(utf8_case=name):
                    p = Path(td) / f"{name}.sql"
                    p.write_bytes(raw)
                    with self.assertRaises(sql_extract.SqlExtractError):
                        _extract_python([p])
                    with self.assertRaises(sql_extract.SqlExtractError):
                        rust_bridge.sql_extract_rust([p], forge_bin_path=forge_bin)

            # B2: duplicate JSON keys rejected fail-closed in both Python and Rust
            ok_sql = Path(td) / "ok.sql"
            ok_sql.write_text("CREATE TABLE u (id INT PRIMARY KEY);\n", encoding="utf-8")
            dup_manifests = [
                '{"allow_rollback": true, "allow_rollback": false}',
                '{"horizon": 3, "horizon": 40}',
                '{"checks": ["fk_integrity"], "checks": ["read_write_safety"]}',
                '{"tables": [{"name": "t", "columns": [{"name": "id", "pk": true, "pk": false}]}]}',
            ]
            for idx, body in enumerate(dup_manifests):
                with self.subTest(dup_json=idx):
                    jp = Path(td) / f"dup_{idx}.json"
                    jp.write_text(body, encoding="utf-8")
                    with self.assertRaises(sql_extract.SqlExtractError) as py_ctx:
                        _extract_python([ok_sql], releases_path=jp)
                    with self.assertRaises(sql_extract.SqlExtractError) as rs_ctx:
                        rust_bridge.sql_extract_rust([ok_sql], releases_path=jp, forge_bin_path=forge_bin)
                    self.assertIn("duplicate JSON key", str(py_ctx.exception))
                    self.assertEqual(str(py_ctx.exception), str(rs_ctx.exception))

        # M1: `serve` mode must never block trying to read OS stdin when '-' appears twice
        p_py = _run_cli([sys.executable, XIRYU_PY, "domain", "sql-extract", "-", "-"], use_rust=False, stdin_text="")
        p_rs = _run_cli([sys.executable, XIRYU_PY, "domain", "sql-extract", "-", "-"], use_rust=True, stdin_text="")
        self.assertEqual(p_py.returncode, 2)
        self.assertEqual(p_rs.returncode, 2)
        self.assertIn("stdin ('-') cannot be specified more than once", p_py.stderr)
        self.assertEqual(p_py.stderr, p_rs.stderr)

        # B1: Non-UTF-8 SQL filename in directory must fail closed on Linux (no silent omission)
        if sys.platform.startswith("linux"):
            with tempfile.TemporaryDirectory() as td_b1:
                d = Path(td_b1) / "mig"
                d.mkdir()
                (d / "001_init.sql").write_text("CREATE TABLE u (id INT PRIMARY KEY, n INT);\n", encoding="utf-8")
                bad_path = os.path.join(os.fsencode(d), b"002_\xff.sql")
                with open(bad_path, "wb") as f:
                    f.write(b"DROP TABLE u;\n")
                with self.assertRaises(sql_extract.SqlExtractError):
                    rust_bridge.sql_extract_rust([d], forge_bin_path=forge_bin)

    def test_relative_input_path_normalization_parity(self) -> None:
        forge_bin = _find_forge()
        src = REPO / "examples" / "db" / "sql_pr_safe"
        rel_after_native = os.path.join("mig", "002_expand.sql")
        rel_after_dot = os.path.join(".", "mig", "002_expand.sql")
        orig_tmpl = (src / "releases.toml").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(src, Path(td) / "mig")
            (Path(td) / "ok.sql").write_text("CREATE TABLE u (id INT PRIMARY KEY);\n", encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(td)
                for after, inputs in (
                    (rel_after_native, ["./mig"]),
                    (rel_after_native, ["mig/"]),
                    (rel_after_native, ["mig"]),
                    (
                        rel_after_native,
                        ["./mig/001_init.sql", "./mig/002_expand.sql", "./mig/003_backfill_validate.sql", "./mig/004_contract.sql"],
                    ),
                    (rel_after_dot, ["./mig"]),
                ):
                    with self.subTest(after=after, inputs=inputs):
                        escaped_after = after.replace("\\", "\\\\")
                        Path("r.toml").write_text(
                            orig_tmpl.replace('after_file = "002_expand.sql"', f'after_file = "{escaped_after}"'),
                            encoding="utf-8",
                        )
                        try:
                            py_out = _extract_python(inputs, releases_path="r.toml")
                            py_res = ("ok", py_out)
                        except sql_extract.SqlExtractError as e:
                            py_res = ("err", str(e))
                        try:
                            rs_out = rust_bridge.sql_extract_rust(inputs, releases_path="r.toml", forge_bin_path=forge_bin)
                            rs_res = ("ok", rs_out)
                        except sql_extract.SqlExtractError as e:
                            rs_res = ("err", str(e))
                        self.assertEqual(py_res, rs_res)

                if os.name == "posix":
                    self.assertEqual(
                        _extract_python(["ok.sql/"]),
                        rust_bridge.sql_extract_rust(["ok.sql/"], forge_bin_path=forge_bin),
                    )
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
