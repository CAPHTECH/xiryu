//! Thread-parallel Rust mutation auditing engine for raw `.xry` specs (`meta-xry`).
//! Mirrors `mutator.py` 1-to-1 while evaluating mutants, property strengthening, liveness-support,
//! and action reachability in parallel across worker threads with zero IPC/JSON serialization overhead.

use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use xiryu_decl_ir::ast::SourceLine;
use xiryu_decl_ir::expr::resolve_includes;

use crate::cnf::{build_action_reachability_cnf, build_safety, Mode, Spec, Val};
use crate::config_extract::py_repr;
use crate::json::Json;
use crate::meta_common::{
    check_antecedent_reachability, extract_negated_group, format_traceability_lines,
    has_allow_redundant_xry, has_allow_stronger, identify_violated_properties,
    make_worker_solver_cfg, split_top_level_and, split_top_level_imp,
    strengthen_int_comparisons, summarize_property_non_triviality, PropertyCheckOutcome,
    PropertyEntry,
};
use crate::solver::{solve_and_certify, verify_kernel_protocol, SolveError, SolveOutcome, SolverConfig};
use crate::verify::verify_spec;
use crate::xry_parser::{parse_xry_resolved, parse_xry_spec, XryLine};

fn err_json(kind: &str, msg: &str) -> (bool, Json) {
    (
        false,
        Json::Object(vec![
            ("error_kind".to_string(), Json::Str(kind.to_string())),
            ("message".to_string(), Json::Str(msg.to_string())),
        ]),
    )
}

fn err_from_solve(e: SolveError) -> (bool, Json) {
    match e {
        SolveError::Solver(m) => err_json("solver", &m),
        SolveError::Tool(m) => err_json("tool", &m),
    }
}

fn parse_resolved_lines_from_payload(payload: &Json) -> Result<Vec<SourceLine>, (String, String)> {
    if let Some(arr) = payload.get("resolved_lines").and_then(Json::as_array) {
        let mut out = Vec::with_capacity(arr.len());
        for item in arr {
            let text = item
                .get("text")
                .and_then(Json::as_str)
                .ok_or_else(|| ("tool".to_string(), "invalid resolved_lines entry: missing 'text'".to_string()))?
                .to_string();
            let line_no = item
                .get("line_no")
                .and_then(Json::as_i64)
                .ok_or_else(|| ("tool".to_string(), "invalid resolved_lines entry: missing 'line_no'".to_string()))?;
            if line_no < 0 {
                return Err(("tool".to_string(), "invalid line_no in resolved_lines".to_string()));
            }
            let file = match item.get("file") {
                None | Some(Json::Null) => None,
                Some(Json::Str(s)) => Some(s.clone()),
                Some(_) => {
                    return Err(("tool".to_string(), "invalid resolved_lines entry: invalid 'file'".to_string()));
                }
            };
            out.push(SourceLine {
                file,
                line_no: line_no as usize,
                text,
            });
        }
        return Ok(out);
    }

    let spec_text = payload
        .get("spec_text")
        .and_then(Json::as_str)
        .ok_or_else(|| ("tool".to_string(), "missing 'resolved_lines' or 'spec_text'".to_string()))?;
    let base_dir = payload.get("base_dir").and_then(Json::as_str).map(PathBuf::from);
    let source_name = payload.get("source_name").and_then(Json::as_str);
    resolve_includes(spec_text, "include", true, base_dir.as_deref(), source_name)
        .map_err(|e| ("spec".to_string(), e.message))
}

fn extract_xry_properties(
    resolved_lines: &[SourceLine],
) -> Vec<(usize, PropertyEntry, String, bool)> {
    let mut forbids: Vec<(usize, String, bool, bool)> = Vec::new();
    let mut ev_list: Vec<(usize, String, bool)> = Vec::new();
    let mut ae_list: Vec<(usize, String, bool)> = Vec::new();
    let mut pending_stronger = false;

    for (idx, sl) in resolved_lines.iter().enumerate() {
        let raw = &sl.text;
        let (code_part, comment_part) = match raw.find('#') {
            Some(hi) => (&raw[..hi], &raw[hi..]),
            None => (raw.as_str(), ""),
        };
        let stripped = code_part.trim();
        if stripped.is_empty() && comment_part.is_empty() {
            pending_stronger = false;
            continue;
        }
        if stripped.is_empty() {
            pending_stronger = pending_stronger || has_allow_stronger(comment_part);
            continue;
        }
        let allow_s = pending_stronger || has_allow_stronger(comment_part);
        pending_stronger = false;
        if let Some(rest) = stripped.strip_prefix("forbid ") {
            forbids.push((idx, rest.trim().to_string(), false, allow_s));
        } else if let Some(rest) = stripped.strip_prefix("invariant ") {
            forbids.push((idx, rest.trim().to_string(), true, allow_s));
        } else if let Some(rest) = stripped.strip_prefix("eventually ") {
            ev_list.push((idx, rest.trim().to_string(), allow_s));
        } else if let Some(rest) = stripped.strip_prefix("always_eventually ") {
            ae_list.push((idx, rest.trim().to_string(), allow_s));
        }
    }

    let mut entries = Vec::with_capacity(forbids.len() + ev_list.len() + ae_list.len());
    for (f_i, (idx, body, is_inv, allow_s)) in forbids.into_iter().enumerate() {
        let kw = if is_inv { "invariant" } else { "forbid" };
        entries.push((
            idx,
            PropertyEntry {
                id: format!("F{}", f_i + 1),
                kind: "forbid".to_string(),
                index: f_i,
                label: format!("{kw} {body}"),
                allow_stronger: allow_s,
            },
            body,
            is_inv,
        ));
    }
    for (e_i, (idx, body, allow_s)) in ev_list.into_iter().enumerate() {
        entries.push((
            idx,
            PropertyEntry {
                id: format!("E{}", e_i + 1),
                kind: "eventually".to_string(),
                index: e_i,
                label: format!("eventually {body}"),
                allow_stronger: allow_s,
            },
            body,
            false,
        ));
    }
    for (a_i, (idx, body, allow_s)) in ae_list.into_iter().enumerate() {
        entries.push((
            idx,
            PropertyEntry {
                id: format!("AE{}", a_i + 1),
                kind: "always_eventually".to_string(),
                index: a_i,
                label: format!("always_eventually {body}"),
                allow_stronger: allow_s,
            },
            body,
            false,
        ));
    }
    entries
}

struct XryRunOutcome {
    status: String,
    trace: Option<Vec<Vec<Val>>>,
    loop_start: Option<usize>,
    parsed_spec: Option<Spec>,
}

fn run_xry_text_with_depth(
    cfg: &SolverConfig,
    mutated: &str,
    depth: Option<usize>,
) -> Result<XryRunOutcome, SolveError> {
    let mspec = match parse_xry_spec(mutated) {
        Ok(s) => s,
        Err(e) => {
            return Ok(XryRunOutcome {
                status: format!("SPEC ERROR: {e}"),
                trace: None,
                loop_start: None,
                parsed_spec: None,
            });
        }
    };
    let res = verify_spec(cfg, &mspec)?;
    if res.status == "INCONCLUSIVE" && mspec.mode == Mode::Induction {
        if let Some(max_d) = depth {
            for d in (mspec.steps + 1)..=max_d {
                let cnf = match build_safety(&mspec, d, true, false) {
                    Ok(c) => c,
                    Err(e) => {
                        return Ok(XryRunOutcome {
                            status: format!("SPEC ERROR: {e}"),
                            trace: None,
                            loop_start: None,
                            parsed_spec: None,
                        });
                    }
                };
                match solve_and_certify(cfg, &cnf)? {
                    SolveOutcome::Sat(vals) => {
                        let (btrace, _) =
                            cnf.decode_trace(&mspec.decls, &vals).map_err(SolveError::Solver)?;
                        return Ok(XryRunOutcome {
                            status: "VIOLATION".to_string(),
                            trace: Some(btrace),
                            loop_start: None,
                            parsed_spec: Some(mspec),
                        });
                    }
                    SolveOutcome::Rejected(_) => {
                        return Ok(XryRunOutcome {
                            status: "REJECTED".to_string(),
                            trace: None,
                            loop_start: None,
                            parsed_spec: Some(mspec),
                        });
                    }
                    SolveOutcome::Unsat(_) => {}
                }
            }
        }
    }
    Ok(XryRunOutcome {
        status: res.status.to_string(),
        trace: res.trace,
        loop_start: res.loop_start,
        parsed_spec: Some(mspec),
    })
}

