//! Native Rust `sql_migration` (`.sqlm`) verification engine.
//!
//! Two strictly isolated lowering paths (no shared AST, IR, parser, or helpers):
//! - `translator` (Path A): `.sqlm` -> `.xry` text -> `xry_parser::parse_xry_spec`
//! - `reference`  (Path B): independent char-by-char `.sqlm` parser -> `tv::BSemantics`
//!
//! Every check runs 1-step DRAT translation validation (`tv::validate_translation`)
//! before DRAT-certified bounded model checking (`verify::verify_spec`) via
//! `xiryu-kernel` + `cadical`.

pub mod reference;
pub mod translator;

use crate::cnf::Val;
use crate::solver::{SolveError, SolverConfig};
use crate::tv::{validate_translation, TvOutput};
use crate::verify::{verify_spec, SolverEvidenceStats};
use crate::xry_parser::parse_xry_spec;

/// Structured result of verifying one `.sqlm` spec natively.
#[derive(Debug, Clone)]
pub struct SqlVerifyResult {
    pub status: &'static str,
    pub detail: String,
    pub mode: &'static str,
    pub phase: String,
    pub horizon: usize,
    pub tv_status: &'static str,
    pub tv_obligations: usize,
    pub tv_seconds: f64,
    pub solver_stats: SolverEvidenceStats,
    pub translator_trace: Option<Vec<Vec<(String, Val)>>>,
}

impl SqlVerifyResult {
    pub fn exit_code(&self) -> u8 {
        match self.status {
            "VERIFIED" => 0,
            "VIOLATION" => 1,
            "INCONCLUSIVE" | "VACUOUS" => 3,
            "REJECTED" => 4,
            _ => 2,
        }
    }
}

fn tv_failure_result(source_name: &str, tv_out: &TvOutput, horizon: usize) -> SqlVerifyResult {
    let status = if tv_out.status == "FAIL" {
        "DOMAIN MISMATCH"
    } else {
        "ERROR"
    };
    let detail = if tv_out.status == "FAIL" {
        format!(
            "1-step translation validation failed on {source_name} (sql_migration, {} obligations checked): {}",
            tv_out.obligations_checked(),
            tv_out.reason
        )
    } else {
        format!(
            "1-step translation validation did not complete on {source_name} (sql_migration, {} obligations checked): {}",
            tv_out.obligations_checked(),
            tv_out.reason
        )
    };
    SqlVerifyResult {
        status,
        detail,
        mode: "bmc",
        phase: "tv".to_string(),
        horizon,
        tv_status: tv_out.status,
        tv_obligations: tv_out.obligations_checked(),
        tv_seconds: tv_out.seconds(),
        solver_stats: SolverEvidenceStats::default(),
        translator_trace: None,
    }
}

fn err_result(status: &'static str, phase: &str, detail: String, horizon: usize) -> SqlVerifyResult {
    SqlVerifyResult {
        status,
        detail,
        mode: "bmc",
        phase: phase.to_string(),
        horizon,
        tv_status: "NOT_RUN",
        tv_obligations: 0,
        tv_seconds: 0.0,
        solver_stats: SolverEvidenceStats::default(),
        translator_trace: None,
    }
}

