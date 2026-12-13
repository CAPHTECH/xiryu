"""Unit and integration tests for the `sql_migration` (`.sqlm`) Python DSFL."""
from __future__ import annotations

import ast
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_cli

import domain_engine
import domain_tv

SQLM_DIR = REPO / "domains" / "sql_migration"
EXAMPLES_DIR = SQLM_DIR / "examples"


def _load_sqlm_modules():
    trans = domain_engine._load_module(SQLM_DIR / "translator.py", "_test_sqlm_trans")
    ref = domain_engine._load_module(SQLM_DIR / "reference.py", "_test_sqlm_ref")
    gen = domain_engine._load_module(SQLM_DIR / "generator.py", "_test_sqlm_gen")
    faults = domain_engine._load_module(SQLM_DIR / "faults.py", "_test_sqlm_faults")
    return trans, ref, gen, faults


class SqlMigrationStaticTest(unittest.TestCase):
    def test_domain_structure_and_strict_independence(self) -> None:
        status, reason = domain_engine.check_domain_structure("sql_migration")
        self.assertEqual(status, "READY", reason)
        self.assertEqual(domain_engine.check_independence(SQLM_DIR), [])

        ref_src = (SQLM_DIR / "reference.py").read_text(encoding="utf-8")
        ref_tree = ast.parse(ref_src, filename="reference.py")
        imported = domain_engine._imported_roots(ref_tree)
        self.assertNotIn("re", imported, "reference.py must not import `re`")

        cfg = json.loads((SQLM_DIR / "domain.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["translation_validation"], "required")

        lst = run_cli("domain", "list")
        self.assertEqual(lst.returncode, 0, lst.stdout + lst.stderr)
        self.assertIn("sql_migration: READY", lst.stdout)

    def test_targeted_probes_survive_gate_deduplication(self) -> None:
        _, ref, gen, _ = _load_sqlm_modules()
        # Each fresh seed used to repeat the fixed seed's text at this index.
        for fresh, index, mutant in (
            (29325, 17, "M06-add-col-no-initial-null"),
            (10495, 29, "M21-create-index-uq-noop"),
            (2959, 33, "M34-add-col-unique-lock-ignore"),
        ):
            with self.subTest(fresh=fresh, mutant=mutant):
                texts = {gen.generate(seed, i)[0] for seed, i in (
                    (2026, index), (2026, index + 34), (fresh, index),
                )}
                hits = sum(ref.evaluate(text)["status"] != ref.evaluate(text, mutant=mutant)["status"]
                           for text in texts)
                self.assertEqual(hits, 3)

    def test_targeted_probe_names_are_distinct_and_repeatable(self) -> None:
        _, ref, gen, _ = _load_sqlm_modules()
        seen = set()
        for seed in (-16, -124, -2026, 2026, 0, 2**31 - 1, 10**200):
            for index in (-34 * 10**200 - 5, -5, *range(68)):
                text, meta = gen.generate(seed, index)
                self.assertEqual((text, meta), gen.generate(seed, index))
                self.assertNotIn(text, seen)
                seen.add(text)
                domain_tv.parse_semantics(ref.semantics(text))

    def test_mutants_faults_and_examples_manifest(self) -> None:
        trans, ref, _gen, faults = _load_sqlm_modules()
        self.assertGreaterEqual(len(ref.SEMANTIC_MUTANTS), 25)
        self.assertGreaterEqual(len(faults.FAULTS), 12)

        manifest = json.loads((EXAMPLES_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(manifest), 14)

        for fname, entry in sorted(manifest.items()):
            expected = entry["expected"]
            text = (EXAMPLES_DIR / fname).read_text(encoding="utf-8")
            ora = ref.evaluate(text)
            self.assertEqual(ora["status"], expected, f"{fname}: {ora}")
            xry = trans.translate(text)
            self.assertIn("mode bmc", xry)
            sem = domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(text))))
            ex_res = domain_tv.explore(sem)
            self.assertEqual(ex_res.status, expected, fname)
            if expected == "VIOLATION":
                self.assertEqual(ex_res.depth, ora["violation_depth"], fname)