fn parallel_eval<T, F>(
    cfg: &SolverConfig,
    count: usize,
    f: F,
) -> Result<Vec<T>, SolveError>
where
    T: Send,
    F: Fn(usize, &SolverConfig) -> Result<T, SolveError> + Sync,
{
    if count == 0 {
        return Ok(Vec::new());
    }
    let worker_count = count.min(cfg.threads.min(4).max(1));
    if worker_count <= 1 {
        let mut out = Vec::with_capacity(count);
        for i in 0..count {
            if cfg.is_cancelled() {
                return Err(SolveError::Tool("verification cancelled".to_string()));
            }
            out.push(f(i, cfg)?);
        }
        return Ok(out);
    }

    let min_err_idx = std::sync::atomic::AtomicUsize::new(usize::MAX);
    let best_err: Mutex<Option<(usize, SolveError)>> = Mutex::new(None);
    let job_cancels: Vec<Arc<AtomicBool>> =
        (0..count).map(|_| Arc::new(AtomicBool::new(false))).collect();
    let slots: Vec<Mutex<Option<T>>> = (0..count).map(|_| Mutex::new(None)).collect();
    let next_idx = std::sync::atomic::AtomicUsize::new(0);

    std::thread::scope(|s| {
        for _ in 0..worker_count {
            s.spawn(|| loop {
                if cfg.is_cancelled() {
                    break;
                }
                let idx = next_idx.fetch_add(1, Ordering::Relaxed);
                if idx >= count || idx >= min_err_idx.load(Ordering::Acquire) {
                    break;
                }
                let jcfg = make_worker_solver_cfg(cfg, worker_count, Arc::clone(&job_cancels[idx]));
                match f(idx, &jcfg) {
                    Ok(val) => {
                        if let Ok(mut guard) = slots[idx].lock() {
                            *guard = Some(val);
                        }
                    }
                    Err(e) => {
                        if !job_cancels[idx].load(Ordering::Acquire) {
                            min_err_idx.fetch_min(idx, Ordering::AcqRel);
                            if let Ok(mut g) = best_err.lock() {
                                if g.as_ref().is_none_or(|(bi, _)| idx < *bi) {
                                    *g = Some((idx, e));
                                }
                            }
                            for c in &job_cancels[(idx + 1)..] {
                                c.store(true, Ordering::Release);
                            }
                        }
                        break;
                    }
                }
            });
        }
    });

    if let Some((_, e)) = best_err.into_inner().unwrap() {
        return Err(e);
    }
    let mut out = Vec::with_capacity(count);
    for slot in slots {
        let val = slot
            .into_inner()
            .unwrap()
            .ok_or_else(|| SolveError::Tool("verification cancelled".to_string()))?;
        out.push(val);
    }
    Ok(out)
}

#[derive(Clone)]
struct ActionReachReport {
    checked: bool,
    steps: usize,
    dead_actions: Vec<String>,
    reachable_actions: Vec<String>,
}

impl ActionReachReport {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("checked".to_string(), Json::Bool(self.checked)),
            ("steps".to_string(), Json::Int(self.steps as i64)),
            (
                "dead_actions".to_string(),
                Json::Array(self.dead_actions.iter().cloned().map(Json::Str).collect()),
            ),
            (
                "reachable_actions".to_string(),
                Json::Array(self.reachable_actions.iter().cloned().map(Json::Str).collect()),
            ),
        ])
    }
}

fn check_xry_action_reachability(
    cfg: &SolverConfig,
    base_spec: &Spec,
    depth: Option<usize>,
) -> Result<ActionReachReport, SolveError> {
    if base_spec.actions.is_empty() || (base_spec.mode == Mode::Bmc && base_spec.steps == 0) {
        return Ok(ActionReachReport {
            checked: false,
            steps: base_spec.steps,
            dead_actions: Vec::new(),
            reachable_actions: Vec::new(),
        });
    }
    let k = base_spec.steps.max(depth.unwrap_or(0)).max(1);
    let statuses = parallel_eval(cfg, base_spec.actions.len(), |ai, wcfg| {
        let cnf = build_action_reachability_cnf(base_spec, k, ai).map_err(SolveError::Tool)?;
        match solve_and_certify(wcfg, &cnf)? {
            SolveOutcome::Sat(_) => Ok(true),
            SolveOutcome::Unsat(_) => Ok(false),
            // Exit point of the action name: the public name `a(key)` of an instance (Issue #119),
            // quoted like Python's `repr`.
            SolveOutcome::Rejected(detail) => Err(SolveError::Tool(format!(
                "action reachability check for {} failed (REJECTED): {detail}",
                py_repr(base_spec.public_name(&base_spec.actions[ai].name))
            ))),
        }
    })?;

    let mut dead_actions = Vec::new();
    let mut reachable_actions = Vec::new();
    for (act, is_reach) in base_spec.actions.iter().zip(statuses) {
        if is_reach {
            reachable_actions.push(act.name.clone());
        } else {
            dead_actions.push(act.name.clone());
        }
    }
    Ok(ActionReachReport {
        checked: true,
        steps: k,
        dead_actions,
        reachable_actions,
    })
}

#[derive(Clone)]
struct XryMutantCase {
    label: String,
    mutated_text: String,
    allow_redundant: bool,
    kind: &'static str,
    line_idx: usize,
}

#[derive(Clone)]
struct XryPropJob {
    entry: PropertyEntry,
    kind: &'static str,
    label: String,
    text: String,
    line_idx: usize,
}

fn generate_xry_mutants(
    resolved_lines: &[SourceLine],
    include_liveness_support: bool,
) -> (Vec<XryMutantCase>, Vec<XryMutantCase>) {
    let original_lines: Vec<String> = resolved_lines.iter().map(|sl| sl.text.clone()).collect();
    let mut mutants: Vec<XryMutantCase> = Vec::new();
    let mut liveness_mutants: Vec<XryMutantCase> = Vec::new();
    let mut pending_red = false;

    for (idx, sl) in resolved_lines.iter().enumerate() {
        let raw = &sl.text;
        let (code_part, comment_part) = match raw.find('#') {
            Some(hi) => (&raw[..hi], &raw[hi..]),
            None => (raw.as_str(), ""),
        };
        let stripped = code_part.trim();
        if stripped.is_empty() && comment_part.is_empty() {
            pending_red = false;
            continue;
        }
        if stripped.is_empty() {
            pending_red = pending_red || has_allow_redundant_xry(comment_part);
            continue;
        }
        let allow_r = pending_red || has_allow_redundant_xry(comment_part);
        pending_red = false;

        let loc = match sl.file {
            Some(ref f) => format!("{f}:{}: ", sl.line_no),
            None => String::new(),
        };
        let del_kind = [
            ("rule ", "delete_rule"),
            ("assume ", "delete_assume"),
            ("trans ", "delete_trans"),
            ("fair ", "delete_fair"),
            ("weak_fair ", "delete_weak_fair"),
            ("strong_fair ", "delete_strong_fair"),
        ]
        .iter()
        .find_map(|&(p, k)| stripped.starts_with(p).then_some(k));
        if let Some(kind) = del_kind {
            let mut body_lines = Vec::with_capacity(original_lines.len().saturating_sub(1));
            body_lines.extend_from_slice(&original_lines[..idx]);
            body_lines.extend_from_slice(&original_lines[idx + 1..]);
            let mut body_txt = if body_lines.is_empty() {
                "\n".to_string()
            } else {
                format!("{}\n", body_lines.join("\n"))
            };
            crate::meta_common::detach_deleted_annotations(&mut body_txt, idx);
            mutants.push(XryMutantCase {
                label: format!("{loc}{stripped}"),
                mutated_text: body_txt,
                allow_redundant: allow_r,
                kind,
                line_idx: idx,
            });
        } else if stripped.starts_with("action ") {
            if let Some((head, rest)) = stripped.split_once(':') {
                if let Some((guard, effect)) = rest.split_once("=>") {
                    let eff_t = effect.trim();
                    if guard.trim() != "true" {
                        let weakened = format!("{head}: true => {eff_t}");
                        let mut body_lines = Vec::with_capacity(original_lines.len());
                        body_lines.extend_from_slice(&original_lines[..idx]);
                        body_lines.push(weakened);
                        body_lines.extend_from_slice(&original_lines[idx + 1..]);
                        mutants.push(XryMutantCase {
                            label: format!("{loc}{stripped}  [guard -> true]"),
                            mutated_text: format!("{}\n", body_lines.join("\n")),
                            allow_redundant: allow_r,
                            kind: "weaken_action_guard",
                            line_idx: idx,
                        });
                    }
                    if include_liveness_support && guard.trim() != "false" {
                        let disabled = format!("{head}: false => {eff_t}");
                        let mut body_l = Vec::with_capacity(original_lines.len());
                        body_l.extend_from_slice(&original_lines[..idx]);
                        body_l.push(disabled);
                        body_l.extend_from_slice(&original_lines[idx + 1..]);
                        liveness_mutants.push(XryMutantCase {
                            label: format!("{loc}{stripped}  [guard -> false]"),
                            mutated_text: format!("{}\n", body_l.join("\n")),
                            allow_redundant: allow_r,
                            kind: "disable_action_guard",
                            line_idx: idx,
                        });
                    }
                }
            }
        }
    }
    (mutants, liveness_mutants)
}

