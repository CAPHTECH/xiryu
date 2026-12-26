"""Native Rust `xiryu guard postgres|mysql` and `sql_migration` tests (Issue #375 Phase 2).

Covers:
1. Zero-Python execution: `xiryu guard postgres`, `xiryu guard mysql`, and custom
   `extractor = "sql_migration"` packs run 100% natively with `python3` absent from `PATH`
   (including `--from-stdin --releases`, `--checks`, `--waivers`, `--sarif`, `--json`,
   `--json-out`, `--audit-log`, and `--changed-files`).
2. Differential parity against Python `domains/sql_migration/reference.py:evaluate()`
   (fast direct oracle, no heavy gate pre-warm) on extracted `.sql` fixtures AND on
   every `.sqlm` example in `domains/sql_migration/examples/` and `examples/db/` via
   the native `translator` / `reference` correspondence checked in Rust tests.
3. Fail-closed pack and argument validation parity for SQL packs.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
sys.path.insert(0, str(REPO / "domains" / "sql_migration"))

import reference as sqlm_ref  # noqa: E402
import generator as sqlm_gen  # noqa: E402
import translator as sqlm_tr  # noqa: E402

_EXE = ".exe" if os.name == "nt" else ""
CLI = REPO / "xiryu-forge-rs" / "target" / "release" / f"xiryu{_EXE}"


def _find_cadical() -> Path | None:
    env_p = os.environ.get("XIRYU_CADICAL")
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    found = shutil.which("cadical")
    return Path(found) if found else None


def _zero_python_env(empty_dir: Path) -> dict[str, str]:
    """Environment with NO python3/python on PATH and NO XIRYU_HOME checkout hint."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("XIRYU_HOME", "XIRYU_PYTHON", "PATH")
    }
    env["PATH"] = str(empty_dir)
    cadical = _find_cadical()
    if cadical is not None:
        env["XIRYU_CADICAL"] = str(cadical)
    return env


def _run_native(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CLI), *args],
        cwd=str(cwd),
        env=env,
        input=stdin,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
    )


class NativeSqlGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(CLI.is_file(), f"missing native binary: {CLI}")
        self.assertIsNotNone(_find_cadical(), "cadical not found (set XIRYU_CADICAL or install cadical)")
        self._tmp = tempfile.TemporaryDirectory(prefix="xiryu-sql-guard-native-")
        self.t = Path(self._tmp.name)
        self.empty_bin = self.t / "empty_bin"
        self.empty_bin.mkdir()
        self.env = _zero_python_env(self.empty_bin)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.t / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_postgres_safe_and_unsafe_zero_python(self) -> None:
        safe = _run_native(
            ["guard", "postgres", "--include", "**/*.sql", "--json", str(REPO / "examples/db/sql_pr_safe")],
            cwd=REPO,
            env=self.env,
        )
        self.assertEqual(safe.returncode, 0, safe.stdout + safe.stderr)
        doc = json.loads(safe.stdout)
        self.assertEqual(doc["schema"], "xiryu-guard/v1")
        self.assertEqual(doc["result"], "PASS")
        self.assertEqual(doc["pack"]["extractor"], "sql_migration")
        self.assertEqual(doc["pack"]["dialect"], "postgres")
        self.assertIsNone(doc["pack"]["format"])
        self.assertEqual(doc["summary"]["results"], {"VERIFIED": 5})
        self.assertIn("bounded sql_migration model", doc["scope"])
        self.assertIn("1-step DRAT TV", doc["scope"])
        self.assertIn("explicit-state BFS cross-checking", doc["unmodeled"])
        for r in doc["results"]:
            self.assertIn("1-step translation validated (", r["message"])
            self.assertIn("obligations kernel-checked)", r["message"])

        unsafe = _run_native(
            ["guard", "postgres", "--include", "**/*.sql", "--json", str(REPO / "examples/db/sql_pr_unsafe")],
            cwd=REPO,
            env=self.env,
        )
        self.assertEqual(unsafe.returncode, 1, unsafe.stdout + unsafe.stderr)
        udoc = json.loads(unsafe.stdout)
        self.assertEqual(udoc["result"], "FAIL")
        self.assertEqual(udoc["summary"]["results"], {"VERIFIED": 2, "VIOLATION": 3})
        by_check = {r["check"]: r["status"] for r in udoc["results"]}
        self.assertEqual(
            by_check,
            {
                "sql.zero-downtime-lock": "VIOLATION",
                "sql.read-write-safety": "VIOLATION",
                "sql.backfill-safety": "VIOLATION",
                "sql.fk-integrity": "VERIFIED",
                "sql.soft-delete-integrity": "VERIFIED",
            },
        )

    def test_parity_with_python_reference_oracle_on_sql_pr_fixtures(self) -> None:
        for fixture in ("sql_pr_safe", "sql_pr_unsafe"):
            fdir = REPO / "examples/db" / fixture
            rel_path = fdir / "releases.toml"
            sql_files = sorted(str(p) for p in fdir.glob("*.sql"))
            for prop in (
                "zero_downtime_lock",
                "read_write_safety",
                "backfill_safety",
                "fk_integrity",
                "soft_delete_integrity",
            ):
                ext = _run_native(
                    [
                        "domain",
                        "sql-extract",
                        "--dialect",
                        "postgres",
                        "--releases",
                        str(rel_path),
                        "--checks",
                        prop,
                        *sql_files,
                    ],
                    cwd=REPO,
                    env=self.env,
                )
                self.assertEqual(ext.returncode, 0, ext.stderr)
                py_res = sqlm_ref.evaluate(ext.stdout)
                # Ensure Python translator also accepts the exact extracted .sqlm
                sqlm_tr.translate(ext.stdout)
                check_id = f"sql.{prop.replace('_', '-')}"
                nat = _run_native(
                    [
                        "guard",
                        "postgres",
                        "--include",
                        "**/*.sql",
                        "--checks",
                        check_id,
                        "--json",
                        str(fdir),
                    ],
                    cwd=REPO,
                    env=self.env,
                )
                nat_doc = json.loads(nat.stdout)
                self.assertEqual(nat_doc["results"][0]["status"], py_res["status"], f"{fixture}/{prop}")

    def test_mysql_safe_and_unsafe_zero_python(self) -> None:
        self._write(
            "safe/migrations/001_init.sql",
            "CREATE TABLE users (id INT PRIMARY KEY, email VARCHAR(255) NOT NULL);\n",
        )
        self._write(
            "safe/migrations/002_idx.sql",
            "ALTER TABLE users ADD UNIQUE INDEX idx_users_email (email), ALGORITHM=INPLACE, LOCK=NONE;\n",
        )
        safe = _run_native(["guard", "mysql", "--json", "safe"], cwd=self.t, env=self.env)
        self.assertEqual(safe.returncode, 0, safe.stdout + safe.stderr)
        sdoc = json.loads(safe.stdout)
        self.assertEqual(sdoc["result"], "PASS")
        self.assertEqual(sdoc["pack"]["dialect"], "mysql")
        self.assertEqual(sdoc["summary"]["results"], {"VERIFIED": 5})

        self._write(
            "unsafe/migrations/001_init.sql",
            "CREATE TABLE users (id INT PRIMARY KEY, email VARCHAR(255) NOT NULL);\n",
        )
        self._write(
            "unsafe/migrations/002_idx.sql",
            "CREATE INDEX idx_users_email ON users (email);\n",
        )
        unsafe = _run_native(["guard", "mysql", "--json", "unsafe"], cwd=self.t, env=self.env)
        self.assertEqual(unsafe.returncode, 1, unsafe.stdout + unsafe.stderr)
        udoc = json.loads(unsafe.stdout)
        by_check = {r["check"]: r["status"] for r in udoc["results"]}
        self.assertEqual(by_check["sql.zero-downtime-lock"], "VIOLATION")

    def test_custom_sql_pack_stdin_releases_waivers_sarif_audit_changed(self) -> None:
        pack = self._write(
            "custom_sql.toml",
            """
schema = "xiryu-guard-pack/v1"

[pack]
name = "custom-pg"
extractor = "sql_migration"
dialect = "postgres"
releases = "releases.toml"
allow_rollback = false
horizon = 12

[target]
include = ["**/*.sql"]

[[check]]
id = "pg.lock"
property = "zero_downtime_lock"
message = "blocking lock"
hint = "use CONCURRENTLY"
locate = "CREATE INDEX"
""",
        )
        rel = self._write(
            "releases.toml",
            """
[[tables]]
name = "users"
columns = [{ name = "id", pk = true }, { name = "email", not_null = true }]
""",
        )
        sql_stdin = "CREATE INDEX idx_email ON users (email);\n"
        sarif = self.t / "out.sarif"
        json_out = self.t / "out.json"
        audit_log = self.t / "audit.jsonl"
        tomorrow = (_dt.datetime.now(_dt.timezone.utc).date() + _dt.timedelta(days=1)).isoformat()
        waivers = self._write(
            "waivers.toml",
            f"""
schema = "xiryu-guard-waivers/v1"

[[waiver]]
target = "db/001.sql"
check = "pg.lock"
reason = "planned maintenance window"
expires = {tomorrow}
""",
        )
        p = _run_native(
            [
                "guard",
                str(pack),
                "--from-stdin",
                "--stdin-name",
                "db/001.sql",
                "--releases",
                str(rel),
                "--waivers",
                str(waivers),
                "--strict",
                "--audit-log",
                str(audit_log),
                "--sarif",
                str(sarif),
                "--json-out",
                str(json_out),
            ],
            cwd=self.t,
            env=self.env,
            stdin=sql_stdin,
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[guard] Result: PASS", p.stdout)
        jdoc = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertEqual(jdoc["summary"]["results"], {"WAIVED": 1})
        self.assertEqual(jdoc["results"][0]["location"], {"path": "db/001.sql", "line": 1})
        sdoc = json.loads(sarif.read_text(encoding="utf-8"))
        self.assertEqual(sdoc["runs"][0]["results"][0]["suppressions"][0]["status"], "accepted")
        audit_lines = [json.loads(ln) for ln in audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(audit_lines[0]["event"], "applied")

        # Expired waiver fails closed with exit 1
        yesterday = (_dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=1)).isoformat()
        waivers_exp = self._write(
            "waivers_exp.toml",
            f"""
schema = "xiryu-guard-waivers/v1"

[[waiver]]
target = "db/001.sql"
check = "pg.lock"
reason = "expired maintenance window"
expires = {yesterday}
""",
        )
        pe = _run_native(
            [
                "guard",
                str(pack),
                "--from-stdin",
                "--stdin-name",
                "db/001.sql",
                "--releases",
                str(rel),
                "--waivers",
                str(waivers_exp),
                "--json",
            ],
            cwd=self.t,
            env=self.env,
            stdin=sql_stdin,
        )
        self.assertEqual(pe.returncode, 1, pe.stdout + pe.stderr)
        edoc = json.loads(pe.stdout)
        self.assertEqual(edoc["summary"]["results"]["WAIVER EXPIRED"], 1)

        # --changed-files selects directory unit when releases.toml changes
        self._write("m/migrations/001_init.sql", "CREATE INDEX CONCURRENTLY idx_email ON users (email);\n")
        self._write(
            "m/migrations/releases.toml",
            '[[tables]]\nname = "users"\ncolumns = [{ name = "id", pk = true }, { name = "email" }]\n',
        )
        changed = self._write("changed.txt", "m/migrations/releases.toml\n")
        pc = _run_native(
            ["guard", str(pack), "--changed-files", str(changed), "--json", "m"],
            cwd=self.t,
            env=self.env,
        )
        self.assertEqual(pc.returncode, 0, pc.stdout + pc.stderr)
        cdoc = json.loads(pc.stdout)
        self.assertEqual(cdoc["summary"]["units_selected"], 1)
        self.assertEqual(cdoc["summary"]["results"], {"VERIFIED": 1})

    def test_sql_pack_validation_and_symlink_releases_fail_closed(self) -> None:
        bad_cases = [
            (
                "config key on sql pack",
                """
schema = "xiryu-guard-pack/v1"
[pack]
name = "bad"
extractor = "sql_migration"
format = "compose"
[target]
include = ["**/*.sql"]
[[check]]
id = "c"
property = "zero_downtime_lock"
message = "m"
hint = "h"
""",
                "do not apply to extractor 'sql_migration'",
            ),
            (
                "expr on sql check",
                """
schema = "xiryu-guard-pack/v1"
[pack]
name = "bad"
extractor = "sql_migration"
[target]
include = ["**/*.sql"]
[[check]]
id = "c"
property = "zero_downtime_lock"
expr = "foo"
message = "m"
hint = "h"
""",
                "do not apply to extractor 'sql_migration'",
            ),
            (
                "path traversal releases",
                """
schema = "xiryu-guard-pack/v1"
[pack]
name = "bad"
extractor = "sql_migration"
releases = "../releases.toml"
[target]
include = ["**/*.sql"]
[[check]]
id = "c"
property = "zero_downtime_lock"
message = "m"
hint = "h"
""",
                "releases: invalid value",
            ),
        ]
        for label, body, want in bad_cases:
            with self.subTest(label):
                pk = self._write(f"bad_{label.replace(' ', '_')}.toml", body)
                p = _run_native(["guard", str(pk), "."], cwd=self.t, env=self.env)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn(want, p.stderr)

        # --releases on config_policy pack fails closed
        p_cfg = _run_native(
            ["guard", "compose", "--from-stdin", "--releases", "r.toml"],
            cwd=self.t,
            env=self.env,
            stdin="services:\n  web:\n    image: nginx\n",
        )
        self.assertEqual(p_cfg.returncode, 2)
        self.assertIn("sql_migration packs only", p_cfg.stderr)

        # Symlink releases.toml in migration dir is refused (not followed)
        if os.name != "nt":
            self._write("sym/migrations/001.sql", "CREATE TABLE t (id INT PRIMARY KEY);\n")
            real_rel = self._write("real_rel.toml", "[tables.t]\ncols = [\"id pk\"]\n")
            (self.t / "sym/migrations/releases.toml").symlink_to(real_rel)
            ps = _run_native(["guard", "postgres", "--json", "sym"], cwd=self.t, env=self.env)
            self.assertEqual(ps.returncode, 2, ps.stdout + ps.stderr)
            sdoc = json.loads(ps.stdout)
            self.assertIn("symbolic link", sdoc["results"][0]["message"])

            # S4: --from-stdin --releases <symlink> and <dir> fail closed (exit 2)
            ps_stdin = _run_native(
                [
                    "guard",
                    "postgres",
                    "--from-stdin",
                    "--releases",
                    str(self.t / "sym/migrations/releases.toml"),
                    "--json",
                ],
                cwd=self.t,
                env=self.env,
                stdin="CREATE TABLE t (id INT PRIMARY KEY);\n",
            )
            self.assertEqual(ps_stdin.returncode, 2, ps_stdin.stdout + ps_stdin.stderr)
            self.assertIn("symbolic link", json.loads(ps_stdin.stdout)["results"][0]["message"])

        rel_dir = self.t / "rel_is_dir"
        rel_dir.mkdir()
        ps_dir = _run_native(
            [
                "guard",
                "postgres",
                "--from-stdin",
                "--releases",
                str(rel_dir),
                "--json",
            ],
            cwd=self.t,
            env=self.env,
            stdin="CREATE TABLE t (id INT PRIMARY KEY);\n",
        )
        self.assertEqual(ps_dir.returncode, 2, ps_dir.stdout + ps_dir.stderr)
        self.assertIn("not a regular file", json.loads(ps_dir.stdout)["results"][0]["message"])

    def test_s2_output_never_overwrites_input_on_error_paths(self) -> None:
        orig_sql = "CREATE TABLE users (id INT PRIMARY KEY);\n"
        sql_file = self._write("m/migrations/001.sql", orig_sql)
        waivers = self._write(
            "w.toml",
            'schema = "xiryu-guard-waivers/v1"\n[[waiver]]\ntarget = "*"\ncheck = "*"\nreason = "test"\n',
        )
        bad_pack = self._write("badpack.toml", "not valid toml = [\n")

        cases = [
            ("missing sibling json-out", ["guard", "postgres", "m", "nonexist", "--json-out", str(sql_file)]),
            ("missing sibling sarif", ["guard", "postgres", "m", "nonexist", "--sarif", str(sql_file)]),
            (
                "missing sibling audit-log",
                [
                    "guard",
                    "postgres",
                    "m",
                    "nonexist",
                    "--waivers",
                    str(waivers),
                    "--audit-log",
                    str(sql_file),
                ],
            ),
            ("parse error bogus flag", ["guard", "postgres", "m", "--bogus", "--json-out", str(sql_file)]),
            ("bad pack file", ["guard", str(bad_pack), "m", "--json-out", str(sql_file)]),
            ("bad glob", ["guard", "postgres", "m", "--include", "a/b**", "--json-out", str(sql_file)]),
            ("excluded sql", ["guard", "postgres", "m", "--exclude", "**/*.sql", "--json-out", str(sql_file)]),
        ]
        for label, argv in cases:
            with self.subTest(label):
                p = _run_native(argv, cwd=self.t, env=self.env)
                self.assertEqual(p.returncode, 2, f"{label}: {p.stdout}\n{p.stderr}")
                self.assertIn("would overwrite the input", p.stderr, label)
                self.assertEqual(sql_file.read_text(encoding="utf-8"), orig_sql, label)

        if os.name != "nt":
            sym_target = self._write("real_target.sql", orig_sql)
            sym_sql = self.t / "m/migrations/002_sym.sql"
            sym_sql.symlink_to(sym_target)
            ps = _run_native(
                ["guard", "postgres", "m", "--json-out", str(sym_sql)],
                cwd=self.t,
                env=self.env,
            )
            self.assertEqual(ps.returncode, 2, ps.stdout + ps.stderr)
            self.assertIn("would overwrite the input", ps.stderr)
            self.assertEqual(sym_target.read_text(encoding="utf-8"), orig_sql)

    def test_s3_releases_dir_fails_closed_and_missing_releases_is_disclosed(self) -> None:
        # Directory named releases.toml -> exit 2
        self._write("reldir/migrations/001.sql", "CREATE TABLE t (id INT PRIMARY KEY);\n")
        (self.t / "reldir/migrations/releases.toml").mkdir(parents=True)
        pd = _run_native(["guard", "postgres", "--json", "reldir"], cwd=self.t, env=self.env)
        self.assertEqual(pd.returncode, 2, pd.stdout + pd.stderr)
        ddoc = json.loads(pd.stdout)
        self.assertIn("not a regular file", ddoc["results"][0]["message"])

        # Missing releases.toml -> backward-compatible verdict + NOTE + Scope/unmodeled disclosure
        self._write("norel/migrations/001.sql", "CREATE TABLE t (id INT PRIMARY KEY);\n")
        pn = _run_native(["guard", "postgres", "--json", "norel"], cwd=self.t, env=self.env)
        self.assertEqual(pn.returncode, 0, pn.stdout + pn.stderr)
        ndoc = json.loads(pn.stdout)
        expected_note = "no releases manifest (0 running releases declared; app read/write and soft-delete interactions unmodeled)"
        self.assertTrue(any(expected_note in n for n in ndoc["notes"]), ndoc["notes"])
        self.assertIn(expected_note, ndoc["scope"])
        self.assertIn(expected_note, ndoc["unmodeled"])

    def test_seeded_generator_and_sql_matrix_parity(self) -> None:
        import random

        # Fast seeded sample from domains/sql_migration/generator.py
        for idx in range(12):
            src, _meta = sqlm_gen.generate(375, idx)
            res = sqlm_ref.evaluate(src)
            self.assertIn(
                res["status"],
                ("VERIFIED", "VIOLATION", "VACUOUS", "SPEC ERROR"),
                f"gen idx={idx}: {res}",
            )
            if res["status"] != "SPEC ERROR":
                xry = sqlm_tr.translate(src)
                self.assertIn("mode bmc", xry)

        # Seeded SQL matrix parity: native Rust guard vs Python reference.evaluate()
        rng = random.Random(375)
        cases = [
            ("postgres", "CREATE INDEX idx_e ON users (email);\n"),
            ("postgres", "CREATE INDEX CONCURRENTLY idx_e ON users (email);\n"),
            ("postgres", "ALTER TABLE users ADD COLUMN bio TEXT;\n"),
            ("postgres", "ALTER TABLE users ADD COLUMN bio TEXT NOT NULL;\n"),
            ("mysql", "CREATE INDEX idx_e ON users (email);\n"),
            ("mysql", "ALTER TABLE users ADD INDEX idx_e (email), ALGORITHM=INPLACE, LOCK=NONE;\n"),
            ("mysql", "ALTER TABLE users ADD UNIQUE INDEX idx_e (email), ALGORITHM=INPLACE, LOCK=NONE;\n"),
            ("mysql", "ALTER TABLE users ADD COLUMN bio VARCHAR(255) NOT NULL;\n"),
        ]
        rng.shuffle(cases)
        rel_toml = (
            '[[tables]]\nname = "users"\n'
            'columns = [{ name = "id", pk = true }, { name = "email", not_null = true }]\n'
        )
        rel_file = self._write("matrix_releases.toml", rel_toml)
        for i, (dialect, sql) in enumerate(cases):
            with self.subTest(i=i, dialect=dialect, sql=sql.strip()):
                ext = _run_native(
                    [
                        "domain",
                        "sql-extract",
                        "--dialect",
                        dialect,
                        "--releases",
                        str(rel_file),
                        "--checks",
                        "zero_downtime_lock,backfill_safety,read_write_safety",
                        "-",
                    ],
                    cwd=self.t,
                    env=self.env,
                    stdin=sql,
                )
                self.assertEqual(ext.returncode, 0, ext.stderr)
                py_res = sqlm_ref.evaluate(ext.stdout)
                nat = _run_native(
                    [
                        "guard",
                        dialect,
                        "--from-stdin",
                        "--releases",
                        str(rel_file),
                        "--checks",
                        "sql.zero-downtime-lock,sql.backfill-safety,sql.read-write-safety",
                        "--json",
                    ],
                    cwd=self.t,
                    env=self.env,
                    stdin=sql,
                )
                nat_doc = json.loads(nat.stdout)
                expected_exit = 0 if py_res["status"] == "VERIFIED" else 1
                self.assertEqual(nat.returncode, expected_exit, nat.stdout + nat.stderr)
                self.assertEqual(
                    nat_doc["result"],
                    "PASS" if py_res["status"] == "VERIFIED" else "FAIL",
                )

    def test_all_sqlm_examples_manifest_verified_by_python_reference(self) -> None:
        manifest = json.loads(
            (REPO / "domains/sql_migration/examples/manifest.json").read_text(encoding="utf-8")
        )
        for fname, meta in sorted(manifest.items()):
            src = (REPO / "domains/sql_migration/examples" / fname).read_text(encoding="utf-8")
            res = sqlm_ref.evaluate(src)
            self.assertEqual(res["status"], meta["expected"], fname)
            sqlm_tr.translate(src)


if __name__ == "__main__":
    unittest.main()