class SqlMigrationNegativeSpecTest(unittest.TestCase):
    def test_invalid_specs_rejected_by_translator_and_reference(self) -> None:
        trans, ref, _gen, _faults = _load_sqlm_modules()
        bad_cases = [
            ("empty_no_table", "dialect postgres\n"),
            ("bad_dialect", "dialect oracle\ntable t { col id pk }\n"),
            ("dup_dialect", "dialect postgres\ndialect mysql\ntable t { col id pk }\n"),
            ("horizon_too_large", "horizon 33\ntable t { col id pk }\n"),
            ("horizon_too_short_0_mig", "horizon 0\ntable t { col id pk; col a }\nmigration { set_default t.a }\n"),
            ("horizon_too_short_lt_m", "horizon 1\ntable t { col id pk; col a }\nmigration { set_default t.a; create_index t.a }\n"),
            (
                "horizon_too_short_0_with_rel",
                "horizon 0\ntable t { col id pk }\nrelease r0 { reads: [t.id] }\n",
            ),
            (
                "horizon_too_short_eq_m_with_rel",
                "horizon 1\ntable t { col id pk }\nrelease r0 { reads: [t.id] }\nmigration { set_default t.id }\n",
            ),
            (
                "horizon_too_short_rollback_m_plus_1",
                "horizon 4\n"
                "table users { col id pk default; col legacy_token nullable }\n"
                "release v1 { reads: [users.id, users.legacy_token]; writes: [users.id, users.legacy_token] }\n"
                "release v2 { reads: [users.id]; writes: [users.id] }\n"
                "initial_release v1\n"
                "migration allow_rollback { rolling_deploy v1 -> v2; drop_column users.legacy_token }\n",
            ),
            (
                "horizon_too_short_sdel_m_plus_1",
                "horizon 2\n"
                "table users { col id pk; col deleted_at nullable soft_delete }\n"
                "table orders { col id pk; col user_id nullable }\n"
                "release v1 { reads: [orders.id]; soft_deletes: [users] }\n"
                "migration { add_fk orders.user_id -> users.id on_delete restrict not_valid }\n",
            ),
            ("horizon_leading_zero", "horizon 05\ntable t { col id pk }\n"),
            ("dup_horizon", "horizon 4\nhorizon 5\ntable t { col id pk }\n"),
            (
                "too_many_tables",
                "\n".join(f"table t{i} {{ col id pk }}" for i in range(5)) + "\n",
            ),
            ("empty_table", "table t { }\n"),
            (
                "too_many_cols_in_table",
                "table t {\n" + "\n".join(f"  col c{i} nullable" for i in range(7)) + "\n}\n",
            ),
            (
                "too_many_total_cols",
                "table t0 { col c0 pk; col c1; col c2; col c3; col c4; col c5 }\n"
                "table t1 { col c0 pk; col c1; col c2; col c3; col c4; col c5 }\n"
                "migration { add_column t0.extra nullable }\n",
            ),
            ("pk_and_nullable", "table t { col id pk nullable }\n"),
            ("nn_and_nullable", "table t { col a not_null nullable }\n"),
            ("two_soft_delete_cols", "table t { col a soft_delete; col b; soft_delete b }\n"),
            ("undeclared_soft_delete", "table t { col id pk; soft_delete missing }\n"),
            ("undeclared_fk_parent_table", "table t { col id pk; col pid; fk pid -> ghost.id }\n"),
            ("undeclared_fk_parent_col", "table p { col id pk }\ntable c { col pid; fk pid -> p.missing }\n"),
            ("init_fk_nonunique_parent", "table p { col id pk; col slug nullable }\ntable c { col id pk; col s nullable; fk s -> p.slug }\n"),
            ("self_col_fk", "table t { col id pk; fk id -> t.id }\n"),
            ("mysql_create_index_concurrently", "dialect mysql\ntable t { col id pk; col c }\nmigration { create_index t.c concurrently }\n"),
            ("mysql_add_fk_lock_none", "dialect mysql\ntable p { col id pk }\ntable c { col id pk; col pid }\nmigration { add_fk c.pid -> p.id lock_none }\n"),
            ("mysql_add_fk_not_valid", "dialect mysql\ntable p { col id pk }\ntable c { col id pk; col pid }\nmigration { add_fk c.pid -> p.id not_valid }\n"),
            ("pg_set_not_null_lock_none", "dialect postgres\ntable t { col id pk; col c nullable default }\nmigration { set_not_null t.c lock_none }\n"),
            ("pg_create_index_lock_none", "dialect postgres\ntable t { col id pk; col c }\nmigration { create_index t.c lock_none }\n"),
            ("pg_add_fk_lock_none", "dialect postgres\ntable p { col id pk }\ntable c { col id pk; col pid }\nmigration { add_fk c.pid -> p.id lock_none }\n"),
            (
                "too_many_releases",
                "table t { col id pk }\n"
                + "\n".join(f"release r{i} {{ reads: [] writes: [] }}" for i in range(5))
                + "\n",
            ),
            ("init_rel_without_releases", "table t { col id pk }\ninitial_release r0\n"),
            (
                "undeclared_init_rel",
                "table t { col id pk }\nrelease r0 { reads: [] writes: [] }\ninitial_release r9\n",
            ),
            (
                "too_many_mig_stmts",
                "table t { col id pk }\nmigration {\n"
                + "\n".join("  set_default t.id" for _ in range(13))
                + "\n}\n",
            ),
            (
                "rename_same_col",
                "table t { col id pk; col a }\nmigration { rename_column t.a -> a }\n",
            ),
            (
                "rename_wrong_table",
                "table t0 { col id pk }\ntable t1 { col id pk }\nmigration { rename_column t0.id -> t1.id2 }\n",
            ),
            (
                "deploy_same_release",
                "table t { col id pk }\nrelease r0 { reads: [] writes: [] }\nmigration { rolling_deploy r0 -> r0 }\n",
            ),
            (
                "bad_pods_zero",
                "table t { col id pk }\nrelease r0 { reads: [] }\nrelease r1 { reads: [] }\n"
                "migration { rolling_deploy r0 -> r1 (pods: 0, min_ready: 0) }\n",
            ),
            (
                "min_ready_gt_pods",
                "table t { col id pk }\nrelease r0 { reads: [] }\nrelease r1 { reads: [] }\n"
                "migration { rolling_deploy r0 -> r1 (pods: 2, min_ready: 3) }\n",
            ),
            ("unknown_assume_col", "table t { col id pk }\nassume col_exists(t.ghost)\n"),
            ("unknown_policy", "table t { col id pk }\ncheck bogus_policy\n"),
            ("dup_policy", "table t { col id pk }\ncheck fk_integrity, fk_integrity\n"),
            ("control_char", "table t { col id pk }\x00\n"),
        ]
        for label, spec_text in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError, msg=f"translator accepted {label}"):
                    trans.translate(spec_text)
                with self.assertRaises(ValueError, msg=f"reference.evaluate accepted {label}"):
                    ref.evaluate(spec_text)
                with self.assertRaises(ValueError, msg=f"reference.semantics accepted {label}"):
                    ref.semantics(spec_text)