fn generate_xry_prop_jobs(
    base_spec: &Spec,
    original_lines: &[String],
    prop_meta: &[(usize, PropertyEntry, String, bool)],
) -> (Vec<(usize, PropertyEntry)>, Vec<XryPropJob>) {
    let mut int_domains: HashMap<String, (i64, i64)> = HashMap::new();
    for d in &base_spec.decls {
        if d.kind == crate::cnf::DeclKind::Int {
            let mut lo = i64::MAX;
            let mut hi = i64::MIN;
            for v in &d.values {
                if let Val::Int(iv) = *v {
                    lo = lo.min(iv);
                    hi = hi.max(iv);
                }
            }
            if lo <= hi {
                int_domains.insert(d.name.clone(), (lo, hi));
            }
        }
    }

    let rep_prop = |idx: usize, new_line: String| -> String {
        let mut v = Vec::with_capacity(original_lines.len());
        v.extend_from_slice(&original_lines[..idx]);
        v.push(new_line);
        v.extend_from_slice(&original_lines[idx + 1..]);
        format!("{}\n", v.join("\n"))
    };

    let mut ant_entries: Vec<(usize, PropertyEntry)> = Vec::new();
    let mut prop_jobs: Vec<XryPropJob> = Vec::new();
    let mut ae_trigger_idx = 0usize;

    for (line_idx, entry, body, is_inv) in prop_meta {
        if entry.kind == "forbid" {
            if *is_inv {
                if let Some((lhs_p, rhs_q)) = split_top_level_imp(body) {
                    prop_jobs.push(XryPropJob {
                        entry: entry.clone(),
                        kind: "invariant_split",
                        label: format!(
                            "{} ({}) [check antecedent reachable: {lhs_p}]",
                            entry.id, entry.label
                        ),
                        text: rep_prop(*line_idx, format!("forbid {lhs_p}")),
                        line_idx: *line_idx,
                    });
                    prop_jobs.push(XryPropJob {
                        entry: entry.clone(),
                        kind: "invariant_split",
                        label: format!(
                            "{} ({}) [strengthen to: invariant {rhs_q}]",
                            entry.id, entry.label
                        ),
                        text: rep_prop(*line_idx, format!("invariant {rhs_q}")),
                        line_idx: *line_idx,
                    });
                } else if let Some(neg_inner) = extract_negated_group(body) {
                    let conjs = split_top_level_and(&neg_inner);
                    if conjs.len() >= 2 {
                        for c in conjs {
                            prop_jobs.push(XryPropJob {
                                entry: entry.clone(),
                                kind: "conjunct_split",
                                label: format!(
                                    "{} ({}) [strengthen conjunct: invariant not ({c})]",
                                    entry.id, entry.label
                                ),
                                text: rep_prop(*line_idx, format!("invariant not ({c})")),
                                line_idx: *line_idx,
                            });
                        }
                    }
                }
                for (desc, mut_e) in strengthen_int_comparisons(body, &int_domains, true) {
                    prop_jobs.push(XryPropJob {
                        entry: entry.clone(),
                        kind: "int_boundary",
                        label: format!("{} ({}) [{desc}]", entry.id, entry.label),
                        text: rep_prop(*line_idx, format!("invariant {mut_e}")),
                        line_idx: *line_idx,
                    });
                }
            } else {
                let conjs = split_top_level_and(body);
                if conjs.len() >= 2 {
                    for c in conjs {
                        prop_jobs.push(XryPropJob {
                            entry: entry.clone(),
                            kind: "conjunct_split",
                            label: format!(
                                "{} ({}) [strengthen conjunct: forbid {c}]",
                                entry.id, entry.label
                            ),
                            text: rep_prop(*line_idx, format!("forbid {c}")),
                            line_idx: *line_idx,
                        });
                    }
                }
                for (desc, mut_e) in strengthen_int_comparisons(body, &int_domains, false) {
                    prop_jobs.push(XryPropJob {
                        entry: entry.clone(),
                        kind: "int_boundary",
                        label: format!("{} ({}) [{desc}]", entry.id, entry.label),
                        text: rep_prop(*line_idx, format!("forbid {mut_e}")),
                        line_idx: *line_idx,
                    });
                }
            }
        } else if entry.kind == "always_eventually" {
            ant_entries.push((ae_trigger_idx, entry.clone()));
            ae_trigger_idx += 1;
            if let Some((t_str, g_str)) = split_top_level_imp(body) {
                let t_conjs = split_top_level_and(&t_str);
                if t_conjs.len() >= 2 {
                    for (ci, tc) in t_conjs.iter().enumerate() {
                        let kept: Vec<&str> = t_conjs
                            .iter()
                            .enumerate()
                            .filter(|&(j, _)| j != ci)
                            .map(|(_, s)| s.as_str())
                            .collect();
                        let kept_t = kept.join(" and ");
                        prop_jobs.push(XryPropJob {
                            entry: entry.clone(),
                            kind: "trigger_weaken",
                            label: format!(
                                "{} ({}) [drop trigger conjunct: {tc}]",
                                entry.id, entry.label
                            ),
                            text: rep_prop(
                                *line_idx,
                                format!("always_eventually {kept_t} -> {g_str}"),
                            ),
                            line_idx: *line_idx,
                        });
                    }
                }
            }
        }
    }
    (ant_entries, prop_jobs)
}

fn xry_mutant_location_json(resolved_lines: &[SourceLine], line_idx: usize) -> Json {
    if let Some(sl) = resolved_lines.get(line_idx) {
        Json::Object(vec![
            (
                "file".to_string(),
                sl.file.clone().map(Json::Str).unwrap_or(Json::Null),
            ),
            ("line".to_string(), Json::Int(sl.line_no as i64)),
            ("original_line".to_string(), Json::Str(sl.text.clone())),
        ])
    } else {
        Json::Object(vec![
            ("file".to_string(), Json::Null),
            ("line".to_string(), Json::Int(0)),
            ("original_line".to_string(), Json::Str(String::new())),
        ])
    }
}

fn xry_mutant_scope(category: &str, kind: &str) -> (&'static str, bool) {
    if category == "property_strengthening" {
        ("property_only", true)
    } else if matches!(kind, "delete_fair" | "delete_weak_fair" | "delete_strong_fair") {
        ("fairness_only", true)
    } else {
        ("transitions", false)
    }
}

