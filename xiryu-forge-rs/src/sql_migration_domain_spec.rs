//! Persistent BoDD Phase A boundary for registering Rust native `sql_migration` (`.sqlm`)
//! as a Tier 2 [`VerifiedDomain`] across all eight unified commands (`check`, `meta`, `refine`,
//! `diff`, `structure`, `capability`, `ambiguity`, `conformance`) while keeping `prove --domain
//! sql_migration` rejected (exit 2) (Issue #425).
//!
//! Zero external dependencies. Mirrors `verified_domain_spec.rs` conventions.
//!
//! All Phase A design decisions are resolved and frozen below:
//!
//! - **`[Q1]` Canonical domain identity & command matrix**:
//!   - Canonical name: [`SQL_MIGRATION_DOMAIN_NAME`] = `"sql_migration"` (matches
//!     `^[a-z][a-z0-9_]*$`).
//!   - Extensions: [`SQL_MIGRATION_EXTENSIONS`] = `&[".sqlm"]` (case-insensitive suffix lookup).
//!   - Description: [`SQL_MIGRATION_DESCRIPTION`].
//!   - Supported commands: all 8 commands in [`VerifiedDomainCommand::ALL_SUPPORTED`] (`Check`,
//!     `Meta`, `Refine`, `Diff`, `Structure`, `Capability`, `Ambiguity`, `Conformance`).
//!   - `Prove` is unconditionally rejected by [`VerifiedDomainEngine::load_for_command`] with
//!     [`VerifiedDomainError::UnsupportedCommand`] (exit 2) without invoking `xiryu-tt`.
//!
//! - **`[Q2]` Exact Path A ↔ Path B bijection & `xiryu-decl-xry` `EnumEq` blocker**:
//!   Both `sql_migration::translator` (Path A) and `sql_migration::reference` (Path B) define
//!   the exact same `.xry` variable names, value domains, and action names, checked by
//!   `tv::check_correspondence`:
//!
//!   | Construct | `.xry` / `BSemantics` name (`xry_name`) | Kind & values | Stable `display_name` |
//!   | --- | --- | --- | --- |
//!   | Migration PC | `mig_pc` | `Int(0..=num_mig)` | `"migration.pc"` |
//!   | Previous release (iff `allow_rollback && !releases.is_empty()`) | `prev_rel` | `Enum(rel_none, rel_<r>...)` | `"migration.prev_release"` (`value_labels`: `[("rel_none","none"), ("rel_<r>","<r>")]`) |
//!   | Policy error flags (all 5) | `err_rw`, `err_null_constraint`, `err_blocking_lock`, `err_fk_integrity`, `err_soft_delete` | `Bool` | `"policy.<policy_name>"` |
//!   | Release active flag | `rel_active_<r>` | `Bool` | `"release.<r>.active"` |
//!   | Table soft-delete flag | `tbl_sd_<t>` | `Bool` | `"table.<t>.soft_deleted"` |
//!   | Column attributes (`ex`, `nn`, `def`, `uq`, `null`, `chknn`, `chkval`) | `col_<attr>_<tlen>_<t>__<c>` | `Bool` | `"<t>.<c>.<long_attr>"` (`exists`, `not_null`, `has_default`, `unique`, `has_null`, `check_not_null`, `check_valid`) |
//!   | Foreign key active / valid | `fk_act_<k>`, `fk_val_<k>` | `Bool` | `"fk.<ct>.<fkc>-><pt>.<pc>(<on_delete>).{active,valid}"` |
//!
//!   Action bijection:
//!
//!   | Action | `.xry` / `BSemantics` name (`xry_name`) | Stable `display_name` | `MetaRole` | `x.meta.group` |
//!   | --- | --- | --- | --- | --- |
//!   | Migration step `idx` | `act_mig_<idx>` | `"mig[<idx>]: <op> ..."` (matches `reference.rs::describe_step`) | `User` | `"mig:<idx>:<op>"` (or shared `"mig:rolling_deploy:<line_no>"` for expanded `rolling_deploy` pairs) |
//!   | Release read | `act_read_<r>` | `"app_read(<r>)"` | `Synthetic` | `"release:<r>:read"` |
//!   | Release write | `act_write_<r>` | `"app_write(<r>)"` | `Synthetic` | `"release:<r>:write"` |
//!   | Release soft delete | `act_sdel_<rlen>_<r>__<t>` | `"app_soft_delete(<r>, <t>)"` | `Synthetic` | `"release:<r>:soft_delete:<t>"` |
//!   | Release hard delete | `act_hdel_<rlen>_<r>__<t>` | `"app_hard_delete(<r>, <t>)"` | `Synthetic` | `"release:<r>:hard_delete:<t>"` |
//!   | Rollback | `act_rollback` | `"rollback_release"` | `Synthetic` | `"migration:rollback"` |
//!
//!   Note on `fk_act_<k>` / `fk_val_<k>`: `<k>` matches identically across Path A and Path B
//!   because both construct `fk_universe` in the same deterministic order (initial table/FK
//!   declaration order → `add_fk` step order → `rename_column` fixpoint order). Their
//!   `display_name` intentionally encodes the edge tuple rather than `<k>` so counterexample,
//!   `diff`, and `refine` labels stay stable and order-independent.
//!
//!   **`[Q2-BLOCKER]` (`xiryu-decl-xry` hardcoded `ev_` prefix in `BoolExpr::EnumEq`):**
//!   `xiryu-forge-rs/crates/xiryu-decl-xry/src/lib.rs` (lines 274–297) emits
//!   `format!("{pfx}{xname}{op}ev_{value}")` unconditionally for `BoolExpr::EnumEq`, ignoring
//!   `VarDecl::xry_values`. Meanwhile `sql_migration::translator`, `sql_migration::reference`,
//!   `domains/sql_migration/spec.md:87`, and `domains/sql_migration/reference.py` all define
//!   `enum prev_rel = rel_none | rel_<r0> | ...` (no `ev_` prefix). Consequently, lowering any
//!   `allow_rollback` `.sqlm` spec via `DeclarativeSpec` -> `xiryu_decl_xry::emit_xry_checked`
//!   produces `enum prev_rel = rel_none | rel_v1` paired with `init prev_rel==ev_none`, which
//!   `xry_parser::parse_xry_spec` rejects.
//!   - **Required backwards-compatible fix (Phase B / pre-Phase B)**: In
//!     `xiryu-forge-rs/crates/xiryu-decl-xry/src/lib.rs`, when lowering `BoolExpr::EnumEq`, look
//!     up `value` in `decl.values` (`VarValues::Strings`) and emit the matching
//!     `decl.xry_values[idx]` when present; fall back to `format!("ev_{value}")` otherwise.
//!     Existing declarative DSFL templates already populate `xry_values` with `ev_<value>`, so
//!     their emitted `.xry` output stays byte-identical.
//!   - `xiryu-decl-semantics` is NOT used on the Tier 2 `sql_migration` path (Path B is
//!     `sql_migration::reference::semantics`) and requires no change.
//!
//! - **`[Q3]` Strict Path A / Path B isolation**:
//!   - Path A ([`VerifiedDomain::lower_to_decl`]) MUST use ONLY `crate::sql_migration::translator`
//!     (zero calls, imports, AST, IR, lexer, parser, or helpers shared with `reference.rs`).
//!     Phase B may expose a Path A-only lowering helper inside `sql_migration::translator`.
//!   - Path B ([`VerifiedDomain::build_reference_semantics`]) MUST use ONLY
//!     `crate::sql_migration::reference::semantics`.
//!
//! - **`[Q4]` Metadata (`#: src:`, `x.meta.role`, `x.meta.group`) & Tier 2 purity**:
//!   - `bundle.annotated_dsl` records `#: src: <source_name>:<line_no>`,
//!     `#: x.meta.role: user|synthetic`, and `#: x.meta.group: <group_id>` lines for lowered
//!     constructs and MUST NEVER emit `#: x.frontend.origin:`.
//!   - Every [`DomainOriginEntry`] in `bundle.origin_entries` MUST keep `frontend_origin: None`.
//!   - `bundle.meta_groups` records both user migration step groups (`MetaRole::User`) and
//!     synthesized background traffic / rollback groups (`MetaRole::Synthetic`).
//!
//! - **`[Q5]` Empty migration & zero-action parity**:
//!   - When a `.sqlm` spec has no migration steps, no releases, and no rollback,
//!     `bundle.decl.actions` and `bundle.decl.raw_trans` are empty so
//!     `xiryu_decl_xry::emit_xry_checked` emits `trans false`, matching both
//!     `sql_migration::translator::translate` and `sql_migration::reference::semantics`.
//!
//! - **`[Q6]` `DeclarativeSpec` structural parity**:
//!   - `schema_name = "sql_migration"`, `mode = "bmc"`, `steps = parsed.horizon`,
//!     `initial_state = None`, and empty container/sequence/macro/liveness/fairness collections.
//!   - Every `ActionDef` keeps `modified = Vec::new()` and `sym_writes = Vec::new()` so
//!     `emit_xry_checked` does not inject spurious `havoc_tauts` or extra framing clauses,
//!     preserving exact `xry_parser` auto-framing semantics matching `translator.rs`.
//!   - Policies in `check` (or all 5 policies in canonical order when `check` is omitted) lower
//!     to `forbid err_<policy>`.
//!   - `assume` conjunctions lower to `DeclarativeSpec::assumes` (`rule` lines in `.xry`).
//!
//! - **`[Q7]` Source-level `domain_mutants` contract (`xiryu meta --domain sql_migration`)**:
//!   [`VerifiedDomain::domain_mutants`] parses the `.sqlm` source (failing closed with
//!   [`VerifiedDomainError::Spec`] on invalid input) and emits deterministic source-level
//!   [`DomainMutant`] values sorted by `(line_no, kind, id)`. Every `mutated_source` MUST be
//!   valid `.sqlm` that re-validates through Path A + Path B + 1-step DRAT TV:
//!   - `drop_not_valid`: `kind = "flag_drop"`, `role = User`, `group = "mig:flag:<line>"` —
//!     removes `not_valid` token from `add_check_not_null` / `add_fk` (PostgreSQL).
//!   - `drop_concurrently`: `kind = "flag_drop"`, `role = User`, `group = "mig:flag:<line>"` —
//!     removes `concurrently` token from `create_index` (PostgreSQL).
//!   - `drop_lock_none`: `kind = "flag_drop"`, `role = User`, `group = "mig:flag:<line>"` —
//!     removes `lock_none` token from `set_not_null` / `create_index` / `add_fk` (MySQL).
//!   - `disable_allow_rollback`: `kind = "flag_toggle"`, `role = User`,
//!     `group = "migration:allow_rollback"` — removes explicit `allow_rollback` from
//!     `migration allow_rollback {`.
//!   - `enable_allow_rollback`: `kind = "flag_toggle"`, `role = Synthetic`,
//!     `group = "migration:allow_rollback"` — speculative probe adding `allow_rollback` to
//!     `migration {` when at least one `release` is declared (excluded by default when
//!     `include_synthetic == false`).
//!   - `drop_assume`: `kind = "assume_drop"`, `role = User`, `group = "assume:<line>"` —
//!     removes one user-declared `assume ...` directive line.
//!   Modifiers inside `#` or `--` comments MUST never be mutated.
//!
//! - **`[Q8]` Backwards compatibility**:
//!   - Existing `.sqlm` semantics across `examples/db/*.sqlm`,
//!     `domains/sql_migration/examples/*.sqlm`, and `xiryu guard postgres|mysql` remain 100%
//!     unchanged (`VERIFIED`=0, `VIOLATION`=1, `VACUOUS`=3, `REJECTED`=4, error=2).
//!
//! ## Phase C Host Wiring Table (Reference for Integration Phase)
//!
//! | Host site | Trigger / Hook | Wiring action | Contract / Ordering |
//! | --- | --- | --- | --- |
//! | `src/verified_domain_registry.rs` (`default_verified_domain_registry`) | Registry bootstrap | Register `Box::new(SqlMigrationDomain::new())` | Registered once with canonical name `"sql_migration"` and extension `".sqlm"` |
//! | `src/cli/mod.rs` (`cmd_check`, `cmd_prove`, `cmd_diff`, etc.) | `--domain sql_migration` or `*.sqlm` | Confirm `resolve_verified_domain` precedes `is_python_domain_dir` | All 8 commands run Tier 2 direct 2-path DRAT TV; `prove --domain sql_migration` exits 2 without invoking `xiryu-tt` |
//! | `src/cli/tools.rs` (`unknown_domain_err`) | Unknown domain without checkout | Update hint message | `sql_migration` is built-in native; Python DSFL hint refers to `approval_flow` / custom DSFLs |
//! | `README.md` & `README.ja.md` (`<!-- cli-coverage:begin -->`) | CLI coverage docs & examples | Move `sql_migration` rows to native; keep `approval_flow` / `domain check <Python DSFL>` delegated | Verify with `tests/test_cli_coverage.py` |
//! | `skills/xiryu/SKILL.md` & `skills/xiryu/references/` | Skill & assurance documentation | Document native Tier 2 `sql_migration`, `native_domain+tv(+explore)`, residual correlated-misreading risk, and `prove` exit 2 | Run documented examples + `tests/test_skill_contract.py` |