class SqlMigrationSemanticsTest(unittest.TestCase):
    def test_explicit_start_complete_deploy_matches_rolling_deploy(self) -> None:
        _trans, ref, _gen, _faults = _load_sqlm_modules()
        base = """
        -- Mixed-pod write race using explicit start_deploy / complete_deploy
        table users { col id pk; col email not_null }
        release v1 { reads: [users.id] writes: [users.id] }
        release v2 { reads: [users.id, users.email] writes: [users.id, users.email] }
        migration {
          start_deploy v1 -> v2
          complete_deploy v1 -> v2
        }
        """
        res = ref.evaluate(base)
        self.assertEqual(res["status"], "VIOLATION")

    def test_set_null_on_nullable_child_reintroduces_null_for_backfill_safety(self) -> None:
        _trans, ref, _gen, _faults = _load_sqlm_modules()
        spec = """
        dialect mysql
        table orgs { col id pk }
        table memberships {
          col id pk
          col org_id nullable default
          fk org_id -> orgs.id on_delete set_null
        }
        release v1 {
          reads: [memberships.id]
          writes: [memberships.id, memberships.org_id]
          hard_deletes: [orgs]
        }
        migration {
          set_not_null memberships.org_id lock_none
        }
        """
        res = ref.evaluate(spec)
        self.assertEqual(res["status"], "VIOLATION")

    def test_rename_column_preserves_child_fk_and_add_col_unique_locks(self) -> None:
        trans, ref, _gen, _faults = _load_sqlm_modules()
        rename_cascade = """
        dialect postgres
        table users { col id pk; col deleted_at nullable soft_delete }
        table orders { col id pk; col user_id not_null; fk user_id -> users.id on_delete cascade }
        release v1 { reads: [orders.id] }
        release v2 { reads: [orders.id]; soft_deletes: [users] }
        initial_release v1
        migration {
          rename_column orders.user_id -> uid
          rolling_deploy v1 -> v2
        }
        check soft_delete_integrity
        """
        self.assertEqual(ref.evaluate(rename_cascade)["status"], "VIOLATION")
        sem = domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(rename_cascade))))
        self.assertEqual(domain_tv.explore(sem).status, "VIOLATION")
        self.assertIn("fk_act_1", trans.translate(rename_cascade))

        add_col_uq = """
        dialect postgres
        table users { col id pk }
        migration { add_column users.code nullable unique }
        """
        self.assertEqual(ref.evaluate(add_col_uq)["status"], "VIOLATION")

        default_h_long = "\n".join([
            "dialect postgres",
            "table users { col id pk; col email not_null }",
            "release a { reads: [users.id] }",
            "release b { reads: [users.id] }",
            "initial_release a",
            "migration {",
            *(["  rolling_deploy a -> b", "  rolling_deploy b -> a"] * 5),
            "  rolling_deploy a -> b",
            "  create_index users.email",
            "}",
        ]) + "\n"
        self.assertIn("steps 27", trans.translate(default_h_long))
        self.assertEqual(ref.evaluate(default_h_long)["status"], "VIOLATION")

    def test_horizon_lower_bound_rollback_and_soft_delete_regressions(self) -> None:
        trans, ref, _gen, _faults = _load_sqlm_modules()
        rb_tmpl = """
        dialect postgres
        horizon {h}
        table users {{
          col id pk default
          col legacy_token nullable
        }}
        release v1 {{ reads: [users.id, users.legacy_token]; writes: [users.id, users.legacy_token] }}
        release v2 {{ reads: [users.id]; writes: [users.id] }}
        initial_release v1
        migration allow_rollback {{
          rolling_deploy v1 -> v2
          drop_column users.legacy_token
        }}
        """
        with self.assertRaises(ValueError) as cm_rb:
            trans.translate(rb_tmpl.format(h=4))
        self.assertIn("minimum execution lower bound is 5", str(cm_rb.exception))
        with self.assertRaises(ValueError):
            ref.evaluate(rb_tmpl.format(h=4))
        self.assertEqual(ref.evaluate(rb_tmpl.format(h=5))["status"], "VIOLATION")
        sem_rb = domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(rb_tmpl.format(h=5)))))
        self.assertEqual(domain_tv.explore(sem_rb).status, "VIOLATION")

        sd_tmpl = """
        dialect postgres
        horizon {h}
        table users {{
          col id pk
          col deleted_at nullable soft_delete
        }}
        table orders {{
          col id pk
          col user_id nullable
        }}
        release v1 {{
          reads: [orders.id]
          soft_deletes: [users]
        }}
        migration {{
          add_fk orders.user_id -> users.id on_delete restrict not_valid
        }}
        check soft_delete_integrity
        """
        with self.assertRaises(ValueError) as cm_sd:
            trans.translate(sd_tmpl.format(h=2))
        self.assertIn("minimum execution lower bound is 3", str(cm_sd.exception))
        with self.assertRaises(ValueError):
            ref.evaluate(sd_tmpl.format(h=2))
        self.assertEqual(ref.evaluate(sd_tmpl.format(h=3))["status"], "VIOLATION")
        sem_sd = domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(sd_tmpl.format(h=3)))))
        self.assertEqual(domain_tv.explore(sem_sd).status, "VIOLATION")