/// Generate existing `#4` `.xry` `meta` mutations as structured records (original spec,
/// mutation location, kind, category, `leaves_transitions_unchanged`, and mutated spec body)
/// without solving or parsing display labels (Issue #163).
pub fn handle_xry_meta_generate(payload: &Json) -> (bool, Json) {
    let resolved_lines = match parse_resolved_lines_from_payload(payload) {
        Ok(v) => v,
        Err((k, m)) => return err_json(&k, &m),
    };
    let original_lines: Vec<String> = resolved_lines.iter().map(|sl| sl.text.clone()).collect();
    let original_text = if original_lines.is_empty() {
        "\n".to_string()
    } else {
        format!("{}\n", original_lines.join("\n"))
    };
    let xry_lines: Vec<XryLine<'_>> = resolved_lines
        .iter()
        .map(|sl| XryLine {
            text: sl.text.as_str(),
            file: sl.file.as_deref(),
            line_no: sl.line_no,
        })
        .collect();
    let base_spec = match parse_xry_resolved(&xry_lines) {
        Ok(s) => s,
        Err(m) => return err_json("spec", &m),
    };

    let (weakening, liveness) = generate_xry_mutants(&resolved_lines, true);
    let prop_meta = extract_xry_properties(&resolved_lines);
    let (_, prop_jobs) = generate_xry_prop_jobs(&base_spec, &original_lines, &prop_meta);

    let mut rows: Vec<Json> = Vec::with_capacity(weakening.len() + liveness.len() + prop_jobs.len());
    for (i, mc) in weakening.into_iter().enumerate() {
        let (scope, unchanged) = xry_mutant_scope("weakening", mc.kind);
        rows.push(Json::Object(vec![
            ("id".to_string(), Json::Str(format!("M{}", i + 1))),
            ("category".to_string(), Json::Str("weakening".to_string())),
            ("kind".to_string(), Json::Str(mc.kind.to_string())),
            ("mutation_scope".to_string(), Json::Str(scope.to_string())),
            ("leaves_transitions_unchanged".to_string(), Json::Bool(unchanged)),
            ("allow_redundant".to_string(), Json::Bool(mc.allow_redundant)),
            ("location".to_string(), xry_mutant_location_json(&resolved_lines, mc.line_idx)),
            ("label".to_string(), Json::Str(mc.label)),
            ("mutated_text".to_string(), Json::Str(mc.mutated_text)),
        ]));
    }
    for (i, mc) in liveness.into_iter().enumerate() {
        let (scope, unchanged) = xry_mutant_scope("liveness_support", mc.kind);
        rows.push(Json::Object(vec![
            ("id".to_string(), Json::Str(format!("L{}", i + 1))),
            ("category".to_string(), Json::Str("liveness_support".to_string())),
            ("kind".to_string(), Json::Str(mc.kind.to_string())),
            ("mutation_scope".to_string(), Json::Str(scope.to_string())),
            ("leaves_transitions_unchanged".to_string(), Json::Bool(unchanged)),
            ("allow_redundant".to_string(), Json::Bool(mc.allow_redundant)),
            ("location".to_string(), xry_mutant_location_json(&resolved_lines, mc.line_idx)),
            ("label".to_string(), Json::Str(mc.label)),
            ("mutated_text".to_string(), Json::Str(mc.mutated_text)),
        ]));
    }
    for (i, pj) in prop_jobs.into_iter().enumerate() {
        let (scope, unchanged) = xry_mutant_scope("property_strengthening", pj.kind);
        rows.push(Json::Object(vec![
            ("id".to_string(), Json::Str(format!("P{}", i + 1))),
            ("category".to_string(), Json::Str("property_strengthening".to_string())),
            ("kind".to_string(), Json::Str(pj.kind.to_string())),
            ("mutation_scope".to_string(), Json::Str(scope.to_string())),
            ("leaves_transitions_unchanged".to_string(), Json::Bool(unchanged)),
            ("allow_redundant".to_string(), Json::Bool(pj.entry.allow_stronger)),
            ("property_id".to_string(), Json::Str(pj.entry.id)),
            ("location".to_string(), xry_mutant_location_json(&resolved_lines, pj.line_idx)),
            ("label".to_string(), Json::Str(pj.label)),
            ("mutated_text".to_string(), Json::Str(pj.text)),
        ]));
    }

    (
        true,
        Json::Object(vec![
            ("ok".to_string(), Json::Bool(true)),
            ("format".to_string(), Json::Str("xry".to_string())),
            ("original_text".to_string(), Json::Str(original_text)),
            ("mutants".to_string(), Json::Array(rows)),
        ]),
    )
}

