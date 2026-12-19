"""Comprehensive unit tests for `xiryu-forge/sql_extract.py`."""
from __future__ import annotations

import io
import json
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

import helpers  # noqa: F401 — ensures `xiryu-forge` is on sys.path
from helpers import CLI, EXAMPLES, REPO, requires_cadical, requires_kernel, run_xiryu
from native_cli import native_xiryu

import domain_engine
import domain_tv
import runner
from runner import XiryuError
import sql_extract as se
from sql_extract import SUPPORTED_DIALECTS, SqlExtractError, extract_sql_migration


class SqlExtractPublicApiContractTest(unittest.TestCase):
    def test_error_subclasses_xiryu_error_and_supported_dialects(self):
        self.assertTrue(issubclass(SqlExtractError, XiryuError))
        self.assertEqual(SUPPORTED_DIALECTS, ("postgres", "mysql"))

    def test_stdin_extraction_with_horizon_and_checks(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (
                id SERIAL PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                deleted_at TIMESTAMPTZ
            );
            ALTER TABLE users ADD COLUMN nickname TEXT DEFAULT 'anon';
            CREATE INDEX CONCURRENTLY idx_users_nick ON users (nickname);
            """
        )
        with mock.patch("sys.stdin", io.StringIO(sql)):
            out = extract_sql_migration(
                ["-"],
                dialect="postgres",
                allow_rollback=True,
                horizon=10,
                checks=["read_write_safety", "zero_downtime_lock"],
            )
        expected = textwrap.dedent(
            """\
            dialect postgres
            horizon 10

            table users {
              col id pk default
              col email not_null unique
              col deleted_at nullable soft_delete
            }

            migration allow_rollback {
              add_column users.nickname nullable default
              create_index users.nickname concurrently
            }

            check read_write_safety, zero_downtime_lock
            """
        )
        self.assertEqual(out, expected)


class PostgresExpandContractDirectoryTest(unittest.TestCase):
    def test_full_postgres_expand_contract_multifile_with_toml_and_pragma(self):
        with tempfile.TemporaryDirectory() as tmp:
            mig_dir = Path(tmp) / "migrations"
            mig_dir.mkdir()

            (mig_dir / "001_users.sql").write_text(
                textwrap.dedent(
                    """\
                    -- Initial users & orders baseline
                    CREATE TABLE public.users (
                        id BIGSERIAL PRIMARY KEY,
                        email VARCHAR(255) NOT NULL UNIQUE,
                        deleted_at TIMESTAMP WITH TIME ZONE NULL
                    );

                    CREATE TABLE public.orders (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
                        total_cents INTEGER NOT NULL DEFAULT 0
                    );
                    """
                ),
                encoding="utf-8",
            )

            (mig_dir / "002_add_contact_email.sql").write_text(
                textwrap.dedent(
                    """\
                    SET lock_timeout = '2s';
                    SET statement_timeout = '30s';
                    ALTER TABLE public.users ADD COLUMN contact_email VARCHAR(255);
                    CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_users_contact_email
                        ON public.users (contact_email);
                    -- xiryu: rolling_deploy v1 -> v1_dual
                    """
                ),
                encoding="utf-8",
            )

            (mig_dir / "003_backfill_and_validate.sql").write_text(
                textwrap.dedent(
                    """\
                    BEGIN TRANSACTION;
                    UPDATE public.users
                       SET contact_email = COALESCE(email, 'placeholder@example.com')
                     WHERE contact_email IS NULL;
                    COMMIT;

                    ALTER TABLE public.users
                        ADD CONSTRAINT chk_users_contact_email_nn
                        CHECK (contact_email IS NOT NULL) NOT VALID;

                    ALTER TABLE public.users VALIDATE CONSTRAINT chk_users_contact_email_nn;
                    ALTER TABLE public.users ALTER COLUMN contact_email SET NOT NULL;
                    ALTER TABLE public.users ALTER COLUMN email DROP NOT NULL;
                    """
                ),
                encoding="utf-8",
            )

            (mig_dir / "004_drop_old_email.sql").write_text(
                textwrap.dedent(
                    """\
                    ALTER TABLE public.users DROP COLUMN IF EXISTS email RESTRICT;
                    """
                ),
                encoding="utf-8",
            )

            rel_toml = Path(tmp) / "releases.toml"
            rel_toml.write_text(
                textwrap.dedent(
                    """\
                    dialect = "postgres"
                    allow_rollback = true
                    initial_release = "v1"
                    checks = ["read_write_safety", "backfill_safety", "zero_downtime_lock"]

                    [[releases]]
                    name = "v1"
                    reads = ["users.email", "orders.total_cents"]
                    writes = ["users.email", "orders.user_id", "orders.total_cents"]
                    soft_deletes = ["users"]

                    [[releases]]
                    name = "v1_dual"
                    reads = ["users.email", "orders.total_cents"]
                    writes = ["users.email", "users.contact_email", "orders.user_id", "orders.total_cents"]

                    [[releases]]
                    name = "v2"
                    reads = ["users.contact_email", "orders.total_cents"]
                    writes = ["users.contact_email", "orders.user_id", "orders.total_cents"]
                    hard_deletes = ["orders"]

                    [[deploy_after]]
                    after_file = "003_backfill_and_validate.sql"
                    from = "v1_dual"
                    to = "v2"
                    """
                ),
                encoding="utf-8",
            )

            sqlm = extract_sql_migration([mig_dir], releases_path=rel_toml)

        expected = textwrap.dedent(
            """\
            dialect postgres

            table users {
              col id pk default
              col email not_null unique
              col deleted_at nullable soft_delete
            }

            table orders {
              col id pk default
              col user_id not_null
              col total_cents not_null default
              fk user_id -> users.id on_delete cascade
            }

            release v1 {
              reads: [users.email, orders.total_cents]
              writes: [users.email, orders.user_id, orders.total_cents]
              soft_deletes: [users]
            }

            release v1_dual {
              reads: [users.email, orders.total_cents]
              writes: [users.email, users.contact_email, orders.user_id, orders.total_cents]
            }

            release v2 {
              reads: [users.contact_email, orders.total_cents]
              writes: [users.contact_email, orders.user_id, orders.total_cents]
              hard_deletes: [orders]
            }

            initial_release v1

            migration allow_rollback {
              add_column users.contact_email nullable
              create_index users.contact_email unique concurrently
              rolling_deploy v1 -> v1_dual
              backfill users.contact_email
              add_check_not_null users.contact_email not_valid
              validate_check users.contact_email
              set_not_null users.contact_email
              drop_not_null users.email
              rolling_deploy v1_dual -> v2
              drop_column users.email
            }

            check read_write_safety, backfill_safety, zero_downtime_lock
            """
        )
        self.assertEqual(sqlm, expected)

    def test_preexisting_manifest_tables_json_and_after_step_deploy(self):
        with tempfile.TemporaryDirectory() as tmp:
            sql_file = Path(tmp) / "010_add_org_fk.sql"
            sql_file.write_text(
                textwrap.dedent(
                    """\
                    ALTER TABLE memberships ADD COLUMN org_id INT;
                    UPDATE memberships SET org_id = 1 WHERE org_id IS NULL;
                    ALTER TABLE memberships
                        ADD CONSTRAINT fk_memberships_org
                        FOREIGN KEY (org_id) REFERENCES orgs(id) ON DELETE NO ACTION NOT VALID;
                    ALTER TABLE memberships VALIDATE CONSTRAINT fk_memberships_org;
                    -- xiryu: start_deploy v1 -> v2
                    -- xiryu: complete_deploy v1 -> v2
                    ALTER TABLE memberships DROP CONSTRAINT fk_memberships_org;
                    """
                ),
                encoding="utf-8",
            )
            manifest_json = Path(tmp) / "releases.json"
            manifest_json.write_text(
                json.dumps(
                    {
                        "dialect": "postgres",
                        "tables": [
                            {
                                "name": "memberships",
                                "columns": [
                                    {"name": "id", "pk": True, "default": True},
                                    {"name": "user_email", "not_null": True},
                                ],
                                "fks": [
                                    {"col": "id", "ref": "orgs.id", "on_delete": "restrict", "name": "legacy_fk"}
                                ],
                            },
                            {
                                "name": "orgs",
                                "columns": [
                                    {"name": "id", "pk": True, "default": True},
                                    {"name": "slug", "not_null": True, "unique": True},
                                ],
                            },
                        ],
                        "releases": [
                            {"name": "v0", "reads": ["orgs.slug"], "writes": ["orgs.slug"]},
                            {"name": "v1", "reads": ["memberships.user_email"], "writes": ["memberships.user_email"]},
                            {
                                "name": "v2",
                                "reads": ["memberships.user_email", "memberships.org_id"],
                                "writes": ["memberships.user_email", "memberships.org_id"],
                            },
                        ],
                        "deploy_after": [
                            {"after_step": 1, "from": "v0", "to": "v1"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            out = extract_sql_migration([sql_file], releases_path=manifest_json)

        # Notice topological sort emits `orgs` before `memberships` even though JSON listed `memberships` first!
        self.assertIn("table orgs {\n  col id pk default\n  col slug not_null unique\n}", out)
        self.assertLess(out.index("table orgs {"), out.index("table memberships {"))
        self.assertIn("fk id -> orgs.id on_delete restrict", out)
        self.assertIn(
            textwrap.dedent(
                """\
                migration {
                  add_column memberships.org_id nullable
                  rolling_deploy v0 -> v1
                  backfill memberships.org_id
                  add_fk memberships.org_id -> orgs.id on_delete restrict not_valid
                  validate_fk memberships.org_id
                  start_deploy v1 -> v2
                  complete_deploy v1 -> v2
                  drop_fk memberships.org_id
                }"""
            ),
            out,
        )


class MySqlDdlAndLockSemanticsTest(unittest.TestCase):
    def test_mysql_modify_change_and_create_index_lock_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "mysql_mig.sql"
            f.write_text(
                textwrap.dedent(
                    """\
                    SET @@SESSION.lock_wait_timeout = 5;
                    CREATE TABLE `accounts` (
                        `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                        `legacy_name` VARCHAR(120) NULL DEFAULT NULL,
                        `status` VARCHAR(32) NOT NULL DEFAULT 'active',
                        `is_removed` TINYINT(1) NOT NULL DEFAULT 0, -- xiryu: soft_delete
                        UNIQUE KEY `uq_accounts_status_id` (`id`)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

                    START TRANSACTION;
                    UPDATE `accounts` SET `legacy_name` = 'unknown' WHERE `legacy_name` IS NULL;
                    COMMIT;

                    ALTER TABLE `accounts`
                        MODIFY COLUMN `legacy_name` VARCHAR(120) NOT NULL DEFAULT 'unknown',
                        ALGORITHM=INPLACE, LOCK=NONE;

                    ALTER TABLE `accounts`
                        CHANGE COLUMN `legacy_name` `display_name` VARCHAR(120) NULL,
                        LOCK NONE;

                    CREATE INDEX `idx_accounts_display` ON `accounts` (`display_name`)
                        ALGORITHM = INPLACE LOCK = NONE;
                    """
                ),
                encoding="utf-8",
            )

            out = extract_sql_migration([f], dialect="mysql")

        expected = textwrap.dedent(
            """\
            dialect mysql

            table accounts {
              col id pk default
              col legacy_name nullable
              col status not_null default
              col is_removed not_null default soft_delete
            }

            migration {
              backfill accounts.legacy_name
              set_default accounts.legacy_name
              set_not_null accounts.legacy_name lock_none
              rename_column accounts.legacy_name -> display_name
              drop_default accounts.display_name
              drop_not_null accounts.display_name
              create_index accounts.display_name lock_none
            }
            """
        )
        self.assertEqual(out, expected)

    def test_mysql_algorithm_copy_or_lock_exclusive_suppresses_lock_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "mysql_copy.sql"
            f.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE items (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        sku VARCHAR(64),
                        code VARCHAR(64),
                        tag VARCHAR(64)
                    );
                    -- INSTANT alone emits lock_none
                    ALTER TABLE items MODIFY COLUMN sku VARCHAR(64) NOT NULL, ALGORITHM=INSTANT;
                    -- INSTANT + LOCK=EXCLUSIVE does NOT emit lock_none
                    CREATE UNIQUE INDEX idx_code ON items (code) ALGORITHM=INSTANT LOCK=EXCLUSIVE;
                    -- ALGORITHM=COPY + LOCK=SHARED does NOT emit lock_none
                    CREATE INDEX idx_tag ON items (tag) ALGORITHM=COPY LOCK=SHARED;
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([f], dialect="mysql")

        self.assertIn("  set_not_null items.sku lock_none\n", out)
        self.assertIn("  create_index items.code unique\n", out)
        self.assertNotIn("items.code unique lock_none", out)
        self.assertIn("  create_index items.tag\n", out)


class GrammarQuotingAndChainedAlterTest(unittest.TestCase):
    def test_comma_chained_alter_table_quoted_idents_and_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "chained.sql"
            f.write_text(
                textwrap.dedent(
                    """\
                    /* Multi-line header block comment
                       with 'quotes' and ; semicolons inside! */
                    CREATE TABLE "public"."customers" (
                        "id" INT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                        "old_phone" VARCHAR(32) DEFAULT '000-0000', -- inline comment with 'quote'
                        "tier" VARCHAR(16) NULL,
                        -- xiryu: soft_delete
                        "archived_at" TIMESTAMPTZ
                    );

                    CREATE TABLE "public"."invoices" (
                        "id" SERIAL PRIMARY KEY,
                        "cust_id" INT NOT NULL
                    );

                    ALTER TABLE ONLY "public"."customers"
                        ADD COLUMN "email" VARCHAR(255) DEFAULT 'it''s_ok@example.com',
                        RENAME COLUMN "old_phone" TO "phone",
                        ALTER COLUMN "phone" DROP DEFAULT,
                        ALTER COLUMN "tier" SET DEFAULT 'free',
                        ADD CONSTRAINT "uq_customers_email" UNIQUE ("email");

                    ALTER TABLE "public"."invoices"
                        ADD CONSTRAINT "fk_inv_cust"
                            FOREIGN KEY ("cust_id") REFERENCES "public"."customers"("id")
                            ON DELETE SET NULL NOT VALID;
                    ALTER TABLE "public"."invoices"
                        VALIDATE CONSTRAINT "fk_inv_cust";

                    /* Multi-column non-unique index projects to first column after checking all columns */
                    CREATE INDEX idx_cust_phone_tier ON "public"."customers" USING btree ("phone", "tier" DESC);
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([f])

        expected = textwrap.dedent(
            """\
            dialect postgres

            table customers {
              col id pk default
              col old_phone nullable default
              col tier nullable
              col archived_at nullable soft_delete
            }

            table invoices {
              col id pk default
              col cust_id not_null
            }

            migration {
              add_column customers.email nullable default
              rename_column customers.old_phone -> phone
              drop_default customers.phone
              set_default customers.tier
              create_index customers.email unique
              add_fk invoices.cust_id -> customers.id on_delete set_null not_valid
              validate_fk invoices.cust_id
              create_index customers.phone
            }
            """
        )
        self.assertEqual(out, expected)

    def test_add_column_inline_references_and_drop_check_constraint(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "inline_fk.sql"
            f.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE teams (
                        id SERIAL PRIMARY KEY,
                        name TEXT,
                        CONSTRAINT chk_teams_name_nn CHECK ((name IS NOT NULL))
                    );
                    CREATE TABLE members (
                        id SERIAL PRIMARY KEY
                    );
                    ALTER TABLE members
                        ADD COLUMN team_id INT NOT NULL DEFAULT 1 REFERENCES teams(id) ON DELETE RESTRICT;
                    ALTER TABLE teams DROP CONSTRAINT chk_teams_name_nn;
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([f])

        self.assertIn("col name not_null", out)
        self.assertIn("  add_column members.team_id not_null default\n", out)
        self.assertIn("  add_fk members.team_id -> teams.id on_delete restrict\n", out)
        self.assertIn("  drop_not_null teams.name\n", out)

    def test_mid_migration_create_table_and_lexicographical_dir_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # Write files in reverse filesystem creation order to verify lexicographical filename sort
            (d / "003_audit_table.sql").write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE audit_events (
                        id SERIAL PRIMARY KEY,
                        user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        ext_ref TEXT REFERENCES users(external_code) ON DELETE SET NULL,
                        UNIQUE KEY uq_audit_ext (ext_ref) USING BTREE
                    );
                    """
                ),
                encoding="utf-8",
            )
            (d / "002_add_external_code.sql").write_text(
                textwrap.dedent(
                    """\
                    ALTER TABLE users ADD COLUMN external_code TEXT;
                    CREATE UNIQUE INDEX CONCURRENTLY idx_users_external_code ON users (external_code);
                    """
                ),
                encoding="utf-8",
            )
            (d / "001_init.sql").write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE users (
                        id SERIAL PRIMARY KEY
                    );
                    """
                ),
                encoding="utf-8",
            )

            out = extract_sql_migration([d])

        self.assertIn("table audit_events {", out)
        self.assertIn("  col ext_ref nullable unique\n", out)
        self.assertIn("  fk user_id -> users.id on_delete cascade\n", out)
        # Because `users.external_code` is added in migration (not baseline `table users`),
        # the FK to `users.external_code` is lowered cleanly as `add_fk` after `add_column`!
        self.assertIn(
            textwrap.dedent(
                """\
                migration {
                  add_column users.external_code nullable
                  create_index users.external_code unique concurrently
                  add_fk audit_events.ext_ref -> users.external_code on_delete set_null
                }"""
            ),
            out,
        )


class FailClosedRejectionTest(unittest.TestCase):
    def _assert_sql_fails(
        self,
        sql_text: str,
        *,
        dialect: str = "postgres",
        expected_fragment: str = "",
        expected_line: int | None = None,
    ) -> SqlExtractError:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad_mig.sql"
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(sql_text)
            with self.assertRaises(SqlExtractError) as ctx:
                extract_sql_migration([p], dialect=dialect)
        err = ctx.exception
        msg = str(err)
        self.assertNotIn("\n", msg, "SqlExtractError message must be single-line")
        self.assertIn("bad_mig.sql", msg)
        if expected_line is not None:
            self.assertIn(f"bad_mig.sql:{expected_line}", msg)
        if expected_fragment:
            self.assertIn(expected_fragment, msg)
        return err

    def test_reject_create_index_concurrently_inside_transaction_postgres(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            BEGIN;
            CREATE INDEX CONCURRENTLY idx_users_email ON users (email);
            COMMIT;
            """
        )
        self._assert_sql_fails(
            sql,
            dialect="postgres",
            expected_fragment="CREATE INDEX CONCURRENTLY cannot run inside a transaction block",
            expected_line=3,
        )

    def test_reject_unclosed_begin_at_eof(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            BEGIN WORK;
            ALTER TABLE users ADD COLUMN bio TEXT;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="unclosed BEGIN", expected_line=2)

    def test_reject_rollback_in_migration(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            BEGIN;
            ALTER TABLE users ADD COLUMN bio TEXT;
            ROLLBACK;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="ROLLBACK", expected_line=4)

    def test_reject_commit_without_begin(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY);
            COMMIT;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="COMMIT without an active transaction", expected_line=2)

    def test_reject_unknown_validate_constraint(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            ALTER TABLE users VALIDATE CONSTRAINT chk_does_not_exist;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="unknown constraint 'chk_does_not_exist'", expected_line=2)

    def test_reject_unknown_drop_constraint(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            ALTER TABLE users DROP CONSTRAINT fk_nonexistent;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="unknown constraint 'fk_nonexistent'", expected_line=2)

    def test_reject_drop_column_cascade(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            ALTER TABLE users DROP COLUMN email CASCADE;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="CASCADE", expected_line=2)

    def test_reject_drop_table(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY);
            DROP TABLE users;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="DROP", expected_line=2)

    def test_reject_truncate_delete_insert(self):
        for bad_stmt in (
            "TRUNCATE TABLE users;",
            "DELETE FROM users WHERE id = 1;",
            "INSERT INTO users (id) VALUES (1);",
        ):
            with self.subTest(stmt=bad_stmt):
                self._assert_sql_fails(f"CREATE TABLE users (id INT PRIMARY KEY);\n{bad_stmt}\n", expected_line=2)

    def test_reject_update_without_where_is_null(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            UPDATE users SET email = 'admin@example.com';
            """
        )
        self._assert_sql_fails(sql, expected_fragment="WHERE email IS NULL", expected_line=2)

    def test_reject_update_with_arbitrary_where_predicate(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            UPDATE users SET email = 'admin@example.com' WHERE id = 1;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="WHERE <col> IS NULL", expected_line=2)

    def test_reject_update_with_mismatched_where_column(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT, phone TEXT);
            UPDATE users SET email = 'a@b.com' WHERE phone IS NULL;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="must match WHERE", expected_line=2)

    def test_reject_update_setting_null_literal_or_cast_null(self):
        for null_expr in ("NULL", "(NULL)", "NULL::text", "CAST(NULL AS TEXT)", "email"):
            with self.subTest(expr=null_expr):
                sql = f"CREATE TABLE users (id INT PRIMARY KEY, email TEXT);\nUPDATE users SET email = {null_expr} WHERE email IS NULL;\n"
                self._assert_sql_fails(sql, expected_line=2)

    def test_cast_wrappers_preserve_null_in_backfills_and_defaults(self):
        create = "CREATE TABLE users (id INT PRIMARY KEY, email TEXT);\n"
        for dialect, expr in (
            ("postgres", "(NULL)::text"),
            ("postgres", "CAST((NULL) AS TEXT)"),
            ("postgres", "(CAST(NULL AS VARCHAR(10)))::text"),
            ("postgres", "CAST((NULL)::text AS VARCHAR(10))::text"),
            ("mysql", "CAST(CAST(NULL AS CHAR) AS CHAR)"),
        ):
            with self.subTest(dialect=dialect, expr=expr):
                self._assert_sql_fails(
                    create + f"UPDATE users SET email = {expr} WHERE email IS NULL;",
                    dialect=dialect, expected_fragment="cannot backfill NULL values", expected_line=2,
                )
                self._assert_sql_fails(
                    create + f"ALTER TABLE users ADD COLUMN tag TEXT NOT NULL DEFAULT {expr};",
                    dialect=dialect, expected_fragment="DEFAULT NULL", expected_line=2,
                )

    def test_cast_self_assignment_cannot_backfill(self):
        for dialect, table, expr in (
            ("postgres", "users", "email::text"),
            ("postgres", "users", "CAST(users.email AS TEXT)"),
            ("postgres", "users AS u", 'CAST((u."email")::text AS VARCHAR(10))'),
            ("mysql", "users", "CAST((email) AS CHAR)"),
        ):
            with self.subTest(dialect=dialect, expr=expr):
                self._assert_sql_fails(
                    f"CREATE TABLE users (email TEXT);\nUPDATE {table} SET email = {expr} WHERE email IS NULL;",
                    dialect=dialect, expected_fragment="leaves column NULL", expected_line=2,
                )

    def test_cast_backfill_accepts_other_column_and_fallback(self):
        for expr in ("users.source::text", "CAST(COALESCE(email, 'fallback') AS TEXT)", "'email'::text"):
            with self.subTest(expr=expr):
                sql = (
                    "CREATE TABLE users (email TEXT, source TEXT NOT NULL);\n"
                    f"UPDATE users SET email = {expr} WHERE email IS NULL;"
                )
                with mock.patch("sys.stdin", io.StringIO(sql)):
                    out = extract_sql_migration(["-"], dialect="postgres")
                self.assertEqual(out.splitlines().count("  backfill users.email"), 1)

    def test_default_nullness_is_invariant_under_cast_composition(self):
        wrappers = ("({})", "CAST({} AS VARCHAR(10))", "({})::text")
        for outer in wrappers:
            for inner in wrappers:
                for literal, step in (("NULL", "drop_default"), ("'NULL'", "set_default")):
                    expr = outer.format(inner.format(literal))
                    with self.subTest(expr=expr):
                        sql = f"CREATE TABLE t (c TEXT); ALTER TABLE t ALTER COLUMN c SET DEFAULT {expr};"
                        with mock.patch("sys.stdin", io.StringIO(sql)):
                            out = extract_sql_migration(["-"], dialect="postgres")
                        self.assertIn(f"  {step} t.c\n", out)

    def test_nested_default_distinguishes_null_from_string(self):
        sql = """CREATE TABLE users (id INT PRIMARY KEY, email TEXT);
ALTER TABLE users ALTER COLUMN email SET DEFAULT CAST((NULL) AS TEXT);
ALTER TABLE users ALTER COLUMN email SET DEFAULT CAST(('NULL') AS TEXT);
UPDATE users SET email = ('NULL')::text WHERE email IS NULL;
"""
        with mock.patch("sys.stdin", io.StringIO(sql)):
            out = extract_sql_migration(["-"], dialect="postgres")
        steps = [line.strip() for line in out.splitlines() if line.strip().endswith("users.email")]
        self.assertEqual(steps, ["drop_default users.email", "set_default users.email", "backfill users.email"])

    def test_reject_do_dollar_quoted_plpgsql_block(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT);
            DO $$
            BEGIN
                PERFORM 1;
            END
            $$;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="DO", expected_line=2)

    def test_reject_create_trigger_function_and_grant(self):
        for stmt in (
            "CREATE FUNCTION f() RETURNS trigger AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql;",
            "CREATE TRIGGER trg AFTER INSERT ON users FOR EACH ROW EXECUTE FUNCTION f();",
            "GRANT SELECT ON users TO readonly_role;",
            "ALTER TYPE user_role ADD VALUE 'superadmin';",
        ):
            with self.subTest(stmt=stmt):
                self._assert_sql_fails(f"CREATE TABLE users (id INT PRIMARY KEY);\n{stmt}\n", expected_line=2)

    def test_reject_alter_column_type(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, age INT);
            ALTER TABLE users ALTER COLUMN age TYPE BIGINT;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="TYPE", expected_line=2)

    def test_reject_alter_column_set_data_type(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id SERIAL PRIMARY KEY, age INT);
            ALTER TABLE users ALTER COLUMN age SET DATA TYPE BIGINT;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="SET DATA TYPE", expected_line=2)

    def test_reject_mysql_pure_type_modify_column(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id INT PRIMARY KEY, age INT);
            ALTER TABLE users MODIFY COLUMN age BIGINT;
            """
        )
        self._assert_sql_fails(sql, dialect="mysql", expected_fragment="data-type change", expected_line=2)

    def test_reject_composite_foreign_key_primary_key_and_unique(self):
        sql_fk = textwrap.dedent(
            """\
            CREATE TABLE parents (a INT, b INT, id INT PRIMARY KEY);
            CREATE TABLE children (
                id INT PRIMARY KEY,
                a INT,
                b INT,
                FOREIGN KEY (a, b) REFERENCES parents(a, b)
            );
            """
        )
        self._assert_sql_fails(sql_fk, expected_fragment="composite multi-column FOREIGN KEY")

        sql_pk = "CREATE TABLE t (a INT, b INT, PRIMARY KEY (a, b));\n"
        self._assert_sql_fails(sql_pk, expected_fragment="composite multi-column PRIMARY KEY")

        sql_uq = "CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT, UNIQUE (a, b));\n"
        self._assert_sql_fails(sql_uq, expected_fragment="composite multi-column UNIQUE")

    def test_reject_partial_or_composite_or_expression_unique_index(self):
        sql_partial = textwrap.dedent(
            """\
            CREATE TABLE users (id INT PRIMARY KEY, email TEXT, deleted_at TIMESTAMPTZ);
            CREATE UNIQUE INDEX CONCURRENTLY idx_u_email ON users (email) WHERE deleted_at IS NULL;
            """
        )
        self._assert_sql_fails(sql_partial, expected_fragment="partial CREATE UNIQUE INDEX")

        sql_comp = textwrap.dedent(
            """\
            CREATE TABLE users (id INT PRIMARY KEY, org_id INT, email TEXT);
            CREATE UNIQUE INDEX idx_u_org_email ON users (org_id, email);
            """
        )
        self._assert_sql_fails(sql_comp, expected_fragment="composite CREATE UNIQUE INDEX")

        sql_expr = textwrap.dedent(
            """\
            CREATE TABLE users (id INT PRIMARY KEY, email TEXT);
            CREATE UNIQUE INDEX idx_u_lower ON users (LOWER(email));
            """
        )
        self._assert_sql_fails(sql_expr, expected_fragment="expression index key")

    def test_reject_arbitrary_check_constraint(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id INT PRIMARY KEY, age INT);
            ALTER TABLE users ADD CONSTRAINT chk_age_pos CHECK (age > 0);
            """
        )
        self._assert_sql_fails(sql, expected_fragment="CHECK (<col> IS NOT NULL)")

    def test_reject_conflicting_multi_schema_same_table(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE tenant_a.users (id INT PRIMARY KEY, email TEXT);
            ALTER TABLE tenant_b.users ADD COLUMN name TEXT;
            """
        )
        self._assert_sql_fails(sql, expected_fragment="conflicting schemas 'tenant_a' and 'tenant_b'")

    def test_reject_unsafe_set_foreign_key_checks(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (id INT PRIMARY KEY);
            SET FOREIGN_KEY_CHECKS = 0;
            """
        )
        self._assert_sql_fails(sql, dialect="mysql", expected_fragment="FOREIGN_KEY_CHECKS", expected_line=2)

    def test_reject_unresolvable_table_or_column(self):
        self._assert_sql_fails(
            "ALTER TABLE missing_tbl ADD COLUMN x INT;\n",
            expected_fragment="undeclared table 'missing_tbl'",
        )
        self._assert_sql_fails(
            "CREATE TABLE users (id INT PRIMARY KEY);\nALTER TABLE users DROP COLUMN missing_col;\n",
            expected_fragment="column 'missing_col' does not exist",
        )

    def test_reject_empty_directory_and_missing_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp) / "empty_migs"
            empty_dir.mkdir()
            with self.assertRaises(SqlExtractError) as ctx:
                extract_sql_migration([empty_dir])
            self.assertIn("no .sql", str(ctx.exception))

            missing = Path(tmp) / "does_not_exist.sql"
            with self.assertRaises(SqlExtractError):
                extract_sql_migration([missing])

    def test_reject_unknown_xiryu_pragma_and_undeclared_deploy_release(self):
        self._assert_sql_fails(
            "CREATE TABLE users (id INT PRIMARY KEY);\n-- xiryu: typo_pragma v1 -> v2\n",
            expected_fragment="unrecognized -- xiryu: directive",
            expected_line=2,
        )
        self._assert_sql_fails(
            "CREATE TABLE users (id INT PRIMARY KEY);\n-- xiryu: rolling_deploy v1 -> v2\n",
            expected_fragment="undeclared release 'v1'",
        )

    def test_reject_invalid_manifest_and_parameters(self):
        with tempfile.TemporaryDirectory() as tmp:
            sql_p = Path(tmp) / "001.sql"
            sql_p.write_text("CREATE TABLE users (id INT PRIMARY KEY);\n", encoding="utf-8")

            with self.assertRaises(SqlExtractError):
                extract_sql_migration([sql_p], dialect="sqlite")

            with self.assertRaises(SqlExtractError):
                extract_sql_migration([sql_p], horizon=-1)

            with self.assertRaises(SqlExtractError):
                extract_sql_migration([sql_p], checks=["nonexistent_policy"])

            bad_rel = Path(tmp) / "bad_releases.toml"
            bad_rel.write_text(
                textwrap.dedent(
                    """\
                    [[releases]]
                    name = "v1"
                    reads = ["nonexistent_table.id"]
                    writes = []
                    """
                ),
                encoding="utf-8",
            )
            with self.assertRaises(SqlExtractError) as ctx:
                extract_sql_migration([sql_p], releases_path=bad_rel)
            self.assertIn("unknown table 'nonexistent_table'", str(ctx.exception))

            # Horizon > MAX_HORIZON (32), self-column FK, and deploy_after from == to must fail closed
            out_h32 = extract_sql_migration([sql_p], horizon=32)
            self.assertIn("horizon 32\n", out_h32)
            with self.assertRaises(SqlExtractError):
                extract_sql_migration([sql_p], horizon=33)

            self._assert_sql_fails(
                "CREATE TABLE t (id INT PRIMARY KEY REFERENCES t(id));\n",
                expected_fragment="self-column foreign key",
            )
            self._assert_sql_fails(
                "CREATE TABLE t (id INT PRIMARY KEY);\n-- xiryu: rolling_deploy v1 -> v1\n",
                expected_fragment="must be distinct",
            )

    def test_reject_c1_serial_types_in_alter_table(self):
        for stype in ("serial", "smallserial", "bigserial", "serial2", "serial4", "serial8"):
            with self.subTest(stype=stype):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id INT PRIMARY KEY);\nALTER TABLE users ADD COLUMN seq {stype};\n",
                    expected_fragment="SERIAL column rewrites the table",
                    expected_line=2,
                )
        self._assert_sql_fails(
            "CREATE TABLE users (id INT PRIMARY KEY, seq BIGINT);\nALTER TABLE users MODIFY COLUMN seq bigserial;\n",
            dialect="mysql",
            expected_fragment="SERIAL column rewrites the table",
            expected_line=2,
        )

    def test_reject_c2_volatile_or_non_literal_default_in_alter_table(self):
        bad_defaults = [
            "gen_random_uuid()",
            "uuid_generate_v4()",
            "nextval('users_id_seq')",
            "random()",
            "clock_timestamp()",
            "now()",
            "CURRENT_TIMESTAMP",
            "(SELECT 1)",
            "1 + 2",
            "'a' || 'b'",
            "email",
            "CAST(now() AS TEXT)",
            "CAST((now())::text AS VARCHAR(10))::text",
            "CAST(NULL AS TEXT AS TEXT)",
            "('ok')::text::",
            "CAST('ok' AS TEXT) || ('more')",
            "now()::text",
        ]
        for expr in bad_defaults:
            with self.subTest(expr=expr):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\nALTER TABLE users ADD COLUMN tok TEXT DEFAULT {expr};\n",
                    expected_fragment="non-constant/potentially volatile DEFAULT",
                    expected_line=2,
                )
        self._assert_sql_fails(
            "CREATE TABLE users (id BIGSERIAL PRIMARY KEY, tok TEXT);\nALTER TABLE users ALTER COLUMN tok SET DEFAULT gen_random_uuid();\n",
            expected_fragment="non-constant/potentially volatile DEFAULT",
            expected_line=2,
        )
        self._assert_sql_fails(
            "CREATE TABLE users (id BIGINT PRIMARY KEY, tok VARCHAR(64));\nALTER TABLE users MODIFY COLUMN tok VARCHAR(64) DEFAULT (UUID());\n",
            dialect="mysql",
            expected_fragment="non-constant/potentially volatile DEFAULT",
            expected_line=2,
        )
        # Simple constant literals (with optional ::type or CAST(<lit> AS <type>)) are allowed in ALTER TABLE
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ok_defaults.sql"
            p.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE users (id BIGSERIAL PRIMARY KEY, a TEXT, b INT);
                    ALTER TABLE users ADD COLUMN c1 TEXT DEFAULT 'ok'::varchar(10);
                    ALTER TABLE users ADD COLUMN c2 INT DEFAULT -1;
                    ALTER TABLE users ADD COLUMN c3 INT DEFAULT +42;
                    ALTER TABLE users ADD COLUMN c4 BOOLEAN DEFAULT TRUE;
                    ALTER TABLE users ADD COLUMN c5 TEXT DEFAULT CAST('hello' AS TEXT);
                    ALTER TABLE users ALTER COLUMN a SET DEFAULT CAST(NULL AS VARCHAR(10));
                    ALTER TABLE users ALTER COLUMN b SET DEFAULT ('0'::integer);
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="postgres")
        self.assertIn("add_column users.c1 nullable default\n", out)
        self.assertIn("add_column users.c2 nullable default\n", out)
        self.assertIn("add_column users.c5 nullable default\n", out)
        self.assertIn("drop_default users.a\n", out)
        self.assertIn("set_default users.b\n", out)

    def test_reject_c3_generated_columns_in_alter_table(self):
        for col_clause in (
            "ADD COLUMN email_len INT GENERATED ALWAYS AS (length(email)) STORED",
            "ADD COLUMN seq BIGINT GENERATED ALWAYS AS IDENTITY",
            "ADD COLUMN seq BIGINT GENERATED BY DEFAULT AS IDENTITY",
        ):
            with self.subTest(col_clause=col_clause):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\nALTER TABLE users {col_clause};\n",
                    expected_fragment="GENERATED",
                    expected_line=2,
                )
        self._assert_sql_fails(
            "CREATE TABLE users (id BIGINT PRIMARY KEY, email_len INT);\nALTER TABLE users MODIFY COLUMN email_len INT GENERATED ALWAYS AS (1) STORED;\n",
            dialect="mysql",
            expected_fragment="GENERATED",
            expected_line=2,
        )

    def test_reject_c4_inline_unique_and_pk_in_alter_table(self):
        for stmt in (
            "ALTER TABLE users ADD COLUMN handle TEXT UNIQUE;",
            "ALTER TABLE users ADD COLUMN alt_id INT PRIMARY KEY;",
        ):
            with self.subTest(stmt=stmt):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\n{stmt}\n",
                    expected_fragment="inline UNIQUE/PRIMARY KEY in ALTER TABLE",
                    expected_line=2,
                )
        for stmt in (
            "ALTER TABLE users MODIFY COLUMN email VARCHAR(255) UNIQUE;",
            "ALTER TABLE users MODIFY COLUMN email VARCHAR(255) UNIQUE KEY;",
            "ALTER TABLE users CHANGE COLUMN email email VARCHAR(255) PRIMARY KEY;",
        ):
            with self.subTest(stmt=stmt):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255));\n{stmt}\n",
                    dialect="mysql",
                    expected_fragment="inline UNIQUE/PRIMARY KEY in ALTER TABLE",
                    expected_line=2,
                )

    def test_reject_c5_and_c10_pg_same_txn_or_multi_action_validate(self):
        # c5: NOT VALID + VALIDATE CONSTRAINT in same BEGIN...COMMIT
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email VARCHAR(255) NOT NULL);
                BEGIN;
                ALTER TABLE users ADD CONSTRAINT chk_email_nn CHECK (email IS NOT NULL) NOT VALID;
                ALTER TABLE users VALIDATE CONSTRAINT chk_email_nn;
                COMMIT;
                """
            ),
            expected_fragment="same PostgreSQL transaction",
            expected_line=4,
        )
        # c5: ACCESS EXCLUSIVE ALTER TABLE + VALIDATE CONSTRAINT in same BEGIN...COMMIT
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);
                ALTER TABLE users ADD CONSTRAINT chk_e CHECK (email IS NOT NULL) NOT VALID;
                BEGIN;
                ALTER TABLE users ADD COLUMN bio TEXT;
                ALTER TABLE users VALIDATE CONSTRAINT chk_e;
                COMMIT;
                """
            ),
            expected_fragment="same PostgreSQL transaction",
            expected_line=5,
        )
        # c5: ACCESS EXCLUSIVE ALTER TABLE (or NOT VALID) + CREATE INDEX in same BEGIN...COMMIT
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);
                BEGIN;
                ALTER TABLE users ADD COLUMN bio TEXT;
                CREATE INDEX idx_users_bio ON users (bio);
                COMMIT;
                """
            ),
            expected_fragment="same PostgreSQL transaction",
            expected_line=4,
        )
        # c10: ADD CONSTRAINT ... NOT VALID + VALIDATE CONSTRAINT in same ALTER TABLE statement
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email VARCHAR(255) NOT NULL);
                ALTER TABLE users ADD COLUMN handle text, ADD CONSTRAINT chk_h CHECK (handle IS NOT NULL) NOT VALID, VALIDATE CONSTRAINT chk_h;
                """
            ),
            expected_fragment="same ALTER TABLE statement",
            expected_line=2,
        )

    def test_reject_c6_mysql_add_check_and_fk_lock_none(self):
        for stmt in (
            "ALTER TABLE users ADD CONSTRAINT chk_email_nn CHECK (email IS NOT NULL);",
            "ALTER TABLE users ADD CHECK (email IS NOT NULL);",
            "ALTER TABLE users ADD COLUMN nick TEXT CHECK (nick IS NOT NULL);",
        ):
            with self.subTest(stmt=stmt):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255));\n{stmt}\n",
                    dialect="mysql",
                    expected_fragment="MySQL ADD CHECK evaluates rows across the table",
                    expected_line=2,
                )
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE orgs (id BIGINT PRIMARY KEY);
                CREATE TABLE users (id BIGINT PRIMARY KEY, org_id BIGINT);
                ALTER TABLE users ADD CONSTRAINT fk_u_org FOREIGN KEY (org_id) REFERENCES orgs(id), ALGORITHM=INPLACE, LOCK=NONE;
                """
            ),
            dialect="mysql",
            expected_fragment="incompatible with LOCK=NONE",
            expected_line=3,
        )

    def test_c7_mysql_type_change_detection_and_manifest_column_type(self):
        # c7 shrink: VARCHAR(255) -> VARCHAR(20)
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGINT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(255) NOT NULL);
                ALTER TABLE users MODIFY email VARCHAR(20) NOT NULL DEFAULT 'x';
                """
            ),
            dialect="mysql",
            expected_fragment="data-type change",
            expected_line=2,
        )
        # Signedness / parameter changes
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGINT PRIMARY KEY, age INT);
                ALTER TABLE users MODIFY COLUMN age INT UNSIGNED NULL;
                """
            ),
            dialect="mysql",
            expected_fragment="data-type change",
            expected_line=2,
        )
        # Canonical whitespace/case normalization matches and manifest "type" works
        with tempfile.TemporaryDirectory() as tmp:
            sql_p = Path(tmp) / "m.sql"
            sql_p.write_text(
                textwrap.dedent(
                    """\
                    ALTER TABLE users MODIFY COLUMN email VARCHAR ( 255 ) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE;
                    """
                ),
                encoding="utf-8",
            )
            rel_ok = Path(tmp) / "rel_ok.toml"
            rel_ok.write_text(
                textwrap.dedent(
                    """\
                    dialect = "mysql"
                    [[tables]]
                    name = "users"
                    columns = [
                      { name = "id", pk = true, default = true, type = "bigint" },
                      { name = "email", nullable = true, type = "varchar(255)" },
                    ]
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([sql_p], releases_path=rel_ok)
            self.assertIn("set_not_null users.email lock_none\n", out)

            rel_missing_type = Path(tmp) / "rel_no_type.toml"
            rel_missing_type.write_text(
                textwrap.dedent(
                    """\
                    dialect = "mysql"
                    [[tables]]
                    name = "users"
                    columns = [
                      { name = "id", pk = true, default = true },
                      { name = "email", nullable = true },
                    ]
                    """
                ),
                encoding="utf-8",
            )
            with self.assertRaises(SqlExtractError) as ctx:
                extract_sql_migration([sql_p], releases_path=rel_missing_type)
            self.assertIn("baseline column type is unknown", str(ctx.exception))

    def test_c8_c9_c11_tokenizer_hardening(self):
        # c8: MySQL `--` without trailing whitespace is NOT a comment
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGINT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(255) NOT NULL);
                SET lock_wait_timeout = 5
                --1; ALTER TABLE users DROP COLUMN email;
                """
            ),
            dialect="mysql",
            expected_fragment="SET lock_wait_timeout",
            expected_line=3,
        )
        self._assert_sql_fails(
            "CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255));\n--comment_without_space\n",
            dialect="mysql",
            expected_line=2,
        )
        # Valid MySQL `-- ` comment and trailing `--` at EOF still succeed
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "my_ok.sql"
            p.write_text(
                "CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255)); -- ok\n--",
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="mysql")
            self.assertIn("dialect mysql\n", out)

        # c9: Postgres `$` inside unquoted identifiers (`f$q$`) does not swallow following statements
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email VARCHAR(255) NOT NULL);
                ALTER TABLE users ADD COLUMN contact_email text DEFAULT '';
                UPDATE users SET contact_email = email || f$q$(1);
                ALTER TABLE users DROP COLUMN email;
                UPDATE users SET contact_email = f$q$(1) WHERE contact_email IS NULL;
                """
            ),
            dialect="postgres",
            expected_fragment="WHERE contact_email IS NULL",
            expected_line=3,
        )
        self._assert_sql_fails(
            "CREATE TABLE f$q$ (id INT PRIMARY KEY);\n",
            dialect="postgres",
            expected_fragment="invalid table or schema 'f$q$'",
        )

        # c11: Postgres nested `/* /* ... */ */` block comments
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email VARCHAR(255) NOT NULL);
                /* outer /* inner */ ALTER TABLE users DROP COLUMN email; */
                SELECT 1;
                """
            ),
            dialect="postgres",
            expected_fragment="SELECT",
            expected_line=3,
        )
        self._assert_sql_fails(
            "CREATE TABLE users (id INT PRIMARY KEY);\n/* outer /* inner */\n",
            dialect="postgres",
            expected_fragment="unterminated /* ... */ block comment",
            expected_line=2,
        )

    def test_reject_pg_begin_txn_with_update_and_access_exclusive_alter(self):
        # t_pg_begin_txn_update: ALTER TABLE followed by UPDATE in same PG transaction
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGINT PRIMARY KEY, email TEXT NOT NULL);
                BEGIN;
                ALTER TABLE users ADD COLUMN c2 TEXT DEFAULT '';
                UPDATE users SET c2 = 'x' WHERE c2 IS NULL;
                COMMIT;
                """
            ),
            dialect="postgres",
            expected_fragment="UPDATE backfill cannot run in the same PostgreSQL transaction",
            expected_line=4,
        )
        # Reverse order: UPDATE followed by ACCESS EXCLUSIVE ALTER TABLE in same PG transaction
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGINT PRIMARY KEY, c2 TEXT);
                START TRANSACTION;
                UPDATE users SET c2 = 'x' WHERE c2 IS NULL;
                ALTER TABLE users ALTER COLUMN c2 SET NOT NULL;
                COMMIT;
                """
            ),
            dialect="postgres",
            expected_fragment="ACCESS EXCLUSIVE ALTER TABLE action cannot run in the same PostgreSQL transaction after UPDATE backfill",
            expected_line=4,
        )
        # Separate transactions + safe expand-contract flow succeed (COMMIT resets tx flags)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pg_sep_txn.sql"
            p.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE users (id BIGINT PRIMARY KEY, email TEXT NOT NULL);
                    BEGIN;
                    ALTER TABLE users ADD COLUMN c2 TEXT DEFAULT '';
                    COMMIT;
                    BEGIN;
                    UPDATE users SET c2 = 'x' WHERE c2 IS NULL;
                    COMMIT;
                    BEGIN;
                    ALTER TABLE users ADD CONSTRAINT chk_c2_nn CHECK (c2 IS NOT NULL) NOT VALID;
                    COMMIT;
                    ALTER TABLE users VALIDATE CONSTRAINT chk_c2_nn;
                    ALTER TABLE users ALTER COLUMN c2 SET NOT NULL;
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="postgres")
            self.assertIn("  add_column users.c2 nullable default\n", out)
            self.assertIn("  backfill users.c2\n", out)
            self.assertIn("  validate_check users.c2\n", out)

    def test_reject_mysql_alter_table_blocking_algo_or_lock(self):
        # t_my_modify_algo_copy + ADD/DROP COLUMN with ALGORITHM=COPY / LOCK=SHARED / LOCK=EXCLUSIVE
        cases = (
            "ALTER TABLE users MODIFY COLUMN email VARCHAR(255) NULL, ALGORITHM=COPY;",
            "ALTER TABLE users ADD COLUMN nick VARCHAR(64), ALGORITHM=COPY;",
            "ALTER TABLE users DROP COLUMN email, ALGORITHM=COPY;",
            "ALTER TABLE users ADD COLUMN nick VARCHAR(64), ALGORITHM=INPLACE, LOCK=SHARED;",
            "ALTER TABLE users MODIFY COLUMN email VARCHAR(255) NULL, ALGORITHM=INPLACE, LOCK=EXCLUSIVE;",
            "ALTER TABLE users DROP COLUMN email, LOCK=EXCLUSIVE;",
        )
        for stmt in cases:
            with self.subTest(stmt=stmt):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255) NOT NULL);\n{stmt}\n",
                    dialect="mysql",
                    expected_fragment="blocking MySQL ALTER TABLE option",
                    expected_line=2,
                )
        # Safe online ALTER TABLE options still succeed
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "my_online_ok.sql"
            p.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255) NULL);
                    ALTER TABLE users ADD COLUMN nick VARCHAR(64) NULL, ALGORITHM=INSTANT;
                    ALTER TABLE users MODIFY COLUMN email VARCHAR(255) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE;
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="mysql")
            self.assertIn("  add_column users.nick nullable\n", out)
            self.assertIn("  set_not_null users.email lock_none\n", out)

    def test_reject_inline_check_in_alter_add_column(self):
        for dialect in ("postgres", "mysql"):
            for stmt in (
                "ALTER TABLE users ADD COLUMN nick TEXT CHECK (nick IS NOT NULL);",
                "ALTER TABLE users ADD COLUMN nick TEXT CONSTRAINT chk_nick CHECK (nick IS NOT NULL);",
                "ALTER TABLE users ADD COLUMN age INT CHECK (age > 0);",
            ):
                with self.subTest(dialect=dialect, stmt=stmt):
                    self._assert_sql_fails(
                        f"CREATE TABLE users (id BIGINT PRIMARY KEY);\n{stmt}\n",
                        dialect=dialect,
                        expected_fragment="inline CHECK constraint in ALTER TABLE ... ADD COLUMN is not supported",
                        expected_line=2,
                    )
        # Baseline CREATE TABLE inline CHECK (in_alter=False) and PG ADD CONSTRAINT ... CHECK NOT VALID remain intact
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pg_check_baseline.sql"
            p.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE users (
                        id BIGINT PRIMARY KEY,
                        email TEXT CHECK (email IS NOT NULL)
                    );
                    ALTER TABLE users ADD COLUMN nick TEXT;
                    ALTER TABLE users ADD CONSTRAINT chk_nick_nn CHECK (nick IS NOT NULL) NOT VALID;
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="postgres")
            self.assertIn("  col email not_null\n", out)
            self.assertIn("  add_check_not_null users.nick not_valid\n", out)

    def test_reject_mysql_double_quoted_tokens(self):
        # t_my_dq_default
        self._assert_sql_fails(
            textwrap.dedent(
                """\
                CREATE TABLE users (id BIGINT PRIMARY KEY);
                ALTER TABLE users ADD COLUMN n VARCHAR(32) DEFAULT "anon";
                """
            ),
            dialect="mysql",
            expected_fragment="ANSI_QUOTES",
            expected_line=2,
        )
        # t_my_dq_gen
        self._assert_sql_fails(
            'CREATE TABLE users (id BIGINT PRIMARY KEY, a VARCHAR(32), g VARCHAR(32) GENERATED ALWAYS AS ("a") VIRTUAL);\n',
            dialect="mysql",
            expected_fragment="ANSI_QUOTES",
            expected_line=1,
        )
        # t_my_dq_create_baseline
        self._assert_sql_fails(
            'CREATE TABLE "users" (id BIGINT PRIMARY KEY, email VARCHAR(255));\n',
            dialect="mysql",
            expected_fragment="ANSI_QUOTES",
            expected_line=1,
        )
        # Backticks and single-quoted strings containing `"` remain valid in MySQL
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "my_quotes_ok.sql"
            p.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE `users` (`id` BIGINT PRIMARY KEY, `tag` VARCHAR(32) DEFAULT 'a"b');
                    ALTER TABLE `users` ADD COLUMN `note` VARCHAR(64) DEFAULT 'ok', ALGORITHM=INSTANT;
                    """
                ),
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="mysql")
            self.assertIn("  add_column users.note nullable default\n", out)

    def test_reject_mysql_mariadb_executable_comments(self):
        # t_my_mariadb_exec and MySQL /*! ... */ executable comments
        for comment in (
            "/*M!100302 ALTER TABLE users ADD COLUMN x INT; */",
            "/*m! SELECT 1 */",
            "/*!50000 ALTER TABLE users ADD COLUMN x INT */",
        ):
            with self.subTest(comment=comment):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGINT PRIMARY KEY);\n{comment}\n",
                    dialect="mysql",
                    expected_fragment="executable MySQL/MariaDB conditional comment",
                    expected_line=2,
                )
        # Non-executable /*M! ... */ in Postgres is a normal block comment
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pg_comment_ok.sql"
            p.write_text(
                "/*M! normal comment in postgres */\nCREATE TABLE users (id BIGINT PRIMARY KEY);\n",
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="postgres")
            self.assertIn("dialect postgres\n", out)

    def test_reject_commit_and_end_and_chain_while_accepting_no_chain(self):
        # Major 1: COMMIT/END AND CHAIN implicitly starts a new transaction -> fail closed
        for commit_stmt in (
            "COMMIT AND CHAIN;",
            "COMMIT WORK AND CHAIN;",
            "COMMIT TRANSACTION AND CHAIN;",
            "END AND CHAIN;",
            "END WORK AND CHAIN;",
            "END TRANSACTION AND CHAIN;",
        ):
            with self.subTest(commit_stmt=commit_stmt):
                self._assert_sql_fails(
                    textwrap.dedent(
                        f"""\
                        CREATE TABLE users (id BIGSERIAL PRIMARY KEY, nick TEXT);
                        BEGIN;
                        {commit_stmt}
                        ALTER TABLE users ADD COLUMN n INT;
                        UPDATE users SET nick = 'x' WHERE nick IS NULL;
                        BEGIN;
                        COMMIT;
                        """
                    ),
                    dialect="postgres",
                    expected_fragment="COMMIT/END AND CHAIN implicitly starts a new transaction",
                    expected_line=3,
                )
        # Valid COMMIT / END forms including AND NO CHAIN still succeed
        for ok_stmt in (
            "COMMIT;",
            "COMMIT WORK;",
            "COMMIT TRANSACTION;",
            "COMMIT AND NO CHAIN;",
            "END;",
            "END WORK;",
            "END TRANSACTION;",
            "END AND NO CHAIN;",
        ):
            with self.subTest(ok_stmt=ok_stmt):
                with tempfile.TemporaryDirectory() as tmp:
                    p = Path(tmp) / "ok_commit.sql"
                    p.write_text(
                        textwrap.dedent(
                            f"""\
                            CREATE TABLE users (id BIGSERIAL PRIMARY KEY, nick TEXT);
                            BEGIN;
                            ALTER TABLE users ADD COLUMN n INT;
                            {ok_stmt}
                            UPDATE users SET nick = 'x' WHERE nick IS NULL;
                            """
                        ),
                        encoding="utf-8",
                    )
                    out = extract_sql_migration([p], dialect="postgres")
                    self.assertIn("  add_column users.n nullable\n", out)
                    self.assertIn("  backfill users.nick\n", out)

    def test_reject_bare_carriage_return_and_nul_while_accepting_crlf(self):
        # Major 2: bare `\r` without `\n` fails closed in both MySQL and Postgres (file & stdin)
        for dialect in ("mysql", "postgres"):
            with self.subTest(dialect=dialect, kind="bare_cr_comment"):
                self._assert_sql_fails(
                    "CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255) NOT NULL);\n"
                    "-- add n\rALTER TABLE users ADD COLUMN n INT;\n",
                    dialect=dialect,
                    expected_fragment="bare carriage return",
                    expected_line=2,
                )
            with self.subTest(dialect=dialect, kind="bare_cr_nul"):
                self._assert_sql_fails(
                    "CREATE TABLE users (id BIGINT PRIMARY KEY);\nALTER TABLE users ADD COLUMN n INT;\x00\n",
                    dialect=dialect,
                    expected_fragment="NUL byte",
                    expected_line=2,
                )
        # Stdin via CLI subprocess with raw bare `\r` bytes also fails closed exit 2
        p_cr = subprocess.run(
            [str(native_xiryu()), "domain", "sql-extract", "-", "--dialect", "mysql"],
            input=b"CREATE TABLE users (id BIGINT PRIMARY KEY);\n-- add\rALTER TABLE users ADD COLUMN n INT;\n",
            cwd=REPO,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(p_cr.returncode, 2, p_cr.stdout.decode() + p_cr.stderr.decode())
        self.assertIn("bare carriage return", p_cr.stderr.decode())

        # Standard CRLF (`\r\n`) is accepted in both MySQL and Postgres
        for dialect in ("mysql", "postgres"):
            with self.subTest(dialect=dialect, kind="crlf_ok"):
                with tempfile.TemporaryDirectory() as tmp:
                    p = Path(tmp) / "crlf_ok.sql"
                    with open(p, "w", encoding="utf-8", newline="") as f:
                        f.write(
                            "CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255) NOT NULL);\r\n"
                            "-- add n\r\n"
                            "ALTER TABLE users ADD COLUMN n INT;\r\n"
                        )
                    out = extract_sql_migration([p], dialect=dialect)
                    self.assertIn("  add_column users.n nullable\n", out)

    def test_reject_mysql_backslash_in_single_quoted_string_literal(self):
        # Major 3: backslash inside `'...'` in MySQL depends on NO_BACKSLASH_ESCAPES sql_mode
        for bad_sql in (
            "CREATE TABLE users (id BIGINT PRIMARY KEY, email VARCHAR(255));\n"
            "ALTER TABLE users ADD COLUMN n VARCHAR(64) DEFAULT 'a\\'; ALTER TABLE users DROP COLUMN email; -- ';\n",
            "CREATE TABLE users (id BIGINT PRIMARY KEY);\n"
            "ALTER TABLE users ADD COLUMN n VARCHAR(64) DEFAULT 'a\\\\b';\n",
            "CREATE TABLE users (id BIGINT PRIMARY KEY);\n"
            "ALTER TABLE users ADD COLUMN n VARCHAR(64) DEFAULT E'a\\'b';\n",
        ):
            with self.subTest(bad_sql=bad_sql):
                self._assert_sql_fails(
                    bad_sql,
                    dialect="mysql",
                    expected_fragment="NO_BACKSLASH_ESCAPES",
                    expected_line=2,
                )
        # Doubled single-quote escaping (`'it''s'`) remains valid in MySQL
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "my_doubled_quote_ok.sql"
            p.write_text(
                "CREATE TABLE users (id BIGINT PRIMARY KEY);\n"
                "ALTER TABLE users ADD COLUMN n VARCHAR(64) DEFAULT 'it''s', ALGORITHM=INSTANT;\n",
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="mysql")
            self.assertIn("  add_column users.n nullable default\n", out)
        # PostgreSQL standard strings with backslash and E'...' remain valid
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pg_bslash_ok.sql"
            p.write_text(
                "CREATE TABLE users (id BIGINT PRIMARY KEY);\n"
                "ALTER TABLE users ADD COLUMN a TEXT DEFAULT 'x\\y';\n"
                "ALTER TABLE users ADD COLUMN b TEXT DEFAULT E'it\\'s';\n",
                encoding="utf-8",
            )
            out = extract_sql_migration([p], dialect="postgres")
            self.assertIn("  add_column users.a nullable default\n", out)
            self.assertIn("  add_column users.b nullable default\n", out)

    def test_reject_duplicate_algorithm_or_lock_option(self):
        # Minor 2: duplicate ALGORITHM or LOCK in ALTER TABLE or CREATE INDEX fails closed
        for stmt in (
            "ALTER TABLE users ALGORITHM=COPY, ALGORITHM=INSTANT, ADD COLUMN n INT;",
            "ALTER TABLE users ADD COLUMN n INT, ALGORITHM=INPLACE, ALGORITHM=INSTANT;",
            "ALTER TABLE users ADD COLUMN n INT ALGORITHM=COPY ALGORITHM=INSTANT;",
            "ALTER TABLE users ADD COLUMN n INT, LOCK=EXCLUSIVE, LOCK=NONE;",
            "ALTER TABLE users LOCK=SHARED, ADD COLUMN n INT, LOCK=NONE;",
            "CREATE INDEX idx_nick ON users (nick) ALGORITHM=COPY ALGORITHM=INSTANT;",
            "CREATE INDEX idx_nick ON users (nick) LOCK=EXCLUSIVE LOCK=NONE;",
        ):
            with self.subTest(stmt=stmt):
                self._assert_sql_fails(
                    f"CREATE TABLE users (id BIGINT PRIMARY KEY, nick VARCHAR(32));\n{stmt}\n",
                    dialect="mysql",
                    expected_fragment="duplicate ALGORITHM/LOCK option in statement",
                    expected_line=2,
                )


class SqlExtractCliAndSqlmCompatibilityTest(unittest.TestCase):
    def test_nested_null_backfill_cli_fails_without_emitting_model(self):
        result = subprocess.run(
            [str(native_xiryu()), "domain", "sql-extract", "-"],
            input="CREATE TABLE users (email TEXT);\nUPDATE users SET email = CAST((NULL) AS TEXT) WHERE email IS NULL;",
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("cannot backfill NULL values", result.stderr)

    def test_domain_sql_extract_cli_stdout_outfile_stdin_and_exit_2_errors(self):
        sql = textwrap.dedent(
            """\
            CREATE TABLE users (
                id SERIAL PRIMARY KEY,
                email TEXT NOT NULL UNIQUE
            );
            ALTER TABLE users ADD COLUMN nickname TEXT;
            CREATE INDEX CONCURRENTLY idx_users_nick ON users (nickname);
            """
        )
        # 1. Stdin (`-`) -> stdout
        p_stdin = subprocess.run(
            [
                str(native_xiryu()),
                "domain",
                "sql-extract",
                "-",
                "--dialect",
                "postgres",
                "--allow-rollback",
                "--horizon",
                "8",
                "--checks",
                "read_write_safety,zero_downtime_lock",
            ],
            input=sql,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p_stdin.returncode, 0, p_stdin.stdout + p_stdin.stderr)
        self.assertIn("dialect postgres\nhorizon 8\n", p_stdin.stdout)
        self.assertIn("migration allow_rollback {", p_stdin.stdout)
        self.assertIn("check read_write_safety, zero_downtime_lock", p_stdin.stdout)

        # 2. Directory + `--releases` + `-o PATH`
        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "sub" / "extracted.sqlm"
            pr_safe = EXAMPLES / "db" / "sql_pr_safe"
            p_dir = run_xiryu(
                "domain",
                "sql-extract",
                str(pr_safe),
                "--releases",
                str(pr_safe / "releases.toml"),
                "-o",
                str(out_p),
            )
            self.assertEqual(p_dir.returncode, 0, p_dir.stdout + p_dir.stderr)
            self.assertIn("[domain-sql-extract] Wrote", p_dir.stdout)
            extracted = out_p.read_text(encoding="utf-8")
            self.assertIn("rolling_deploy v1 -> v1_dual (pods: 3, min_ready: 2)", extracted)
            self.assertIn("rolling_deploy v1_dual -> v2 (pods: 3, min_ready: 2)", extracted)

            # 3. Unsupported SQL (`DROP TABLE`) exits 2 with `[xiryu] ERROR:` and zero traceback
            bad_sql = Path(td) / "bad.sql"
            bad_sql.write_text("CREATE TABLE t (id INT PRIMARY KEY);\nDROP TABLE t;\n", encoding="utf-8")
            p_bad = run_xiryu("domain", "sql-extract", str(bad_sql))
            self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
            self.assertIn("[xiryu] ERROR:", p_bad.stderr)
            self.assertNotIn("Traceback", p_bad.stderr)

    @requires_cadical
    @requires_kernel
    def test_every_extracted_sqlm_passes_translator_reference_and_1step_drat_tv(self):
        sqlm_dir = REPO / "domains" / "sql_migration"
        trans = domain_engine._load_module(sqlm_dir / "translator.py", "_test_se_sqlm_trans")
        ref = domain_engine._load_module(sqlm_dir / "reference.py", "_test_se_sqlm_ref")

        cases: list[tuple[str, str, str | None]] = [
            (
                "pr_safe",
                extract_sql_migration(
                    [EXAMPLES / "db" / "sql_pr_safe"],
                    releases_path=EXAMPLES / "db" / "sql_pr_safe" / "releases.toml",
                ),
                "VERIFIED",
            ),
            (
                "pr_unsafe",
                extract_sql_migration(
                    [EXAMPLES / "db" / "sql_pr_unsafe"],
                    releases_path=EXAMPLES / "db" / "sql_pr_unsafe" / "releases.toml",
                ),
                "VIOLATION",
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # MySQL online DDL + rolling deploy pragma with pods/min_ready
            mysql_sql = td_p / "mysql_online.sql"
            mysql_sql.write_text(
                textwrap.dedent(
                    """\
                    CREATE TABLE `accounts` (
                        `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
                        `handle` VARCHAR(64) NULL,
                        `deleted_at` DATETIME NULL
                    ) ENGINE=InnoDB;
                    ALTER TABLE `accounts` ADD COLUMN `display_name` VARCHAR(128) NULL, ALGORITHM=INSTANT;
                    -- xiryu: rolling_deploy v1 -> v2 (pods: 4, min_ready: 2)
                    UPDATE `accounts` SET `display_name` = 'anon' WHERE `display_name` IS NULL;
                    ALTER TABLE `accounts` MODIFY COLUMN `display_name` VARCHAR(128) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE;
                    CREATE UNIQUE INDEX `uq_acc_disp` ON `accounts` (`display_name`) ALGORITHM=INPLACE LOCK=NONE;
                    """
                ),
                encoding="utf-8",
            )
            mysql_rel = td_p / "mysql_releases.toml"
            mysql_rel.write_text(
                textwrap.dedent(
                    """\
                    dialect = "mysql"
                    [[releases]]
                    name = "v1"
                    reads = ["accounts.id", "accounts.handle"]
                    writes = ["accounts.handle"]
                    [[releases]]
                    name = "v2"
                    reads = ["accounts.id", "accounts.display_name"]
                    writes = ["accounts.handle", "accounts.display_name"]
                    """
                ),
                encoding="utf-8",
            )
            cases.append(("mysql_online_safe", extract_sql_migration([mysql_sql], releases_path=mysql_rel), "VERIFIED"))

        for label, sqlm_text, expected_verdict in cases:
            with self.subTest(case=label):
                xry_text = trans.translate(sqlm_text)
                parsed_xry = runner._parse(xry_text)
                ora = ref.evaluate(sqlm_text)
                sem = domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(sqlm_text))), allowed_modes=("bmc",))
                tv = domain_tv.validate_translation(sem, parsed_xry)
                self.assertEqual(tv.status, domain_tv.TV_PASS, f"{label}: {tv.reason}")
                pipe_res = runner.verify_spec(parsed_xry)
                self.assertEqual(pipe_res.status, ora["status"], label)
                if expected_verdict is not None:
                    self.assertEqual(pipe_res.status, expected_verdict, label)


if __name__ == "__main__":
    unittest.main()