use crate::verified_domain_spec::VerifiedDomain;

/// Canonical Tier 2 domain name for `.sqlm` SQL migration verification (`[Q1]`).
pub const SQL_MIGRATION_DOMAIN_NAME: &str = "sql_migration";
/// Registered source file extension for SQL migration specs (`[Q1]`).
pub const SQL_MIGRATION_EXTENSIONS: &[&str] = &[".sqlm"];
/// Human-readable domain description shown in registry listings (`[Q1]`).
pub const SQL_MIGRATION_DESCRIPTION: &str =
    "Bounded zero-downtime SQL schema migration verification (PostgreSQL / MySQL)";

/// Canonical policy names matching `sql_migration::translator::ALL_POLICIES`.
pub const SQL_MIGRATION_POLICIES: &[&str] = &[
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
];

/// Contract trait marking a `sql_migration` Tier 2 [`VerifiedDomain`] adapter whose
/// `lower_to_decl` (Path A) and `build_reference_semantics` (Path B) stay strictly isolated.
pub trait SqlMigrationDomainAdapter: VerifiedDomain {}

pub mod conformance {
    use std::collections::BTreeMap;
    use std::path::Path;

    use crate::meta_origin_spec::MetaRole;
    use crate::solver::SolverConfig;
    use crate::tv::{BSemantics, TvScope};
    use crate::verified_domain_spec::{
        LoweredDomainBundle, VerifiedDomain, VerifiedDomainCommand, VerifiedDomainEngine,
        VerifiedDomainError, VerifiedDomainRegistry,
    };
    use crate::verify::verify_spec;