pub fn handle_meta_xry(cfg: &SolverConfig, payload: &Json) -> (bool, Json) {
    let depth = match payload.get("depth") {
        None | Some(Json::Null) => None,
        Some(Json::Int(n)) if *n >= 0 => Some(*n as usize),
        Some(Json::Int(_)) => return err_json("tool", "--depth must be a non-negative integer"),
        Some(_) => return err_json("tool", "invalid 'depth' (expected integer or null)"),
    };
    let check_properties = payload
        .get("check_properties")
        .and_then(Json::as_bool)
        .unwrap_or(false);
    let traceability = payload
        .get("traceability")
        .and_then(Json::as_bool)
        .unwrap_or(false);
    let include_json_report = payload
        .get("include_json_report")
        .and_then(Json::as_bool)
        .unwrap_or(false);
    let check_liveness_support = payload
        .get("check_liveness_support")
        .and_then(Json::as_bool)
        .unwrap_or(false);
    let check_reachability = payload
        .get("check_reachability")
        .and_then(Json::as_bool)
        .unwrap_or(false);

    let resolved_lines = match parse_resolved_lines_from_payload(payload) {
        Ok(v) => v,
        Err((k, m)) => return err_json(&k, &m),
    };
    let original_lines: Vec<String> = resolved_lines.iter().map(|sl| sl.text.clone()).collect();
    let xry_lines: Vec<XryLine<'_>> = resolved_lines
        .iter()
        .map(|sl| XryLine {
            text: sl.text.as_str(),
            file: sl.file.as_deref(),
            line_no: sl.line_no,
        })
        .collect();
    let base_spec = match parse_xry_resolved(&xry_lines) {
        Ok(s) => s,
        Err(m) => return err_json("spec", &m),
    };
    if check_liveness_support && !matches!(base_spec.mode, Mode::Ltl | Mode::LtlComplete) {
        return err_json(
            "tool",
            "--check-liveness-support requires mode ltl or ltl_complete",
        );
    }

    if !cfg.skip_protocol_check {
        if let Err(e) = verify_kernel_protocol(&cfg.kernel) {
            return err_from_solve(e);
        }
    }
    let fast_cfg = SolverConfig {
        cadical: cfg.cadical.clone(),
        kernel: cfg.kernel.clone(),
        threads: cfg.threads,
        skip_protocol_check: true,
        cancel: cfg.cancel.clone(),
        parent_cancel: cfg.parent_cancel.clone(),
    };

    let mut logs: Vec<String> = Vec::new();
    let base = match verify_spec(&fast_cfg, &base_spec) {
        Ok(v) => v,
        Err(e) => return err_from_solve(e),
    };
    logs.push(format!("[meta] Base spec: {}", base.status));
    if base.status != "VERIFIED" {
        logs.push("[meta] FAIL: Base spec must be VERIFIED before meta-check.".to_string());
        return (
            true,
            Json::Object(vec![
                ("ok".to_string(), Json::Bool(false)),
                ("logs".to_string(), Json::Array(logs.into_iter().map(Json::Str).collect())),
                ("json_report".to_string(), Json::Null),
            ]),
        );
    }

    let extra_active =
        check_properties || traceability || include_json_report || check_liveness_support || check_reachability;
    let need_vprops = traceability || include_json_report;
    let prop_meta = extract_xry_properties(&resolved_lines);
    let prop_entries: Vec<PropertyEntry> = prop_meta.iter().map(|(_, p, _, _)| p.clone()).collect();

    let mut all_caught = true;
    let mut reach_report: Option<ActionReachReport> = None;
    if check_reachability {
        let mut rep = match check_xry_action_reachability(&fast_cfg, &base_spec, depth) {
            Ok(r) => r,
            Err(e) => return err_from_solve(e),
        };
        // Exit point of the action names (text and --json-out): instances of an indexed action
        // are reported one by one under their public names `a(key)` (Issue #119).
        for name in rep.dead_actions.iter_mut().chain(rep.reachable_actions.iter_mut()) {
            *name = base_spec.public_name(name).to_string();
        }
        if !rep.checked {
            logs.push("[meta] Reachability: skipped (no declared actions or steps=0)".to_string());
        } else if !rep.dead_actions.is_empty() {
            logs.push("[meta] Reachability warnings:".to_string());
            for aname in &rep.dead_actions {
                logs.push(format!(
                    "[meta]   WARN: DEAD ACTION (within {} steps): {aname} never fires",
                    rep.steps
                ));
            }
            all_caught = false;
        } else {
            logs.push(format!(
                "[meta] Reachability: all {} action(s) reachable within {} steps",
                rep.reachable_actions.len(),
                rep.steps
            ));
        }
        reach_report = Some(rep);
    }

    let (mutants_cases, liveness_cases) = generate_xry_mutants(&resolved_lines, check_liveness_support);
    let mutants: Vec<(String, String, bool)> = mutants_cases
        .into_iter()
        .map(|m| (m.label, m.mutated_text, m.allow_redundant))
        .collect();
    let liveness_mutants: Vec<(String, String, bool)> = liveness_cases
        .into_iter()
        .map(|m| (m.label, m.mutated_text, m.allow_redundant))
        .collect();

    if mutants.is_empty() && !(check_properties || check_liveness_support) {
        logs.push(
            "[meta] FAIL: no mutants generated (no rule / assume / trans / action / fairness lines); nothing was shown to matter."
                .to_string(),
        );
        return (
            true,
            Json::Object(vec![
                ("ok".to_string(), Json::Bool(false)),
                ("logs".to_string(), Json::Array(logs.into_iter().map(Json::Str).collect())),
                ("json_report".to_string(), Json::Null),
            ]),
        );
    }

    // Evaluate weakening mutants in parallel
    let weak_outcomes = match parallel_eval(&fast_cfg, mutants.len(), |i, wcfg| {
        run_xry_text_with_depth(wcfg, &mutants[i].1, depth)
    }) {
        Ok(v) => v,
        Err(e) => return err_from_solve(e),
    };

    struct RowOut {
        label: String,
        status: &'static str,
        raw_status: String,
        violated_properties: Vec<String>,
    }

    let mut weakening_rows: Vec<RowOut> = Vec::with_capacity(mutants.len());
    for ((removed, _, _), out) in mutants.iter().zip(weak_outcomes.into_iter()) {
        if out.status == "VIOLATION" {
            let vprops = if need_vprops {
                out.parsed_spec
                    .as_ref()
                    .map(|sp| {
                        identify_violated_properties(
                            sp,
                            &prop_entries,
                            out.trace.as_deref(),
                            out.loop_start,
                        )
                    })
                    .unwrap_or_default()
            } else {
                Vec::new()
            };
            logs.push(format!("[meta] PASS (caught): '{removed}'"));
            weakening_rows.push(RowOut {
                label: removed.clone(),
                status: "CAUGHT",
                raw_status: out.status,
                violated_properties: vprops,
            });
        } else if out.status == "VERIFIED" {
            logs.push(format!(
                "[meta] WARN (redundant or weak check -> VERIFIED): '{removed}'"
            ));
            all_caught = false;
            weakening_rows.push(RowOut {
                label: removed.clone(),
                status: "SURVIVED",
                raw_status: out.status,
                violated_properties: Vec::new(),
            });
        } else {
            logs.push(format!(
                "[meta] UNDECIDED (mutant -> {}; not counted as caught): '{removed}'",
                out.status
            ));
            all_caught = false;
            weakening_rows.push(RowOut {
                label: removed.clone(),
                status: "UNDECIDED",
                raw_status: out.status,
                violated_properties: Vec::new(),
            });
        }
    }

    // Phase 1: Property strengthening & antecedent reachability
    let mut strengthening_rows: Vec<PropertyCheckOutcome> = Vec::new();
    if check_properties {
        let (ant_entries, prop_jobs) =
            generate_xry_prop_jobs(&base_spec, &original_lines, &prop_meta);

        // Run antecedent reachability probes in parallel, report BEFORE prop_jobs (matching mutator.py)
        let ant_results = match parallel_eval(&fast_cfg, ant_entries.len(), |i, wcfg| {
            let (ae_i, _) = &ant_entries[i];
            let (ref trig_ast, _) = base_spec.always_eventuallies[*ae_i];
            check_antecedent_reachability(wcfg, &base_spec, trig_ast, depth)
        }) {
            Ok(v) => v,
            Err(e) => return err_from_solve(e),
        };
        for ((_, entry), (ant_st_raw, ant_raw)) in ant_entries.iter().zip(ant_results.into_iter()) {
            let mut ant_st = ant_st_raw;
            if ant_st == "REACHABLE" {
                logs.push(format!(
                    "[meta] PASS (property non-trivial): '{}: {} [antecedent reachable]'",
                    entry.id, entry.label
                ));
            } else if entry.allow_stronger {
                logs.push(format!(
                    "[meta] STRONGER (allowed): '{}: {} [antecedent unreachable]'",
                    entry.id, entry.label
                ));
                ant_st = "STRONGER_ALLOWED";
            } else if ant_st == "ANTECEDENT_FAILURE" {
                logs.push(format!(
                    "[meta] WARN (antecedent failure -> unreachable trigger): '{}: {}'",
                    entry.id, entry.label
                ));
                all_caught = false;
            } else {
                logs.push(format!(
                    "[meta] UNDECIDED (antecedent -> {ant_raw}): '{}: {}'",
                    entry.id, entry.label
                ));
                all_caught = false;
            }
            strengthening_rows.push(PropertyCheckOutcome {
                prop_id: entry.id.clone(),
                label: format!("{}: {} [antecedent]", entry.id, entry.label),
                kind: "antecedent_reachability".to_string(),
                status: ant_st.to_string(),
                raw_status: ant_raw,
                allow_stronger: entry.allow_stronger,
            });
        }

        // Run strengthening mutants in parallel
        let prop_outcomes = match parallel_eval(&fast_cfg, prop_jobs.len(), |i, wcfg| {
            run_xry_text_with_depth(wcfg, &prop_jobs[i].text, depth)
        }) {
            Ok(v) => v,
            Err(e) => return err_from_solve(e),
        };
        for (job, out) in prop_jobs.into_iter().zip(prop_outcomes.into_iter()) {
            let p_st: &'static str;
            if out.status == "VIOLATION" {
                p_st = "NON_TRIVIAL";
                logs.push(format!("[meta] PASS (property non-trivial): '{}'", job.label));
            } else if out.status == "VERIFIED" {
                if job.entry.allow_stronger {
                    p_st = "STRONGER_ALLOWED";
                    logs.push(format!("[meta] STRONGER (allowed): '{}'", job.label));
                } else {
                    p_st = "STRENGTHENED_SURVIVED";
                    logs.push(format!(
                        "[meta] WARN (strengthened -> VERIFIED; vacuity/redundancy risk): '{}'",
                        job.label
                    ));
                    all_caught = false;
                }
            } else {
                p_st = "INCONCLUSIVE";
                logs.push(format!(
                    "[meta] UNDECIDED (strengthened -> {}): '{}'",
                    out.status, job.label
                ));
                all_caught = false;
            }
            strengthening_rows.push(PropertyCheckOutcome {
                prop_id: job.entry.id,
                label: job.label,
                kind: job.kind.to_string(),
                status: p_st.to_string(),
                raw_status: out.status,
                allow_stronger: job.entry.allow_stronger,
            });
        }
    }

    // Phase 3A: LTL liveness-supporting action checks
    let mut liveness_rows: Vec<RowOut> = Vec::new();
    if check_liveness_support {
        let ae_entries: Vec<(usize, &PropertyEntry)> = prop_entries
            .iter()
            .filter(|p| p.kind == "always_eventually")
            .enumerate()
            .collect();
        if liveness_mutants.is_empty() {
            logs.push("[meta] Liveness support: (no mutable actions found)".to_string());
        } else {
            let liv_outcomes = match parallel_eval(&fast_cfg, liveness_mutants.len(), |i, wcfg| {
                run_xry_text_with_depth(wcfg, &liveness_mutants[i].1, depth)
            }) {
                Ok(v) => v,
                Err(e) => return err_from_solve(e),
            };

            let any_verified = liv_outcomes.iter().any(|o| o.status == "VERIFIED");
            let base_reachable_ae: Vec<(usize, &PropertyEntry)> = if any_verified && !ae_entries.is_empty()
            {
                let base_ant = match parallel_eval(&fast_cfg, ae_entries.len(), |i, wcfg| {
                    let (ae_i, _) = ae_entries[i];
                    let (ref trig_ast, _) = base_spec.always_eventuallies[ae_i];
                    check_antecedent_reachability(wcfg, &base_spec, trig_ast, depth)
                }) {
                    Ok(v) => v,
                    Err(e) => return err_from_solve(e),
                };
                ae_entries
                    .iter()
                    .zip(base_ant)
                    .filter(|&(_, (st, _))| st == "REACHABLE")
                    .map(|(&(ae_i, pe), _)| (ae_i, pe))
                    .collect()
            } else {
                Vec::new()
            };

            for ((lbl, _, allow_r), out) in liveness_mutants.iter().zip(liv_outcomes.into_iter()) {
                if out.status == "VIOLATION" {
                    let vprops = if need_vprops {
                        out.parsed_spec
                            .as_ref()
                            .map(|sp| {
                                identify_violated_properties(
                                    sp,
                                    &prop_entries,
                                    out.trace.as_deref(),
                                    out.loop_start,
                                )
                            })
                            .unwrap_or_default()
                    } else {
                        Vec::new()
                    };
                    logs.push(format!(
                        "[meta] PASS (liveness-supporting action -> VIOLATION): '{lbl}'"
                    ));
                    liveness_rows.push(RowOut {
                        label: lbl.clone(),
                        status: "LIVENESS_REQUIRED",
                        raw_status: out.status,
                        violated_properties: vprops,
                    });
                } else if out.status == "VACUOUS" {
                    logs.push(format!(
                        "[meta] UNDECIDED (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting): '{lbl}'"
                    ));
                    all_caught = false;
                    liveness_rows.push(RowOut {
                        label: lbl.clone(),
                        status: "VACUOUS",
                        raw_status: out.status,
                        violated_properties: Vec::new(),
                    });
                } else if out.status == "VERIFIED" {
                    let mut broken_aes: Vec<String> = Vec::new();
                    if !base_reachable_ae.is_empty() {
                        if let Some(ref m_parsed) = out.parsed_spec {
                            let m_ant_res = match parallel_eval(&fast_cfg, base_reachable_ae.len(), |i, wcfg| {
                                let (ae_i, _) = base_reachable_ae[i];
                                let (ref m_trig, _) = m_parsed.always_eventuallies[ae_i];
                                check_antecedent_reachability(wcfg, m_parsed, m_trig, depth)
                            }) {
                                Ok(v) => v,
                                Err(e) => return err_from_solve(e),
                            };
                            for ((_, pe), (m_ant, _)) in
                                base_reachable_ae.iter().zip(m_ant_res.into_iter())
                            {
                                if m_ant == "ANTECEDENT_FAILURE" {
                                    broken_aes.push(pe.id.clone());
                                }
                            }
                        }
                    }
                    if !broken_aes.is_empty() {
                        logs.push(format!(
                            "[meta] PASS (liveness-supporting action -> trigger unreachable): '{lbl}'"
                        ));
                        liveness_rows.push(RowOut {
                            label: lbl.clone(),
                            status: "LIVENESS_TRIGGER_REQUIRED",
                            raw_status: "VERIFIED (trigger unreachable)".to_string(),
                            violated_properties: if need_vprops { broken_aes } else { Vec::new() },
                        });
                    } else if *allow_r {
                        logs.push(format!("[meta] REDUNDANT (allowed): '{lbl}'"));
                        liveness_rows.push(RowOut {
                            label: lbl.clone(),
                            status: "REDUNDANT_ALLOWED",
                            raw_status: out.status,
                            violated_properties: Vec::new(),
                        });
                    } else {
                        logs.push(format!(
                            "[meta] WARN (liveness-redundant action -> VERIFIED): '{lbl}'"
                        ));
                        all_caught = false;
                        liveness_rows.push(RowOut {
                            label: lbl.clone(),
                            status: "LIVENESS_REDUNDANT",
                            raw_status: out.status,
                            violated_properties: Vec::new(),
                        });
                    }
                } else {
                    logs.push(format!(
                        "[meta] UNDECIDED (liveness-support -> {}): '{lbl}'",
                        out.status
                    ));
                    all_caught = false;
                    liveness_rows.push(RowOut {
                        label: lbl.clone(),
                        status: "INCONCLUSIVE",
                        raw_status: out.status,
                        violated_properties: Vec::new(),
                    });
                }
            }
        }
    }

    if traceability {
        let mut combined: Vec<(String, Vec<String>)> =
            Vec::with_capacity(weakening_rows.len() + liveness_rows.len());
        for r in weakening_rows.iter().chain(liveness_rows.iter()) {
            combined.push((r.label.clone(), r.violated_properties.clone()));
        }
        logs.extend(format_traceability_lines(
            &prop_entries,
            &combined,
            &strengthening_rows,
        ));
    }

    let mut json_report = if include_json_report {
        let mut prot_by_prop: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for p in &prop_entries {
            prot_by_prop.insert(p.id.clone(), Vec::new());
        }
        for r in weakening_rows.iter().chain(liveness_rows.iter()) {
            for pid in &r.violated_properties {
                prot_by_prop
                    .entry(pid.clone())
                    .or_default()
                    .push(r.label.clone());
            }
        }
        let mut st_by_prop: HashMap<&str, Vec<&PropertyCheckOutcome>> = HashMap::new();
        for sr in &strengthening_rows {
            st_by_prop.entry(sr.prop_id.as_str()).or_default().push(sr);
        }
        let prop_json_rows: Vec<Json> = prop_entries
            .iter()
            .map(|p| {
                let checks = st_by_prop.get(p.id.as_str()).map(Vec::as_slice).unwrap_or(&[]);
                let (nt_val, nt_status) = summarize_property_non_triviality(checks);
                let prots = prot_by_prop.get(&p.id).cloned().unwrap_or_default();
                Json::Object(vec![
                    ("id".to_string(), Json::Str(p.id.clone())),
                    ("kind".to_string(), Json::Str(p.kind.clone())),
                    ("label".to_string(), Json::Str(p.label.clone())),
                    ("allow_stronger".to_string(), Json::Bool(p.allow_stronger)),
                    (
                        "protecting_constraints".to_string(),
                        Json::Array(prots.into_iter().map(Json::Str).collect()),
                    ),
                    (
                        "non_trivial".to_string(),
                        nt_val.map(Json::Bool).unwrap_or(Json::Null),
                    ),
                    (
                        "non_trivial_status".to_string(),
                        Json::Str(nt_status.to_string()),
                    ),
                ])
            })
            .collect();

        let weak_json: Vec<Json> = weakening_rows
            .iter()
            .map(|r| {
                Json::Object(vec![
                    ("label".to_string(), Json::Str(r.label.clone())),
                    ("status".to_string(), Json::Str(r.status.to_string())),
                    ("raw_status".to_string(), Json::Str(r.raw_status.clone())),
                    (
                        "violated_properties".to_string(),
                        Json::Array(
                            r.violated_properties
                                .iter()
                                .cloned()
                                .map(Json::Str)
                                .collect(),
                        ),
                    ),
                ])
            })
            .collect();

        let prop_str_json: Vec<Json> = strengthening_rows
            .iter()
            .map(|c| {
                Json::Object(vec![
                    ("prop_id".to_string(), Json::Str(c.prop_id.clone())),
                    ("label".to_string(), Json::Str(c.label.clone())),
                    ("kind".to_string(), Json::Str(c.kind.clone())),
                    ("status".to_string(), Json::Str(c.status.clone())),
                    ("raw_status".to_string(), Json::Str(c.raw_status.clone())),
                    ("allow_stronger".to_string(), Json::Bool(c.allow_stronger)),
                ])
            })
            .collect();

        let liv_json: Vec<Json> = liveness_rows
            .iter()
            .map(|r| {
                Json::Object(vec![
                    ("label".to_string(), Json::Str(r.label.clone())),
                    ("status".to_string(), Json::Str(r.status.to_string())),
                    ("raw_status".to_string(), Json::Str(r.raw_status.clone())),
                    (
                        "violated_properties".to_string(),
                        Json::Array(
                            r.violated_properties
                                .iter()
                                .cloned()
                                .map(Json::Str)
                                .collect(),
                        ),
                    ),
                ])
            })
            .collect();

        Json::Object(vec![
            ("base_status".to_string(), Json::Str(base.status.to_string())),
            (
                "mode".to_string(),
                Json::Str(base_spec.mode.as_str().to_string()),
            ),
            (
                "traceability_scope".to_string(),
                Json::Str("single_counterexample_witness".to_string()),
            ),
            ("properties".to_string(), Json::Array(prop_json_rows)),
            ("weakening_mutants".to_string(), Json::Array(weak_json)),
            (
                "property_strengthening".to_string(),
                Json::Array(prop_str_json),
            ),
            ("liveness_support".to_string(), Json::Array(liv_json)),
            (
                "reachability".to_string(),
                reach_report
                    .as_ref()
                    .map(ActionReachReport::to_json)
                    .unwrap_or(Json::Null),
            ),
        ])
    } else {
        Json::Null
    };
    if let (Some(options @ Json::Object(_)), Json::Object(fields)) = (payload.get("observation"), &mut json_report) {
        let cases = weakening_rows.iter().zip(&mutants).map(|(r, m)| (r.status, m.1.as_str()));
        let observations = crate::cli::meta_obs::classify(options, format!("{}\n", original_lines.join("\n")), None, cases);
        fields.push(("survivor_observations".into(), observations));
    }


    if extra_active && mutants.is_empty() && strengthening_rows.is_empty() && liveness_rows.is_empty() {
        logs.push("[meta] FAIL: no checks executed; nothing was shown to matter.".to_string());
        all_caught = false;
    }

    (
        true,
        Json::Object(vec![
            ("ok".to_string(), Json::Bool(all_caught)),
            (
                "logs".to_string(),
                Json::Array(logs.into_iter().map(Json::Str).collect()),
            ),
            ("json_report".to_string(), json_report),
        ]),
    )
}