/// Verify a `.sqlm` specification using Path A + Path B + 1-step DRAT TV + DRAT-certified BMC.
///
/// Fails closed on any translation, parse, TV, or solver error.
pub fn verify_sqlm(cfg: &SolverConfig, sqlm_text: &str, source_name: &str) -> SqlVerifyResult {
    if crate::solver::is_interrupted() {
        return err_result("ERROR", "cancelled", "verification cancelled".into(), 0);
    }

    // Path A: .sqlm -> .xry IR -> parsed Spec
    let xry_text = match translator::translate(sqlm_text) {
        Ok(x) => x,
        Err(e) => return err_result("SPEC ERROR", "translate", e, 0),
    };
    let spec = match parse_xry_spec(&xry_text) {
        Ok(s) => s,
        Err(e) => return err_result("SPEC ERROR", "parse_xry", e, 0),
    };
    let horizon = spec.steps;

    // Path B: independent char-by-char .sqlm -> BSemantics
    let sem = match reference::semantics(sqlm_text) {
        Ok(s) => s,
        Err(e) => {
            return err_result(
                "DOMAIN MISMATCH",
                "reference",
                format!("independent sql_migration parser rejected {source_name}: {e}"),
                horizon,
            )
        }
    };

    // 1-step DRAT translation validation (xiryu-kernel + cadical)
    let tv_out = match validate_translation(cfg, &sem, &spec) {
        Ok(t) => t,
        Err(SolveError::Solver(m) | SolveError::Tool(m)) => {
            return err_result("ERROR", "tv", m, horizon)
        }
    };
    if tv_out.status != "PASS" {
        return tv_failure_result(source_name, &tv_out, horizon);
    }

    // DRAT-certified BMC verification
    let v_out = match verify_spec(cfg, &spec) {
        Ok(v) => v,
        Err(SolveError::Solver(m) | SolveError::Tool(m)) => {
            return err_result("ERROR", "verify", m, horizon)
        }
    };

    let translator_trace = v_out.trace.map(|steps| {
        steps
            .into_iter()
            .map(|row| {
                spec.decls
                    .iter()
                    .zip(row)
                    .map(|(d, v)| (d.name.clone(), v))
                    .collect()
            })
            .collect()
    });

    let tv_obligations = tv_out.obligations_checked();
    let tv_note = format!("1-step translation validated ({tv_obligations} obligations kernel-checked)");
    let detail = if v_out.detail.is_empty() {
        tv_note
    } else {
        format!("{}; {tv_note}", v_out.detail)
    };

    SqlVerifyResult {
        status: v_out.status,
        detail,
        mode: v_out.mode,
        phase: v_out.phase,
        horizon,
        tv_status: tv_out.status,
        tv_obligations,
        tv_seconds: tv_out.seconds(),
        solver_stats: v_out.solver_stats,
        translator_trace,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tv::check_correspondence;

    const SAMPLE_SAFE: &str = r#"
dialect postgres
table users {
    col id pk
    col email not_null unique
}
release v1 {
    reads: [users.id, users.email]
    writes: [users.id, users.email]
}
release v2 {
    reads: [users.id, users.email, users.bio]
    writes: [users.id, users.email, users.bio]
}
migration {
    add_column users.bio nullable
    rolling_deploy v1 -> v2 (pods: 3, min_ready: 2)
    backfill users.bio
    add_check_not_null users.bio not_valid
    validate_check users.bio
    set_not_null users.bio
}
check read_write_safety, backfill_safety, zero_downtime_lock
"#;

    const SAMPLE_UNSAFE_LOCK: &str = r#"
dialect postgres
table users {
    col id pk
    col email not_null
}
migration {
    create_index users.email
}
check zero_downtime_lock
"#;

    #[test]
    fn path_a_and_b_correspond_on_safe_and_unsafe_specs() {
        for src in [SAMPLE_SAFE, SAMPLE_UNSAFE_LOCK] {
            let xry = translator::translate(src).expect("path A translate");
            let spec = parse_xry_spec(&xry).expect("parse xry");
            let sem = reference::semantics(src).expect("path B semantics");
            assert!(
                check_correspondence(&sem, &spec).is_none(),
                "correspondence failed:\n{xry}"
            );
        }
    }

    #[test]
    fn reject_cross_dialect_flags_in_both_paths() {
        let bad_pg = r#"
dialect postgres
table t {
    col id pk
    col x nullable
}
migration {
    set_not_null t.x lock_none
}
"#;
        assert!(translator::translate(bad_pg).is_err());
        assert!(reference::semantics(bad_pg).is_err());

        let bad_my = r#"
dialect mysql
table t {
    col id pk
    col x nullable
}
migration {
    create_index t.x concurrently
}
"#;
        assert!(translator::translate(bad_my).is_err());
        assert!(reference::semantics(bad_my).is_err());
    }

    #[test]
    fn empty_migration_emits_trans_false_and_corresponds() {
        let empty = r#"
dialect postgres
table t {
    col id pk
}
"#;
        let xry = translator::translate(empty).expect("translate");
        assert!(xry.contains("trans false"), "{xry}");
        let spec = parse_xry_spec(&xry).expect("parse xry");
        let sem = reference::semantics(empty).expect("semantics");
        assert!(sem.transitions.is_empty());
        assert!(check_correspondence(&sem, &spec).is_none());
    }
}