    use super::{
        SqlMigrationDomainAdapter, SQL_MIGRATION_DESCRIPTION, SQL_MIGRATION_DOMAIN_NAME,
        SQL_MIGRATION_EXTENSIONS,
    };

    const SAMPLE_EMPTY_SQLM: &str = "\
dialect postgres
table t {
  col id pk
}
";

    const SAMPLE_BAD_PG_LOCK_NONE: &str = "\
dialect postgres
table t {
  col id pk
  col x nullable
}
migration {
  set_not_null t.x lock_none
}
";

    const SAMPLE_BAD_MY_CONCURRENTLY: &str = "\
dialect mysql
table t {
  col id pk
  col x nullable
}
migration {
  create_index t.x concurrently
}
";

    const SAMPLE_MUTANT_PG: &str = "\
dialect postgres
table users {
  col id pk
  col email not_null
  col bio nullable
}
assume col_exists(users.id)
migration {
  create_index users.email unique concurrently
  backfill users.bio
  add_check_not_null users.bio not_valid
  validate_check users.bio
  set_not_null users.bio
}
check read_write_safety, backfill_safety, zero_downtime_lock
";

    const SAMPLE_MUTANT_MY: &str = "\
dialect mysql
table accounts {
  col id pk
  col code nullable
}
release v1 {
  reads: [accounts.id]
  writes: [accounts.id, accounts.code]
}
migration {
  backfill accounts.code
  set_not_null accounts.code lock_none
  create_index accounts.code unique lock_none
}
check read_write_safety, backfill_safety, zero_downtime_lock
";