pub fn atomic_write_json_file(path: &Path, obj: &Json) -> Result<(), String> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(parent).map_err(|e| format!("cannot create parent dir: {e}"))?;
    }
    let fname = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("report.json");
    let tmp = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
        .join(format!(".tmp_{fname}_{}", std::process::id()));
    let content = format!("{}\n", obj.to_json_string());
    fs::write(&tmp, content.as_bytes()).map_err(|e| format!("cannot write JSON report {}: {e}", path.display()))?;
    fs::rename(&tmp, path).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        format!("cannot replace JSON report {}: {e}", path.display())
    })
}

/// Writes the `--json-out` report, then prints the meta log lines. The lines are built before anything
/// is written, and the report goes first, so neither a report write error nor the memory cap
/// (`mem_cap.rs`) can leave meta results on stdout next to an exit-2 error.
pub fn write_report_then_logs(resp: &Json, json_out: Option<&Path>) -> Result<(), String> {
    let mut text = String::new();
    if let Some(arr) = resp.get("logs").and_then(Json::as_array) {
        for line in arr.iter().filter_map(Json::as_str) {
            text.push_str(line);
            text.push('\n');
        }
    }
    if let (Some(jp), Some(jrep)) = (json_out, resp.get("json_report")) {
        if !matches!(jrep, Json::Null) {
            atomic_write_json_file(jp, jrep)?;
        }
    }
    print!("{text}");
    Ok(())
}