@requires_cadical
@requires_kernel
class SqlMigrationLiveGateAndCliTest(unittest.TestCase):
    _cache_td: tempfile.TemporaryDirectory[str] | None = None
    _cli_env: dict[str, str] = {}

    @classmethod
    def setUpClass(cls) -> None:
        env_cache = os.environ.get("XIRYU_CACHE_DIR", "").strip()
        reuse_env_cache = False
        if env_cache:
            try:
                st = os.lstat(env_cache)
                reuse_env_cache = stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o777) == 0o700
            except OSError:
                reuse_env_cache = False
        if reuse_env_cache:
            cls._cache_td = None
            cls._cli_env = {**os.environ, "XIRYU_CACHE_DIR": env_cache}
        else:
            cls._cache_td = tempfile.TemporaryDirectory()
            cache_dir = Path(cls._cache_td.name) / "gate_cache"
            cache_dir.mkdir(mode=0o700)
            os.chmod(cache_dir, 0o700)
            cls._cli_env = {**os.environ, "XIRYU_CACHE_DIR": str(cache_dir)}

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._cache_td is not None:
            cls._cache_td.cleanup()
            cls._cache_td = None

    def test_domain_check_fast_gate_passes_100_percent(self) -> None:
        ok, report, _snap = domain_engine._run_domain_gate_with_snapshot(
            "sql_migration",
            count=68,
            seed=2026,
            fresh_count=34,
            quiet=True,
            stop_on_first_fault_hit=True,
        )
        self.assertTrue(ok, json.dumps(report, indent=2))
        self.assertEqual(report["translation_validation"], "required")
        self.assertGreaterEqual(len(report["examples"]), 14)
        self.assertEqual(report["tv_passed"], report["semantics_checked"])
        self.assertTrue(all(v["detected"] for v in report["faults"].values()))
        self.assertTrue(all(v["sufficient"] for v in report["sufficiency"].values()))

    def test_domain_verify_and_check_cli_end_to_end(self) -> None:
        safe = EXAMPLES_DIR / "pg_expand_contract_safe.sqlm"
        unsafe = EXAMPLES_DIR / "mixed_pod_soft_delete_race.sqlm"
        vac = EXAMPLES_DIR / "vacuous_contradictory_assume.sqlm"

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cli_env = self._cli_env

            emitted = td_path / "out.xry"
            p_ok = run_cli(
                "domain", "verify", "sql_migration", str(safe), "--emit-xry", str(emitted),
                env=cli_env, timeout=600,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(result_line(p_ok.stdout), "VERIFIED")
            self.assertTrue(emitted.is_file())

            p_viol = run_cli("check", "--domain", "sql_migration", str(unsafe), env=cli_env, timeout=120)
            self.assertEqual(p_viol.returncode, 1, p_viol.stdout + p_viol.stderr)
            self.assertEqual(result_line(p_viol.stdout), "VIOLATION")

            p_vac = run_cli("domain", "verify", "sql_migration", str(vac), env=cli_env, timeout=120)
            self.assertEqual(p_vac.returncode, 3, p_vac.stdout + p_vac.stderr)
            self.assertEqual(result_line(p_vac.stdout), "VACUOUS")

            bad_file = td_path / "bad.sqlm"
            bad_file.write_text("dialect invalid_db\ntable t { col id pk }\n", encoding="utf-8")
            p_err = run_cli("domain", "verify", "sql_migration", str(bad_file), env=cli_env, timeout=120)
            self.assertEqual(p_err.returncode, 2, p_err.stdout + p_err.stderr)
            self.assertIn("SPEC ERROR", p_err.stdout + p_err.stderr)


if __name__ == "__main__":
    unittest.main()
