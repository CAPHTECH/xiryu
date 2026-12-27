//! Agent-oriented `check` output contract (Issue #26), byte-identical to
//! `xiryu-forge/agent_output.py`: diff-compressed counterexample traces (Step 0 full, later
//! steps only changed variables; `--full-trace` restores full states) and the mandatory
//! one-line scope contract `[xiryu] Scope: <scope>; unmodeled: <unmodeled>`.
//! Issue #36 extends both to `check --domain` (declarative DSFLs; mirrors the domain section of
//! `agent_output.py`): diff-compressed domain-terms witnesses and the domain scope contract.

use crate::cnf::{Spec, Val};
use crate::json::Json;

use super::tools::json_scalar_py_str;

pub const DIFF_LEGEND: &str = "[diff: Step 0 is the full state, later steps list only changed variables, !v = v became false; --full-trace for full states]";
pub const NO_CHANGE: &str = "(no change)";
const NOT_DECLARED: &str = "anything not declared in the spec";

fn full_body(spec: &Spec, row: &[Val]) -> String {
    let mut shown = Vec::new();
    for (decl, val) in spec.decls.iter().zip(row.iter()) {
        // Public names (`m[alice]`) for map cells, like `VerifyResult.public_trace()`.
        let name = spec.public_name(&decl.name);
        match val {
            Val::Bool(true) => shown.push(name.to_string()),
            Val::Bool(false) => {}
            Val::Int(n) => shown.push(format!("{name}=={n}")),
            Val::Enum(s) => shown.push(format!("{name}=={s}")),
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
        let name = spec.public_name(&decl.name);
        match val {
            Val::Bool(true) => shown.push(name.to_string()),
            Val::Bool(false) => shown.push(format!("!{name}")),
            Val::Int(n) => shown.push(format!("{name}=={n}")),
            Val::Enum(s) => shown.push(format!("{name}=={s}")),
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

// ------------------------------------------------------------------ check --domain (Issue #36)
pub const DOMAIN_DIFF_LEGEND: &str =
    "[diff: Step 0 is the full state, later steps list only changed fields; --full-trace for full states]";
/// Follows the result of `check --domain` when the explicit search was over its budget.
pub const TV_ONLY: &str = " (TV-only; explicit search skipped)";
pub const WITNESS_META_KEYS: [&str; 5] = ["step", "transition", "role", "user", "loop_start"];
/// Printed as fields but describing the step (sql_migration's `action=...`): always shown in the
/// diff form and never diffed (mirrors `WITNESS_DESCRIPTOR_KEYS`).
pub(super) const WITNESS_DESCRIPTOR_KEYS: [&str; 1] = ["action"];
/// Holds the variables whose names a step uses for itself, so that both can be told apart.
pub const WITNESS_VARIABLES: &str = "variables";

/// True if a variable called `label` would be taken for a part of the step itself.
pub fn names_a_step_field(label: &str) -> bool {
    label == WITNESS_VARIABLES || WITNESS_META_KEYS.contains(&label) || WITNESS_DESCRIPTOR_KEYS.contains(&label)
}
const DOMAIN_NOT_MODELED: &str = "anything not declared in the spec or not modeled by the DSFL";
pub(super) const NATIVE_DOMAIN_SHARED_RISK: &str =
    "residual correlated-misreading risk between native domain Path A and Path B";
pub(super) const EXTERNAL_TIER2_PLUGIN_SHARED_RISK: &str =
    "correlated bugs between the external Tier 2 plugin translator/reference commands and the shared declarative parser used to parse the returned DSL text";

/// Drop the short generic native-domain correlated-misreading clause before
/// appending the full domain-specific disclosure from `apply_tier2_to_unmodeled`.
pub(super) fn strip_generic_native_domain_risk(unmodeled: &str) -> &str {
    if let Some(rest) = unmodeled.strip_suffix(NATIVE_DOMAIN_SHARED_RISK) {
        if let Some(before) = rest.strip_suffix(", ") {
            return before;
        }
    }
    unmodeled
}

/// (what backs the verdict, the shared mistake it cannot catch); mirrors `_DOMAIN_EVIDENCE`.
fn domain_evidence(assurance: &str, is_external_tier2_plugin: bool) -> Option<(&'static str, &'static str)> {
    match (assurance, is_external_tier2_plugin) {
        ("native_domain_tv_explore", true) => Some((
            "external Tier 2 plugin translator returned declarative DSL parsed to .xry and a separate command supplied BSemantics (distinct commands do not prove independent implementations); 1-step DRAT TV passed and explicit-state explore() agrees",
            EXTERNAL_TIER2_PLUGIN_SHARED_RISK,
        )),
        ("native_domain_tv", true) => Some((
            "external Tier 2 plugin translator returned declarative DSL parsed to .xry and a separate command supplied BSemantics (distinct commands do not prove independent implementations); 1-step DRAT TV passed; explicit-state explore() skipped or over budget",
            EXTERNAL_TIER2_PLUGIN_SHARED_RISK,
        )),
        ("tv+reference", _) => Some((
            "the translator's .xry passed 1-step translation validation against semantics() (DRAT-certified) and the independent reference evaluate() agrees",
            "a mistake shared by translator, semantics() and evaluate()",
        )),
        ("reference", _) => Some((
            "the independent reference evaluate() agrees (cross-check only; translation not validated)",
            "a mistake shared by translator and evaluate()",
        )),
        ("tv", _) => Some((
            "the translator's .xry passed 1-step translation validation against semantics() (DRAT-certified) only; the explicit reference evaluate() did not run to completion",
            "a mistake shared by translator and semantics()",
        )),
        ("declarative_tv_explore", _) => Some((
            "the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees",
            "a mistake in the shared declarative frontend (both sides come from one parse)",
        )),
        ("declarative_tv", _) => Some((
            "the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) only; explicit-state explore() skipped or over budget",
            "a mistake in the shared declarative frontend (both sides come from one parse)",
        )),
        ("native_domain_tv_explore", false) => Some((
            "the native domain frontend lowered directly to DeclarativeSpec/.xry and independent source-syntax BSemantics; 1-step DRAT TV passed and explicit-state explore() agrees",
            NATIVE_DOMAIN_SHARED_RISK,
        )),
        ("native_domain_tv", false) => Some((
            "the native domain frontend lowered directly to DeclarativeSpec/.xry and independent source-syntax BSemantics; 1-step DRAT TV passed; explicit-state explore() skipped or over budget",
            NATIVE_DOMAIN_SHARED_RISK,
        )),
        _ => None,
    }
}

/// (scope, unmodeled) for one `check --domain` result; mirrors `agent_output.domain_scope_contract`.
pub fn domain_scope_contract(
    status: &str,
    mode: &str,
    steps: usize,
    phase: &str,
    assurance: &str,
    trace_len: Option<usize>,
) -> (String, String) {
    domain_scope_contract_with_plugin(status, mode, steps, phase, assurance, trace_len, false)
}

/// (scope, unmodeled) for one `check --domain` or external Tier 2 plugin check result.
pub fn domain_scope_contract_with_plugin(
    status: &str,
    mode: &str,
    steps: usize,
    phase: &str,
    assurance: &str,
    trace_len: Option<usize>,
    is_external_tier2_plugin: bool,
) -> (String, String) {
    let n = steps;
    match phase {
        "reference_budget" => {
            return (
                "not a proof (no verdict): the independent reference could not confirm within its budget".to_string(),
                "everything: no verdict was reported".to_string(),
            )
        }
        "explicit_budget" => {
            return (
                "not a proof (no verdict): explicit-state search over budget under --require-reference".to_string(),
                "everything: no verdict was reported".to_string(),
            )
        }
        "bounded_ltl_beyond_bound" => {
            return (
                format!("not a proof (no verdict): no fair lasso of exactly {n} steps, but explicit search found a fair counterexample beyond this bound"),
                format!("fair runs longer than {n} steps, {DOMAIN_NOT_MODELED}"),
            )
        }
        _ => {}
    }
    let (scope, unmodeled) = scope_contract(status, mode, steps, phase, trace_len);
    let unmodeled = unmodeled.replace(NOT_DECLARED, DOMAIN_NOT_MODELED);
    if status != "VERIFIED" && status != "VIOLATION" {
        return (scope, unmodeled);
    }
    match domain_evidence(assurance, is_external_tier2_plugin) {
        Some((ev, shared)) => (format!("{scope}; evidence: {ev}"), format!("{unmodeled}, {shared}")),
        None => (
            "not a proof (no verdict): no independent assurance".to_string(),
            "everything".to_string(),
        ),
    }
}

pub(super) fn witness_state_items(step: &Json) -> Vec<(&str, &Json)> {
    match step {
        Json::Object(entries) => entries
            .iter()
            .filter(|(k, _)| {
                !WITNESS_META_KEYS.contains(&k.as_str()) && !WITNESS_DESCRIPTOR_KEYS.contains(&k.as_str())
            })
            .map(|(k, v)| (k.as_str(), v))
            .collect(),
        _ => Vec::new(),
    }
}

/// The state of a step as printed: `WITNESS_VARIABLES` stands for the variables in it.
fn printed_items(step: &Json) -> Vec<(&str, &Json)> {
    let mut out = Vec::new();
    for (k, v) in witness_state_items(step) {
        match v {
            Json::Object(inner) if k == WITNESS_VARIABLES => out.extend(inner.iter().map(|(k, v)| (k.as_str(), v))),
            _ => out.push((k, v)),
        }
    }
    out
}

pub(super) fn witness_diffable(witness: &[Json]) -> bool {
    if witness.len() < 2 || witness.iter().any(|s| !matches!(s, Json::Object(_))) {
        return false;
    }
    let keys0: Vec<&str> = printed_items(&witness[0]).iter().map(|(k, _)| *k).collect();
    let same_keys = witness[1..].iter().all(|s| {
        let ks: Vec<&str> = printed_items(s).iter().map(|(k, _)| *k).collect();
        ks == keys0
    });
    // A change whose printed form equals the previous one (e.g. ["a","b"] vs ["a, b"]) would read
    // as `(no change)`: print the witness in full instead (mirrors `agent_output.witness_diffable`).
    same_keys && !hides_change(witness)
}

/// True if some field changes value (derived `PartialEq`: type-strict at every depth) while its
/// printed form stays the same.
fn hides_change(witness: &[Json]) -> bool {
    witness.windows(2).any(|w| {
        let prev = printed_items(&w[0]);
        printed_items(&w[1]).iter().any(|(k, v)| {
            prev.iter()
                .find(|(pk, _)| pk == k)
                .is_some_and(|(_, pv)| pv != v && json_scalar_py_str(pv) == json_scalar_py_str(v))
        })
    })
}

fn non_null<'a>(step: &'a Json, key: &str) -> Option<&'a Json> {
    step.get(key).filter(|v| !matches!(v, Json::Null))
}

fn witness_via(step: &Json) -> Option<String> {
    let tr = non_null(step, "transition")?;
    let mut via = format!("--{}", json_scalar_py_str(tr));
    match (non_null(step, "user"), non_null(step, "role")) {
        (Some(u), Some(r)) => via.push_str(&format!(" by {} ({})", json_scalar_py_str(u), json_scalar_py_str(r))),
        (Some(u), None) => via.push_str(&format!(" by {}", json_scalar_py_str(u))),
        (None, Some(r)) => via.push_str(&format!(" by {}", json_scalar_py_str(r))),
        (None, None) => {}
    }
    via.push_str("-->");
    Some(via)
}

/// Render a domain-terms witness; mirrors `agent_output.format_domain_witness`. `full` (or a
/// witness whose steps list different fields) gives the pre-#36 rendering byte for byte.
pub fn format_domain_witness(witness: &[Json], title: &str, full: bool) -> Result<String, String> {
    let diff = !full && witness_diffable(witness);
    let mut lines = vec![if diff {
        format!("{title} {DOMAIN_DIFF_LEGEND}")
    } else {
        title.to_string()
    }];
    let mut loop_start: Option<usize> = None;
    let mut full_tokens: Vec<Vec<(String, String)>> = Vec::new();
    let mut shown_tokens: Vec<Vec<(String, String)>> = Vec::new();
    for (i, step) in witness.iter().enumerate() {
        if !matches!(step, Json::Object(_)) {
            continue;
        }
        let step_num = step
            .get("step")
            .and_then(Json::as_i64)
            .map(|n| n.to_string())
            .unwrap_or_else(|| i.to_string());
        let is_loop = step.get("loop_start").and_then(Json::as_bool) == Some(true);
        if is_loop {
            loop_start = Some(i);
        }
        let tokens: Vec<(String, String)> = printed_items(step)
            .into_iter()
            .map(|(k, v)| (k.to_string(), json_scalar_py_str(v)))
            .collect();
        let shown: Vec<(String, String)> = if diff && i > 0 {
            let prev = &full_tokens[i - 1];
            tokens
                .iter()
                .filter(|(k, s)| prev.iter().find(|(pk, _)| pk == k).map(|(_, ps)| ps) != Some(s))
                .cloned()
                .collect()
        } else {
            tokens.clone()
        };
        let mut parts: Vec<String> = Vec::new();
        if let Some(via) = witness_via(step) {
            parts.push(via);
        }
        if let Json::Object(entries) = step {
            if diff {
                for (k, v) in entries {
                    if WITNESS_DESCRIPTOR_KEYS.contains(&k.as_str()) {
                        parts.push(format!("{k}={}", json_scalar_py_str(v)));
                    }
                }
                parts.extend(shown.iter().map(|(k, s)| format!("{k}={s}")));
            } else {
                // The pre-#36 rendering: every non-meta field in step order.
                for (k, v) in entries {
                    match v {
                        Json::Object(inner) if k == WITNESS_VARIABLES => {
                            parts.extend(inner.iter().map(|(k, v)| format!("{k}={}", json_scalar_py_str(v))))
                        }
                        _ if WITNESS_META_KEYS.contains(&k.as_str()) => {}
                        _ => parts.push(format!("{k}={}", json_scalar_py_str(v))),
                    }
                }
            }
        }
        if diff && i > 0 && shown.is_empty() {
            parts.push(NO_CHANGE.to_string());
        }
        let prefix = if is_loop { "  [LOOP START] " } else { "  " };
        lines.push(format!("{prefix}Step {step_num}: {}", parts.join(" ")));
        full_tokens.push(tokens);
        shown_tokens.push(shown);
    }
    if diff {
        // Lossless self-check: re-expanding the shown fields must give every full step.
        let mut rebuilt: Vec<Vec<(String, String)>> = vec![full_tokens[0].clone()];
        for shown in &shown_tokens[1..] {
            let mut cur = rebuilt.last().cloned().unwrap_or_default();
            for (k, s) in shown {
                if let Some(slot) = cur.iter_mut().find(|(ck, _)| ck == k) {
                    slot.1 = s.clone();
                } else {
                    cur.push((k.clone(), s.clone()));
                }
            }
            rebuilt.push(cur);
        }
        if rebuilt != full_tokens {
            return Err("internal error: witness diff compression is not lossless".to_string());
        }
        // Printed equality must mean value equality, or `(no change)` could hide a change.
        if hides_change(witness) {
            return Err("internal error: witness diff hides a change with an equal printed value".to_string());
        }
    }
    if let Some(ls) = loop_start {
        if witness.len() > 1 {
            let last = witness.len() - 1;
            let end_loop = last.saturating_sub(1);
            lines.push(format!(
                "  ---> Step {last} equals Step {ls}: Steps {ls}..{end_loop} repeat forever (Liveness violated)"
            ));
        }
    }
    Ok(lines.join("\n"))
}

fn json_full_body(step: &Json) -> String {
    let mut shown = Vec::new();
    if let Json::Object(entries) = step {
        for (name, val) in entries {
            match val {
                Json::Bool(true) => shown.push(name.clone()),
                Json::Bool(false) => {}
                Json::Int(n) => shown.push(format!("{name}=={n}")),
                Json::Str(s) => shown.push(format!("{name}=={s}")),
                other => shown.push(format!("{name}=={}", json_scalar_py_str(other))),
            }
        }
    }
    if shown.is_empty() {
        "(none)".to_string()
    } else {
        shown.join(", ")
    }
}

fn json_diff_body(prev: &Json, cur: &Json) -> Result<String, String> {
    let (Json::Object(pe), Json::Object(ce)) = (prev, cur) else {
        return Err("internal error: trace steps are not objects".to_string());
    };
    let pk: Vec<&String> = pe.iter().map(|(k, _)| k).collect();
    let ck: Vec<&String> = ce.iter().map(|(k, _)| k).collect();
    if pk != ck {
        return Err("consecutive trace states declare different variables".to_string());
    }
    let mut shown = Vec::new();
    for ((name, old), (_, val)) in pe.iter().zip(ce.iter()) {
        if old == val {
            continue;
        }
        match val {
            Json::Bool(true) => shown.push(name.clone()),
            Json::Bool(false) => shown.push(format!("!{name}")),
            Json::Int(n) => shown.push(format!("{name}=={n}")),
            Json::Str(s) => shown.push(format!("{name}=={s}")),
            other => shown.push(format!("{name}=={}", json_scalar_py_str(other))),
        }
    }
    Ok(if shown.is_empty() {
        NO_CHANGE.to_string()
    } else {
        shown.join(", ")
    })
}

/// Render a `.xry` trace given as JSON states (the translator trace of a domain result);
/// mirrors `agent_output.format_trace`: diff form unless `full` or a single state.
pub fn format_trace_json_states(
    trace: &[Json],
    loop_start: Option<usize>,
    title: &str,
    full: bool,
) -> Result<String, String> {
    let diff = !full && trace.len() >= 2;
    let mut lines = vec![if diff {
        format!("{title} {DIFF_LEGEND}")
    } else {
        title.to_string()
    }];
    for (t, step) in trace.iter().enumerate() {
        let body = if t == 0 || !diff {
            json_full_body(step)
        } else {
            json_diff_body(&trace[t - 1], step)?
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
    Ok(lines.join("\n"))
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

    #[test]
    fn domain_scope_contract_names_evidence_and_never_claims_proof_for_non_verdicts() {
        for assurance in ["declarative_tv_explore", "declarative_tv", "tv+reference", "reference", "tv", "none"] {
            for (status, phase) in [
                ("INCONCLUSIVE", "inductive_step"),
                ("VACUOUS", "fair_run"),
                ("REJECTED", "bmc"),
                ("INCONCLUSIVE", "reference_budget"),
                ("INCONCLUSIVE", "explicit_budget"),
                ("INCONCLUSIVE", "bounded_ltl_beyond_bound"),
                ("VERIFIED", "explicit_budget"),
            ] {
                let (scope, _) = domain_scope_contract(status, "bmc", 3, phase, assurance, None);
                assert!(scope.starts_with("not a proof"), "{status}/{phase}/{assurance}: {scope}");
            }
        }
        let (scope, _) = domain_scope_contract("VERIFIED", "bmc", 3, "", "none", None);
        assert!(scope.starts_with("not a proof"), "{scope}");
        let (scope, unmodeled) = domain_scope_contract("VERIFIED", "bmc", 5, "", "declarative_tv", None);
        assert!(scope.starts_with("bounded: runs of <= 5 steps") && scope.contains("not a proof beyond 5 steps"));
        assert!(scope.contains("evidence: ") && scope.contains("explore() skipped or over budget"));
        assert!(unmodeled.contains("not modeled by the DSFL") && unmodeled.contains("shared declarative frontend"));
        let (_, native_unm) = domain_scope_contract("VERIFIED", "bmc", 5, "", "native_domain_tv_explore", None);
        let stripped = strip_generic_native_domain_risk(&native_unm);
        assert!(!stripped.contains(NATIVE_DOMAIN_SHARED_RISK), "{stripped}");
        assert!(stripped.contains("not modeled by the DSFL"), "{stripped}");
    }

    #[test]
    fn domain_scope_contract_with_plugin_uses_honest_external_tier2_wording() {
        for (assurance, tail) in [
            ("native_domain_tv_explore", "explicit-state explore() agrees"),
            ("native_domain_tv", "explicit-state explore() skipped or over budget"),
        ] {
            let (native_scope, native_unm) =
                domain_scope_contract_with_plugin("VERIFIED", "bmc", 5, "", assurance, None, false);
            assert_eq!(
                (native_scope.clone(), native_unm.clone()),
                domain_scope_contract("VERIFIED", "bmc", 5, "", assurance, None)
            );
            assert!(
                native_scope.contains("native domain frontend lowered directly"),
                "{assurance}: {native_scope}"
            );

            let (plugin_scope, plugin_unm) =
                domain_scope_contract_with_plugin("VERIFIED", "bmc", 5, "", assurance, None, true);
            assert!(
                !plugin_scope.contains("native domain frontend lowered directly"),
                "{assurance}: {plugin_scope}"
            );
            assert!(
                !plugin_scope.contains("independent source-syntax BSemantics"),
                "{assurance}: {plugin_scope}"
            );
            assert!(
                plugin_scope.contains("external Tier 2 plugin translator returned declarative DSL parsed to .xry"),
                "{assurance}: {plugin_scope}"
            );
            assert!(
                plugin_scope.contains("distinct commands do not prove independent implementations"),
                "{assurance}: {plugin_scope}"
            );
            assert!(plugin_scope.contains(tail), "{assurance}: {plugin_scope}");
            assert!(
                plugin_unm.contains("correlated bugs")
                    && plugin_unm.contains("shared declarative parser"),
                "{assurance}: {plugin_unm}"
            );
        }
    }

    fn obj(pairs: &[(&str, Json)]) -> Json {
        Json::Object(pairs.iter().map(|(k, v)| (k.to_string(), v.clone())).collect())
    }

    #[test]
    fn domain_witness_diff_and_full() {
        let w = vec![
            obj(&[("step", Json::Int(0)), ("state", Json::Str("draft".into())), ("n", Json::Int(0))]),
            obj(&[
                ("step", Json::Int(1)),
                ("transition", Json::Str("go".into())),
                ("user", Json::Str("bob".into())),
                ("state", Json::Str("sent".into())),
                ("n", Json::Int(0)),
            ]),
            obj(&[("step", Json::Int(2)), ("transition", Json::Str("idle".into())), ("state", Json::Str("sent".into())), ("n", Json::Int(0))]),
        ];
        let diff = format_domain_witness(&w, "T:", false).unwrap();
        assert_eq!(
            diff.lines().skip(1).collect::<Vec<_>>(),
            vec!["  Step 0: state=draft n=0", "  Step 1: --go by bob--> state=sent", "  Step 2: --idle--> (no change)"]
        );
        assert!(diff.starts_with(&format!("T: {DOMAIN_DIFF_LEGEND}")));
        let full = format_domain_witness(&w, "T:", true).unwrap();
        assert_eq!(
            full,
            "T:\n  Step 0: state=draft n=0\n  Step 1: --go by bob--> state=sent n=0\n  Step 2: --idle--> state=sent n=0"
        );
        // A witness whose steps list different fields is printed in full (no legend).
        let mut w2 = w.clone();
        if let Json::Object(ref mut e) = w2[2] {
            e.push(("extra".to_string(), Json::Int(1)));
        }
        assert_eq!(
            format_domain_witness(&w2, "T:", false).unwrap(),
            format_domain_witness(&w2, "T:", true).unwrap()
        );
    }

    #[test]
    fn domain_witness_change_with_equal_printed_value_is_printed_in_full() {
        // ["a","b"] and ["a, b"] both print `{a, b}`: the diff form would say `(no change)`.
        let s = |x: &str| Json::Str(x.into());
        let w = vec![
            obj(&[("step", Json::Int(0)), ("xs", Json::Array(vec![s("a"), s("b")]))]),
            obj(&[("step", Json::Int(1)), ("transition", s("t")), ("xs", Json::Array(vec![s("a, b")]))]),
        ];
        let text = format_domain_witness(&w, "T:", false).unwrap();
        assert_eq!(text, format_domain_witness(&w, "T:", true).unwrap());
        assert!(!text.contains(NO_CHANGE), "{text}");
    }
}