pub fn run_meta_xry_cli(args: &[String]) -> ExitCode {
    let mut cadical = None;
    let mut kernel = None;
    let mut threads = 4usize;
    let mut depth: Option<i64> = None;
    let mut check_properties = false;
    let mut traceability = false;
    let mut json_out: Option<PathBuf> = None;
    let mut check_liveness_support = false;
    let mut check_reachability = false;
    let mut spec_path_str: Option<String> = None;

    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--cadical" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("meta-xry: missing --cadical value");
                    return ExitCode::from(2);
                };
                cadical = Some(PathBuf::from(v));
            }
            "--kernel" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("meta-xry: missing --kernel value");
                    return ExitCode::from(2);
                };
                kernel = Some(PathBuf::from(v));
            }
            "--threads" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("meta-xry: missing --threads value");
                    return ExitCode::from(2);
                };
                match v.parse::<usize>() {
                    Ok(n) if n >= 1 => threads = n,
                    _ => {
                        eprintln!("meta-xry: invalid --threads value {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--depth" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("meta-xry: missing --depth value");
                    return ExitCode::from(2);
                };
                match v.parse::<i64>() {
                    Ok(n) => depth = Some(n),
                    Err(_) => {
                        eprintln!("meta-xry: invalid --depth {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--check-properties" | "--strengthen-properties" => check_properties = true,
            "--traceability" => traceability = true,
            "--json-out" | "--traceability-json" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("meta-xry: missing --json-out value");
                    return ExitCode::from(2);
                };
                json_out = Some(PathBuf::from(v));
            }
            "--check-liveness-support" => check_liveness_support = true,
            "--check-reachability" => check_reachability = true,
            s if s.starts_with('-') => {
                eprintln!("meta-xry: unknown flag {s:?}");
                return ExitCode::from(2);
            }
            s => {
                if spec_path_str.is_some() {
                    eprintln!("meta-xry: unexpected extra argument {s:?}");
                    return ExitCode::from(2);
                }
                spec_path_str = Some(s.to_string());
            }
        }
        i += 1;
    }

    let Some(spec_path) = spec_path_str else {
        eprintln!("Usage: xiryu-forge meta-xry [--depth N] [--check-properties] [--traceability] [--json-out P] [--check-liveness-support] [--check-reachability] <spec.xry>");
        return ExitCode::from(2);
    };
    let sp = PathBuf::from(&spec_path);
    let spec_text = match fs::read_to_string(&sp) {
        Ok(t) => t,
        Err(e) => {
            eprintln!("meta-xry: cannot read {spec_path}: {e}");
            return ExitCode::from(2);
        }
    };
    let base_dir = sp
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .map(|p| p.to_string_lossy().into_owned());
    let source_name = sp
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| spec_path.clone());
    let cfg = match crate::decl::make_cli_solver_config(cadical, kernel, threads) {
        Ok(c) => c,
        Err(m) => {
            eprintln!("meta-xry error: {m}");
            return ExitCode::from(2);
        }
    };

    let payload = Json::Object(vec![
        ("spec_text".to_string(), Json::Str(spec_text)),
        (
            "base_dir".to_string(),
            base_dir.map(Json::Str).unwrap_or(Json::Null),
        ),
        ("source_name".to_string(), Json::Str(source_name)),
        (
            "depth".to_string(),
            depth.map(Json::Int).unwrap_or(Json::Null),
        ),
        (
            "check_properties".to_string(),
            Json::Bool(check_properties),
        ),
        ("traceability".to_string(), Json::Bool(traceability)),
        (
            "include_json_report".to_string(),
            Json::Bool(json_out.is_some()),
        ),
        (
            "check_liveness_support".to_string(),
            Json::Bool(check_liveness_support),
        ),
        (
            "check_reachability".to_string(),
            Json::Bool(check_reachability),
        ),
    ]);

    let (ok_rpc, resp) = handle_meta_xry(&cfg, &payload);
    if !ok_rpc {
        let ekind = resp
            .get("error_kind")
            .and_then(Json::as_str)
            .unwrap_or("error");
        let msg = resp
            .get("message")
            .and_then(Json::as_str)
            .unwrap_or("unknown");
        if ekind == "spec" {
            eprintln!("[xiryu] SPEC ERROR: {msg}");
        } else {
            eprintln!("[xiryu] ERROR: {msg}");
        }
        return ExitCode::from(2);
    }

    if let Err(m) = write_report_then_logs(&resp, json_out.as_deref()) {
        eprintln!("[xiryu] ERROR: {m}");
        return ExitCode::from(2);
    }
    if resp.get("ok").and_then(Json::as_bool) == Some(true) {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_cfg() -> Option<SolverConfig> {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
        let cad_bin = format!("cadical{}", std::env::consts::EXE_SUFFIX);
        let ker_bin = format!("xiryu-kernel{}", std::env::consts::EXE_SUFFIX);
        let cad = std::env::var_os("XIRYU_CADICAL")
            .map(PathBuf::from)
            .filter(|p| p.is_file())
            .or_else(|| {
                std::env::var_os("PATH").and_then(|pv| {
                    std::env::split_paths(&pv)
                        .map(|d| d.join(&cad_bin))
                        .find(|p| p.is_file())
                })
            });
        let ker = [
            repo_root.join(format!("xiryu-kernel/target/release/{ker_bin}")),
            repo_root.join(format!("xiryu-kernel/target/debug/{ker_bin}")),
        ]
        .into_iter()
        .find(|p| p.is_file());
        match (cad, ker) {
            (Some(c), Some(k)) => Some(SolverConfig {
                cadical: c,
                kernel: k,
                threads: 2,
                skip_protocol_check: false,
                cancel: None,
                parent_cancel: None,
            }),
            _ => {
                if std::env::var_os("XIRYU_REQUIRE_CADICAL").is_some()
                    || std::env::var_os("CI").is_some()
                {
                    panic!("cadical or xiryu-kernel binary not found in CI/XIRYU_REQUIRE_CADICAL environment");
                }
                None
            }
        }
    }

    /// Issue #119: a mutant over the size estimate is a SPEC ERROR status (UNDECIDED in meta), stated
    /// in public names; it stops in the parser, before any solver is started.
    #[test]
    fn over_estimate_mutant_is_a_spec_error_status() {
        let cfg = SolverConfig {
            cadical: PathBuf::from("/nonexistent/cadical"),
            kernel: PathBuf::from("/nonexistent/xiryu-kernel"),
            threads: 1,
            skip_protocol_check: true,
            cancel: None,
            parent_cancel: None,
        };
        let big = "mode bmc\nsteps 1\nmap m : 0..1023 -> bool\nmap u : 0..1023 -> bool\n\
                   action set(k in m): true => next.m[k]\nforbid false\n";
        let out = run_xry_text_with_depth(&cfg, big, None).expect("no solver call");
        assert!(out.status.starts_with("SPEC ERROR: "), "{}", out.status);
        assert!(out.status.contains("more than 250000 CNF clauses"), "{}", out.status);
        assert!(!out.status.contains('@'), "{}", out.status);
        assert!(out.trace.is_none() && out.parsed_spec.is_none());
    }

    /// Issue #119: action reachability is decided per instance and reported under public names.
    #[test]
    fn meta_xry_reports_dead_instances_by_public_name() {
        let Some(cfg) = test_cfg() else {
            return;
        };
        let spec = "mode bmc\nsteps 3\nmap locked : alice | bob | carol -> bool = false\nvar busy\n\
                    init not busy\nrule not locked[carol]\n\
                    action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy\n\
                    action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n\
                    forbid locked[alice] and locked[bob]\nforbid locked[carol]\n";
        let payload = Json::Object(vec![
            ("spec_text".to_string(), Json::Str(spec.to_string())),
            ("check_reachability".to_string(), Json::Bool(true)),
            ("include_json_report".to_string(), Json::Bool(true)),
        ]);
        let (ok, resp) = handle_meta_xry(&cfg, &payload);
        assert!(ok, "{resp:?}");
        let reach = resp.get("json_report").and_then(|j| j.get("reachability")).expect("reachability");
        let names = |key: &str| -> Vec<String> {
            reach
                .get(key)
                .and_then(Json::as_array)
                .expect(key)
                .iter()
                .map(|v| v.as_str().unwrap().to_string())
                .collect()
        };
        assert_eq!(names("dead_actions"), ["lock(carol)", "unlock(carol)"]);
        assert_eq!(names("reachable_actions"), ["lock(alice)", "lock(bob)", "unlock(alice)", "unlock(bob)"]);
        let logs: Vec<String> = resp
            .get("logs")
            .and_then(Json::as_array)
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .filter(|l| l.contains("DEAD ACTION"))
            .collect();
        assert_eq!(
            logs,
            [
                "[meta]   WARN: DEAD ACTION (within 3 steps): lock(carol) never fires",
                "[meta]   WARN: DEAD ACTION (within 3 steps): unlock(carol) never fires",
            ]
        );
    }

    #[test]
    fn meta_xry_respects_parent_cancellation() {
        let Some(mut cfg) = test_cfg() else {
            return;
        };
        cfg.cancel = Some(Arc::new(AtomicBool::new(true)));
        let spec = "mode bmc\nsteps 1\nvar a\ninit not a\nrule a -> a\nforbid a\n";
        let payload = Json::Object(vec![("spec_text".to_string(), Json::Str(spec.to_string()))]);
        let (ok, resp) = handle_meta_xry(&cfg, &payload);
        assert!(!ok);
        assert_eq!(
            resp.get("error_kind").and_then(Json::as_str),
            Some("tool")
        );
    }

    #[test]
    fn meta_xry_handles_bmc_properties_traceability_and_liveness() {
        let Some(cfg) = test_cfg() else {
            return;
        };
        let bmc_spec = "\
mode bmc
steps 2
var ok
var err
init ok and not err
rule not (ok and err)
trans not err -> (next.ok <-> not ok) and (next.err <-> err)
forbid err and err
";
        let payload = Json::Object(vec![
            ("spec_text".to_string(), Json::Str(bmc_spec.to_string())),
            ("check_properties".to_string(), Json::Bool(true)),
            ("traceability".to_string(), Json::Bool(true)),
            ("include_json_report".to_string(), Json::Bool(true)),
        ]);
        let (ok_rpc, resp) = handle_meta_xry(&cfg, &payload);
        assert!(ok_rpc, "{resp:?}");
        // `not err -> ...` with initial `ok and not err` makes `rule` or `trans` caught; inspect json_report
        let rep = resp.get("json_report").unwrap();
        assert_eq!(rep.get("base_status").and_then(Json::as_str), Some("VERIFIED"));
        assert!(
            !rep.get("weakening_mutants")
                .and_then(Json::as_array)
                .unwrap()
                .is_empty()
        );
        assert!(
            !rep.get("property_strengthening")
                .and_then(Json::as_array)
                .unwrap()
                .is_empty()
        );

        let ltl_spec = "\
mode ltl_complete
steps 3
var x
init not x
action step: true => next.x
# meta:allow-redundant
action stay: true => (next.x <-> x)
weak_fair step
eventually x
";
        let ltl_payload = Json::Object(vec![
            ("spec_text".to_string(), Json::Str(ltl_spec.to_string())),
            ("check_liveness_support".to_string(), Json::Bool(true)),
            ("check_reachability".to_string(), Json::Bool(true)),
            ("traceability".to_string(), Json::Bool(true)),
            ("include_json_report".to_string(), Json::Bool(true)),
        ]);
        let (ok_rpc2, resp2) = handle_meta_xry(&cfg, &ltl_payload);
        assert!(ok_rpc2, "{resp2:?}");
        assert_eq!(resp2.get("ok").and_then(Json::as_bool), Some(true), "{resp2:?}");
        let j2 = resp2.get("json_report").unwrap();
        assert_eq!(
            j2.get("reachability")
                .and_then(|r| r.get("checked"))
                .and_then(Json::as_bool),
            Some(true)
        );
    }
}
