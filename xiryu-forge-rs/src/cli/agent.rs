//! Agent-oriented `check` output contract (Issue #26), byte-identical to
//! `xiryu-forge/agent_output.py`: diff-compressed counterexample traces (Step 0 full, later
//! steps only changed variables; `--full-trace` restores full states) and the mandatory
//! one-line scope contract `[xiryu] Scope: <scope>; unmodeled: <unmodeled>`.

use crate::cnf::{Spec, Val};

pub const DIFF_LEGEND: &str = "[diff: Step 0 is the full state, later steps list only changed variables, !v = v became false; --full-trace for full states]";
pub const NO_CHANGE: &str = "(no change)";
const NOT_DECLARED: &str = "anything not declared in the spec";

fn full_body(spec: &Spec, row: &[Val]) -> String {
    let mut shown = Vec::new();
    for (decl, val) in spec.decls.iter().zip(row.iter()) {
        match val {
            Val::Bool(true) => shown.push(decl.name.clone()),
            Val::Bool(false) => {}
            Val::Int(n) => shown.push(format!("{}=={n}", decl.name)),
            Val::Enum(s) => shown.push(format!("{}=={s}", decl.name)),
        }
    }
    if shown.is_empty() {
        "(none)".to_string()
    } else {
        shown.join(", ")
    }
}

fn diff_body(spec: &Spec, prev: &[Val], row: &[Val]) -> String {
    let mut shown = Vec::new();
    for ((decl, old), val) in spec.decls.iter().zip(prev.iter()).zip(row.iter()) {
        if old == val {
            continue;
        }
        match val {
            Val::Bool(true) => shown.push(decl.name.clone()),
            Val::Bool(false) => shown.push(format!("!{}", decl.name)),
            Val::Int(n) => shown.push(format!("{}=={n}", decl.name)),
            Val::Enum(s) => shown.push(format!("{}=={s}", decl.name)),
        }
    }
    if shown.is_empty() {
        NO_CHANGE.to_string()
    } else {
        shown.join(", ")
    }
}

/// Render a core `.xry` trace: diff form unless `full` or the trace has a single state.
pub fn format_trace(
    spec: &Spec,
    trace: &[Vec<Val>],
    loop_start: Option<usize>,
    title: &str,
    full: bool,
) -> String {
    let diff = !full && trace.len() >= 2;
    let mut lines = vec![if diff {
        format!("{title} {DIFF_LEGEND}")
    } else {
        title.to_string()
    }];
    for (t, row) in trace.iter().enumerate() {
        let body = if t == 0 || !diff {
            full_body(spec, row)
        } else {
            diff_body(spec, &trace[t - 1], row)
        };
        let prefix = if loop_start == Some(t) {
            "  [LOOP START] "
        } else {
            "               "
        };
        lines.push(format!("{prefix}Step {t}: {body}"));
    }
    if let Some(ls) = loop_start {
        if !trace.is_empty() {
            let last = trace.len() - 1;
            let end_loop = last.saturating_sub(1);
            lines.push(format!(
                "  ---> Step {last} equals Step {ls}: Steps {ls}..{end_loop} repeat forever (Liveness violated)"
            ));
        }
    }
    lines.join("\n")
}

/// (scope, unmodeled) for one core `check` verdict; mirrors `agent_output.scope_contract`.
pub fn scope_contract(
    status: &str,
    mode: &str,
    steps: usize,
    phase: &str,
    trace_len: Option<usize>,
) -> (String, String) {
    let n = steps;
    match status {
        "VERIFIED" => match mode {
            "bmc" => (
                format!("bounded: runs of <= {n} steps from init (BMC, kernel-certified), not a proof beyond {n} steps"),
                format!("runs longer than {n} steps, {NOT_DECLARED}"),
            ),
            "induction" => (
                format!("unbounded: every reachable state (k-induction, k={}, kernel-certified)", n + 1),
                format!("{NOT_DECLARED}, rule/assume are assumed, not checked"),
            ),
            "ltl" => (
                format!("bounded: fair lassos of exactly {n} steps (bounded LTL, kernel-certified), not a proof for longer lassos"),
                format!("lassos longer than {n} steps, finite (deadlocking) runs, {NOT_DECLARED}"),
            ),
            "ltl_complete" => (
                format!("unbounded: every fair run (complete LTL, completeness bound {n}, kernel-certified)"),
                format!("finite (deadlocking) runs, {NOT_DECLARED}, rule/assume/fairness are assumed, not checked"),
            ),
            other => (format!("mode {other}: see Detail"), NOT_DECLARED.to_string()),
        },
        "VIOLATION" => {
            let k = match trace_len {
                Some(l) if l > 0 => (l - 1).to_string(),
                _ => "?".to_string(),
            };
            let what = if mode == "ltl" || mode == "ltl_complete" {
                format!("one fair {k}-step lasso")
            } else {
                format!("one {k}-step run from init")
            };
            (
                format!("{what} in the model (solver model checked against the CNF, not kernel-checked)"),
                format!("whether the implementation can take this run, {NOT_DECLARED}"),
            )
        }
        "INCONCLUSIVE" => {
            if phase == "ltl_completeness" {
                (
                    format!("not a proof (bounded only): no fair lasso of {n} steps (kernel-certified), completeness bound not reached"),
                    format!("fair runs needing more than {n} steps, {NOT_DECLARED}"),
                )
            } else {
                (
                    format!("not a proof (bounded only): no violation within {n} steps from init (kernel-certified), induction step failed"),
                    format!("states first reachable after {n} steps, {NOT_DECLARED}"),
                )
            }
        }
        "VACUOUS" => {
            if phase == "fair_run" {
                (
                    format!("not a proof (nothing checked): no fair infinite run of {n} steps exists"),
                    "everything: the properties were never evaluated".to_string(),
                )
            } else {
                (
                    "not a proof (nothing checked): init + rule/assume admit no initial state".to_string(),
                    "everything: the properties were never evaluated".to_string(),
                )
            }
        }
        "REJECTED" => (
            "not a proof (no conclusion): xiryu-kernel rejected a solver certificate".to_string(),
            "everything".to_string(),
        ),
        _ => ("not a proof (no verdict)".to_string(), "everything".to_string()),
    }
}

pub fn scope_line(scope: &str, unmodeled: &str) -> String {
    format!("[xiryu] Scope: {scope}; unmodeled: {unmodeled}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scope_contract_never_claims_proof_for_non_verdicts() {
        for (status, phase) in [
            ("INCONCLUSIVE", "inductive_step"),
            ("INCONCLUSIVE", "ltl_completeness"),
            ("VACUOUS", "sanity"),
            ("VACUOUS", "fair_run"),
            ("REJECTED", "bmc"),
            ("ERROR", ""),
        ] {
            let (scope, _) = scope_contract(status, "induction", 3, phase, None);
            assert!(scope.starts_with("not a proof"), "{status}/{phase}: {scope}");
        }
        let (scope, unmodeled) = scope_contract("VERIFIED", "bmc", 7, "", None);
        assert!(scope.contains("<= 7 steps") && scope.contains("not a proof beyond 7 steps"));
        assert!(unmodeled.contains("longer than 7 steps"));
    }
}