    const SAMPLE_REORDER_A: &str = "\
dialect postgres
table users {
  col id pk
  col email not_null unique
}
table orders {
  col id pk
  col user_id nullable
  fk user_id -> users.id on_delete restrict
}
release v1 {
  reads: [users.id, orders.id]
  writes: [users.id, orders.id]
}
";

    const SAMPLE_REORDER_B: &str = "\
dialect postgres
table orders {
  col user_id nullable
  col id pk
  fk user_id -> users.id on_delete restrict
}
table users {
  col email not_null unique
  col id pk
}
release v1 {
  reads: [orders.id, users.id]
  writes: [orders.id, users.id]
}
";

    const SAMPLE_COMMENT_FLAG: &str = "\
dialect postgres
table users {
  col id pk
  col email not_null
}
# not_valid concurrently lock_none allow_rollback
-- not_valid concurrently lock_none allow_rollback
migration {
  create_index users.email unique
}
check zero_downtime_lock
";

    struct DropForbidFaultAdapter<'a, D: ?Sized>(&'a D);

    impl<D: SqlMigrationDomainAdapter + ?Sized> VerifiedDomain for DropForbidFaultAdapter<'_, D> {
        fn name(&self) -> &'static str {
            self.0.name()
        }

        fn description(&self) -> &'static str {
            self.0.description()
        }

        fn extensions(&self) -> &'static [&'static str] {
            self.0.extensions()
        }

        fn supports_command(&self, cmd: VerifiedDomainCommand) -> bool {
            self.0.supports_command(cmd)
        }

        fn lower_to_decl(
            &self,
            source: &str,
            source_name: &str,
        ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
            let mut bundle = self.0.lower_to_decl(source, source_name)?;
            // Fault injection: drop the last forbid property on Path A only.
            assert!(
                bundle.decl.forbids.pop().is_some(),
                "fault injection requires at least one forbid in Path A"
            );
            Ok(bundle)
        }

        fn build_reference_semantics(
            &self,
            source: &str,
            source_name: &str,
        ) -> Result<BSemantics, VerifiedDomainError> {
            self.0.build_reference_semantics(source, source_name)
        }
    }

    struct AcceptBadInPathAFaultAdapter<'a, D: ?Sized>(&'a D);

    impl<D: SqlMigrationDomainAdapter + ?Sized> VerifiedDomain
        for AcceptBadInPathAFaultAdapter<'_, D>
    {
        fn name(&self) -> &'static str {
            self.0.name()
        }

        fn description(&self) -> &'static str {
            self.0.description()
        }

        fn extensions(&self) -> &'static [&'static str] {
            self.0.extensions()
        }

        fn lower_to_decl(
            &self,
            _source: &str,
            source_name: &str,
        ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
            // Fault injection: Path A accepts a clean spec while Path B receives the invalid source.
            self.0.lower_to_decl(SAMPLE_EMPTY_SQLM, source_name)
        }

        fn build_reference_semantics(
            &self,
            source: &str,
            source_name: &str,
        ) -> Result<BSemantics, VerifiedDomainError> {
            self.0.build_reference_semantics(source, source_name)
        }
    }

    fn read_repo_file(repo_root: &Path, rel: &str) -> String {
        let p = repo_root.join(rel);
        std::fs::read_to_string(&p)
            .unwrap_or_else(|e| panic!("failed to read fixture {}: {e}", p.display()))
    }

    /// Oracle: `[Q1]` metadata matches frozen constants, all 8 Tier 2 commands are supported,
    /// `prove` is rejected, and registry lookup resolves `"sql_migration"` and `.sqlm`
    /// case-insensitively.
    pub fn contract_metadata_and_registration<D, R>(domain: D, reg: &mut R)
    where
        D: SqlMigrationDomainAdapter + 'static,
        R: VerifiedDomainRegistry,
    {
        assert_eq!(domain.name(), SQL_MIGRATION_DOMAIN_NAME);
        assert_eq!(domain.description(), SQL_MIGRATION_DESCRIPTION);
        assert_eq!(domain.extensions(), SQL_MIGRATION_EXTENSIONS);
        for &cmd in VerifiedDomainCommand::ALL_SUPPORTED {
            assert!(
                domain.supports_command(cmd),
                "sql_migration must support `{}`",
                cmd.as_str()
            );
        }
        assert!(!domain.supports_command(VerifiedDomainCommand::Prove));

        reg.register(Box::new(domain))
            .expect("register sql_migration");
        assert_eq!(
            reg.lookup_by_name(SQL_MIGRATION_DOMAIN_NAME)
                .map(|d| d.name()),
            Some(SQL_MIGRATION_DOMAIN_NAME)
        );
        assert_eq!(
            reg.lookup_by_extension("db/migrations/001_INIT.SQLM")
                .map(|d| d.name()),
            Some(SQL_MIGRATION_DOMAIN_NAME)
        );
    }

    /// Oracle: `[Q2]`/`[Q4]`/`[Q5]`/`[Q6]` direct 1-step DRAT TV passes on non-rollback safe,
    /// unsafe, MySQL online DDL, and empty `.sqlm` specs; `annotated_dsl` contains `#: src:`,
    /// `#: x.meta.role:`, `#: x.meta.group:` without Tier 1 `x.frontend.origin:`.
    pub fn contract_direct_tv_passes_on_non_rollback_specs<D, E>(
        domain: &D,
        engine: &E,
        cfg: &SolverConfig,
        repo_root: &Path,
    ) where
        D: SqlMigrationDomainAdapter,
        E: VerifiedDomainEngine,
    {
        let fixtures = [
            ("examples/db/expand_contract_safe.sqlm", "VERIFIED", 0u8),
            ("examples/db/postgres_lock_unsafe.sqlm", "VIOLATION", 1u8),
            ("examples/db/mysql_online_ddl_safe.sqlm", "VERIFIED", 0u8),
            (
                "domains/sql_migration/examples/vacuous_contradictory_assume.sqlm",
                "VACUOUS",
                3u8,
            ),
        ];
        for (rel, expected_status, expected_exit) in fixtures {
            let src = read_repo_file(repo_root, rel);
            let validated = engine
                .compile_and_validate_domain(
                    domain,
                    &src,
                    rel,
                    TvScope::IncludeTransitions,
                    cfg,
                )
                .unwrap_or_else(|e| panic!("{rel}: direct 1-step DRAT TV failed: {e}"));
            assert_eq!(validated.domain_name, SQL_MIGRATION_DOMAIN_NAME);
            assert_eq!(validated.tv_status, "PASS");
            assert!(validated.tv_obligations > 0, "{rel}: expected >0 TV obligations");

            // Tier 2 purity: zero x.frontend.origin claims anywhere.
            assert!(
                validated
                    .bundle
                    .origin_entries
                    .iter()
                    .all(|e| e.frontend_origin.is_none()),
                "{rel}: Tier 2 bundle must keep frontend_origin == None"
            );
            if let Some(dsl) = validated.bundle.annotated_dsl.as_deref() {
                assert!(
                    !dsl.contains("x.frontend.origin:"),
                    "{rel}: Tier 2 annotated_dsl must not claim x.frontend.origin"
                );
                assert!(dsl.contains("#: src:"), "{rel}: missing #: src: metadata");
                assert!(
                    dsl.contains("#: x.meta.role:"),
                    "{rel}: missing #: x.meta.role: metadata"
                );
                assert!(
                    dsl.contains("#: x.meta.group:"),
                    "{rel}: missing #: x.meta.group: metadata"
                );
            } else {
                panic!("{rel}: expected annotated_dsl metadata on LoweredDomainBundle");
            }

            let v_out = verify_spec(cfg, &validated.spec)
                .unwrap_or_else(|e| panic!("{rel}: verify_spec failed: {e:?}"));
            assert_eq!(v_out.status, expected_status, "{rel}: verdict mismatch");
            let actual_exit: u8 = match v_out.status {
                "VERIFIED" => 0,
                "VIOLATION" => 1,
                "INCONCLUSIVE" | "VACUOUS" => 3,
                "REJECTED" => 4,
                _ => 2,
            };
            assert_eq!(actual_exit, expected_exit, "{rel}: exit code mismatch");
        }

        // Empty migration spec emits `trans false` and passes direct DRAT TV (`[Q5]`).
        let empty_val = engine
            .compile_and_validate_domain(
                domain,
                SAMPLE_EMPTY_SQLM,
                "empty.sqlm",
                TvScope::IncludeTransitions,
                cfg,
            )
            .expect("empty migration must pass direct DRAT TV");
        assert!(empty_val.xry_text.contains("trans false"));
        assert!(empty_val.sem.transitions.is_empty());
        assert_eq!(empty_val.tv_status, "PASS");
    }

    /// Oracle: `[Q2]` rollback `.sqlm` specs (`allow_rollback` with `prev_rel` enum values
    /// `rel_none | rel_<r>...`) must pass direct Path A/B 1-step DRAT TV and match repository
    /// verdicts (`rollback_expand_only_safe.sqlm` -> `VERIFIED`,
    /// `rollback_after_drop_unsafe.sqlm` -> `VIOLATION`).
    ///
    /// Note: requires resolving `[Q2-BLOCKER]` in `xiryu-decl-xry/src/lib.rs` (`BoolExpr::EnumEq`
    /// respecting `VarDecl::xry_values` instead of hardcoding `ev_`).
    pub fn contract_direct_tv_passes_on_rollback_specs<D, E>(
        domain: &D,
        engine: &E,
        cfg: &SolverConfig,
        repo_root: &Path,
    ) where
        D: SqlMigrationDomainAdapter,
        E: VerifiedDomainEngine,
    {
        for (rel, expected_status) in [
            ("examples/db/rollback_expand_only_safe.sqlm", "VERIFIED"),
            ("examples/db/rollback_after_drop_unsafe.sqlm", "VIOLATION"),
        ] {
            let src = read_repo_file(repo_root, rel);
            let validated = engine
                .compile_and_validate_domain(
                    domain,
                    &src,
                    rel,
                    TvScope::IncludeTransitions,
                    cfg,
                )
                .unwrap_or_else(|e| panic!("{rel}: rollback direct DRAT TV failed: {e}"));
            assert_eq!(validated.tv_status, "PASS");
            assert!(validated.xry_text.contains("enum prev_rel = rel_none"));

            let prev_rel_meta = validated
                .bundle
                .domain_names
                .vars
                .iter()
                .find(|v| v.xry_name == "prev_rel")
                .expect("prev_rel display metadata");
            assert_eq!(prev_rel_meta.display_name, "migration.prev_release");
            assert!(prev_rel_meta
                .value_labels
                .contains(&("rel_none".to_string(), "none".to_string())));

            let v_out = verify_spec(cfg, &validated.spec)
                .unwrap_or_else(|e| panic!("{rel}: verify_spec failed: {e:?}"));
            assert_eq!(v_out.status, expected_status, "{rel}: verdict mismatch");
        }
    }

    /// Oracle: `[Q2]`/`[Q3]` fault-injected Path A dropping a `forbid` property while Path B
    /// keeps the full semantics MUST fail closed with `VerifiedDomainError::DomainMismatch`
    /// (exit 2, Display starting with `"DOMAIN MISMATCH:"`).
    pub fn contract_fault_injected_path_a_mismatch_fails_closed<D, E>(
        domain: &D,
        engine: &E,
        cfg: &SolverConfig,
        repo_root: &Path,
    ) where
        D: SqlMigrationDomainAdapter,
        E: VerifiedDomainEngine,
    {
        let src = read_repo_file(repo_root, "examples/db/postgres_lock_unsafe.sqlm");
        let faulty = DropForbidFaultAdapter(domain);
        let err = engine
            .compile_and_validate_domain(
                &faulty,
                &src,
                "faulty_lock.sqlm",
                TvScope::IncludeTransitions,
                cfg,
            )
            .expect_err("fault-injected Path A mismatch must fail closed");
        assert!(
            matches!(err, VerifiedDomainError::DomainMismatch { .. }),
            "expected DomainMismatch, got {err:?}"
        );
        assert_eq!(err.exit_code(), 2);
        assert!(err.to_string().starts_with("DOMAIN MISMATCH:"));
    }

    /// Oracle: `[Q3]` cross-dialect invalid flags fail closed in both Path A and Path B with
    /// exit 2, and when Path B rejects a source that Path A accepted, the engine fails closed
    /// with `DomainMismatch` (exit 2).
    pub fn contract_cross_dialect_errors_and_path_b_rejection_fail_closed<D, E>(
        domain: &D,
        engine: &E,
        cfg: &SolverConfig,
    ) where
        D: SqlMigrationDomainAdapter,
        E: VerifiedDomainEngine,
    {
        for (name, bad_src) in [
            ("pg_lock_none.sqlm", SAMPLE_BAD_PG_LOCK_NONE),
            ("my_concurrently.sqlm", SAMPLE_BAD_MY_CONCURRENTLY),
        ] {
            let a_err = domain
                .lower_to_decl(bad_src, name)
                .expect_err("Path A must reject cross-dialect flag");
            assert_eq!(a_err.exit_code(), 2);
            let b_err = domain
                .build_reference_semantics(bad_src, name)
                .expect_err("Path B must reject cross-dialect flag");
            assert_eq!(b_err.exit_code(), 2);
        }

        let faulty = AcceptBadInPathAFaultAdapter(domain);
        let err = engine
            .compile_and_validate_domain(
                &faulty,
                SAMPLE_BAD_PG_LOCK_NONE,
                "path_b_reject.sqlm",
                TvScope::IncludeTransitions,
                cfg,
            )
            .expect_err("Path B rejection after Path A acceptance must fail closed");
        assert!(matches!(err, VerifiedDomainError::DomainMismatch { .. }));
        assert_eq!(err.exit_code(), 2);
        assert!(err.to_string().starts_with("DOMAIN MISMATCH:"));
    }

    /// Oracle: `[Q2]`/`[Q4]` display names for columns, releases, and foreign keys are stable
    /// and independent of table/column declaration order; `meta_groups` distinguishes `User`
    /// migration steps from `Synthetic` application traffic actions.
    pub fn contract_display_names_are_order_independent_and_role_classified<D>(domain: &D)
    where
        D: SqlMigrationDomainAdapter,
    {
        let a = domain
            .lower_to_decl(SAMPLE_REORDER_A, "reorder_a.sqlm")
            .expect("lower reorder_a");
        let b = domain
            .lower_to_decl(SAMPLE_REORDER_B, "reorder_b.sqlm")
            .expect("lower reorder_b");

        let collect_var_display = |bundle: &LoweredDomainBundle| -> Vec<String> {
            let mut names: Vec<String> = bundle
                .domain_names
                .vars
                .iter()
                .map(|v| v.display_name.clone())
                .collect();
            names.sort();
            names
        };
        assert_eq!(collect_var_display(&a), collect_var_display(&b));

        let var_displays = collect_var_display(&a);
        assert!(var_displays.contains(&"users.email.unique".to_string()));
        assert!(var_displays.contains(&"release.v1.active".to_string()));
        assert!(var_displays.contains(&"fk.orders.user_id->users.id(restrict).active".to_string()));

        // Action metadata separates synthetic app traffic from user migration steps.
        let role_by_group: BTreeMap<&str, MetaRole> = a
            .meta_groups
            .iter()
            .map(|g| (g.group_id.as_str(), g.role))
            .collect();
        assert_eq!(role_by_group.get("release:v1:read"), Some(&MetaRole::Synthetic));
        assert_eq!(role_by_group.get("release:v1:write"), Some(&MetaRole::Synthetic));

        let pg_bundle = domain
            .lower_to_decl(SAMPLE_MUTANT_PG, "mig_roles.sqlm")
            .expect("lower mig_roles");
        assert!(pg_bundle
            .meta_groups
            .iter()
            .any(|g| g.role == MetaRole::User && g.group_id.starts_with("mig:")));

        // Verify raw forbid count matches explicit `check` directive (3 policies).
        assert_eq!(pg_bundle.decl.forbids.len(), 3);
        // Verify assumes lowered cleanly.
        assert_eq!(pg_bundle.decl.assumes.len(), 1);
        // Verify actions keep empty `modified` / `sym_writes` so `emit_xry_checked` matches `translator.rs` framing.
        assert!(pg_bundle
            .decl
            .actions
            .iter()
            .all(|act| act.modified.is_empty() && act.sym_writes.is_empty()));
    }

    /// Oracle: `[Q7]` `domain_mutants` emits `not_valid`, `concurrently`, `lock_none`,
    /// `allow_rollback` (User disable / Synthetic enable), and `assume` drop mutants with
    /// `#421`-aligned `role`/`group`/`src`; ignores flags inside comments; every mutant
    /// re-validates through Path A + Path B + 1-step DRAT TV.
    pub fn contract_domain_mutants_cover_flags_rollback_and_assume<D, E>(
        domain: &D,
        engine: &E,
        cfg: &SolverConfig,
        repo_root: &Path,
    ) where
        D: SqlMigrationDomainAdapter,
        E: VerifiedDomainEngine,
    {
        let pg_muts = domain
            .domain_mutants(SAMPLE_MUTANT_PG, "mut_pg.sqlm")
            .expect("pg mutants");
        let pg_ids: Vec<&str> = pg_muts.iter().map(|m| m.id.as_str()).collect();
        assert!(
            pg_ids.iter().any(|id| id.contains("concurrently")),
            "missing concurrently mutant: {pg_ids:?}"
        );
        assert!(
            pg_ids.iter().any(|id| id.contains("not_valid")),
            "missing not_valid mutant: {pg_ids:?}"
        );
        assert!(
            pg_ids.iter().any(|id| id.contains("assume")),
            "missing assume drop mutant: {pg_ids:?}"
        );
        for m in &pg_muts {
            assert_eq!(m.role, MetaRole::User);
            assert!(m.group.is_some());
            assert!(!m.src.is_empty());
            let validated = engine
                .compile_and_validate_domain(
                    domain,
                    &m.mutated_source,
                    &format!("mutant:{}.sqlm", m.id),
                    TvScope::IncludeTransitions,
                    cfg,
                )
                .unwrap_or_else(|e| panic!("pg mutant {} failed TV: {e}", m.id));
            assert_eq!(validated.tv_status, "PASS");
        }

        let my_muts = domain
            .domain_mutants(SAMPLE_MUTANT_MY, "mut_my.sqlm")
            .expect("my mutants");
        assert!(my_muts
            .iter()
            .any(|m| m.id.contains("lock_none") && m.role == MetaRole::User));
        assert!(my_muts
            .iter()
            .any(|m| m.id.contains("enable_allow_rollback") && m.role == MetaRole::Synthetic));
        for m in &my_muts {
            let validated = engine
                .compile_and_validate_domain(
                    domain,
                    &m.mutated_source,
                    &format!("mutant:{}.sqlm", m.id),
                    TvScope::IncludeTransitions,
                    cfg,
                )
                .unwrap_or_else(|e| panic!("my mutant {} failed TV: {e}", m.id));
            assert_eq!(validated.tv_status, "PASS");
        }

        let rb_src = read_repo_file(repo_root, "examples/db/rollback_expand_only_safe.sqlm");
        let rb_muts = domain
            .domain_mutants(&rb_src, "rb.sqlm")
            .expect("rollback mutants");
        assert!(rb_muts
            .iter()
            .any(|m| m.id.contains("disable_allow_rollback") && m.role == MetaRole::User));

        // Comments must never trigger flag-drop mutants.
        let comment_muts = domain
            .domain_mutants(SAMPLE_COMMENT_FLAG, "comments.sqlm")
            .expect("comment mutants");
        assert!(
            comment_muts.is_empty(),
            "comments must not generate mutants: {comment_muts:?}"
        );

        // Invalid `.sqlm` fails closed.
        let bad_err = domain
            .domain_mutants(SAMPLE_BAD_PG_LOCK_NONE, "bad.sqlm")
            .expect_err("invalid source must fail closed in domain_mutants");
        assert_eq!(bad_err.exit_code(), 2);
    }

    /// Oracle: `[Q1]` `prove --domain sql_migration` is unconditionally rejected with exit 2
    /// without parsing the source or invoking `xiryu-tt`.
    pub fn contract_prove_rejected_exit_2<D, R, E>(
        domain: D,
        reg: &mut R,
        engine: &E,
        cfg: &SolverConfig,
    ) where
        D: SqlMigrationDomainAdapter + 'static,
        R: VerifiedDomainRegistry,
        E: VerifiedDomainEngine,
    {
        reg.register(Box::new(domain))
            .expect("register sql_migration");
        let err = engine
            .load_for_command(
                reg,
                VerifiedDomainCommand::Prove,
                SQL_MIGRATION_DOMAIN_NAME,
                "NOT VALID SQLM AT ALL",
                "ignored.sqlm",
                cfg,
            )
            .expect_err("prove --domain sql_migration must be rejected");
        assert!(matches!(
            err,
            VerifiedDomainError::UnsupportedCommand {
                command: VerifiedDomainCommand::Prove,
                ..
            }
        ));
        assert_eq!(err.exit_code(), 2);
    }
}
