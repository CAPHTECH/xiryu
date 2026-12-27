//! Thread-parallel Rust mutation auditing engine for declarative `.dsl` specs (`decl-meta`).
//! Orchestrates `xiryu-decl-ir`, Path A (`xiryu-decl-xry`), and Path B (`xiryu-decl-semantics`)
//! while keeping Path A and Path B crate isolation intact. Mirrors `declarative_meta.py` 1-to-1.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use xiryu_decl_ir::ast::{
    DeclError, DeclarativeSchema, DeclarativeSpec, PropertyParam, SourceLine, VarKind, VarValues,
};
use xiryu_decl_ir::expr::{resolve_includes, strip_optional_when};
use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::{
    split_balanced_call, BAG_CLAUSE_KEYWORDS, CLAUSE_KEYWORDS, MAP_CLAUSE_KEYWORDS,
    QUEUE_CLAUSE_KEYWORDS,
};
use xiryu_decl_ir::step_macro_impl::DefaultStepMacroPlanner;
use xiryu_decl_ir::step_macro_spec::{
    StepMacroCallRequest, StepMacroDef, StepMacroExpansion, StepMacroLimits, StepMacroPlanner,
    StepMacroRole, StepMacroStepBody,
};
use xiryu_decl_ir::DeclErrorKind;
use xiryu_decl_semantics::build_semantics;
use xiryu_decl_xry::emit_xry_checked;

use crate::cli::tools::CliErr;
use crate::cnf::{Mode, Spec};
use crate::decl::{
    cross_check_explicit, explore_reachability_b, load_schema_from_payload, make_cli_solver_config,
    sem_object_to_tv, verify_one_decl, CheckParams, DeclRunErr, ExplicitCheck,
    DEFAULT_EXPLICIT_MAX_STATES,
};
use crate::json::Json;
use crate::meta_common::{
    check_antecedent_reachability, extract_negated_group, format_traceability_lines,
    has_allow_redundant_all, has_allow_redundant_decl, has_allow_stronger,
    identify_violated_properties, make_worker_solver_cfg, printable, split_top_level_and,
    split_top_level_imp, strengthen_int_comparisons, summarize_property_non_triviality,
    Mutant, Mutants, PropertyCheckOutcome, PropertyEntry,
};
use crate::meta_origin_impl::DefaultMetaOriginPolicy;
use crate::meta_origin_spec::{
    MetaOriginPolicy, MetaOutcomeKind, MetaRole, MetaTargetCategory, MetaTargetRecord,
    SpecMetaOrigin,
};
use crate::solver::{verify_kernel_protocol, SolveError, SolverConfig};
use crate::tv::validate_translation;
use crate::verify::{verify_spec, VerifyOutput};
use crate::xry_meta::write_report_then_logs;
use crate::xry_parser::parse_xry_spec;

const DEFAULT_REACHABILITY_TIMEOUT_S: f64 = 30.0;
const DEFAULT_MUTANT_TIMEOUT_S: f64 = 60.0;

const CONFIG_FLAG_PREFIXES: &[&str] = &[
    "has_",
    "svc_",
    "cfg_",
    "default_deny_",
    "public_",
    "publicly_",
];
const CONFIG_FLAG_SUFFIXES: &[&str] = &[
    "_enabled",
    "_encrypted",
    "_auth",
    "_tls",
    "_ssl",
    "_private",
    "_public",
    "_healthy",
    "_exposed",
    "_accessible",
    "_present",
];

fn is_config_bool_name(name: &str, is_included: bool) -> bool {
    if CONFIG_FLAG_PREFIXES.iter().any(|p| name.starts_with(p))
        || CONFIG_FLAG_SUFFIXES.iter().any(|s| name.ends_with(s))
    {
        return true;
    }
    is_included
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum AllowMode {
    Scoped,
    All,
}

fn parse_allow_redundant_mode(text: &str) -> Option<AllowMode> {
    if has_allow_redundant_all(text) {
        Some(AllowMode::All)
    } else if has_allow_redundant_decl(text) {
        Some(AllowMode::Scoped)
    } else {
        None
    }
}

fn combine_allow_modes(a: Option<AllowMode>, b: Option<AllowMode>) -> Option<AllowMode> {
    match (a, b) {
        (Some(AllowMode::All), _) | (_, Some(AllowMode::All)) => Some(AllowMode::All),
        (Some(AllowMode::Scoped), _) | (_, Some(AllowMode::Scoped)) => Some(AllowMode::Scoped),
        _ => None,
    }
}

fn allows_mutant_kind(mode: Option<AllowMode>, kind: &str) -> bool {
    match mode {
        Some(AllowMode::All) => true,
        Some(AllowMode::Scoped) => kind != "weaken_guard_drop",
        None => false,
    }
}

fn is_assume_removal_kind(kind: &str) -> bool {
    matches!(kind, "remove_assume" | "remove_rule" | "remove_assume_macro")
}

fn find_clause_spans(body: &str, allowed_kws: &HashSet<&str>) -> Vec<(usize, usize, String)> {
    let mut spans = Vec::new();
    let bytes = body.as_bytes();
    let n = bytes.len();
    let mut depth = 0usize;
    let mut i = 0usize;
    while i < n {
        let b = bytes[i];
        if b == b'(' {
            depth += 1;
            i += 1;
        } else if b == b')' {
            depth = depth.saturating_sub(1);
            i += 1;
        } else if depth == 0 && (b.is_ascii_alphabetic() || b == b'_') {
            let mut j = i;
            while j < n && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                j += 1;
            }
            let word = &body[i..j];
            let prev_ok = i == 0 || body[..i].chars().next_back().is_some_and(char::is_whitespace);
            let next_ok = j < n && body[j..].chars().next().is_some_and(char::is_whitespace);
            if prev_ok && next_ok && allowed_kws.contains(word) {
                spans.push((i, j, word.to_string()));
            }
            i = j;
        } else if !b.is_ascii() {
            let ch = body[i..].chars().next().unwrap();
            i += ch.len_utf8();
        } else {
            i += 1;
        }
    }
    spans
}

fn split_top_level_arrow_imp(text: &str) -> Option<usize> {
    let bytes = text.as_bytes();
    if bytes.len() < 2 {
        return None;
    }
    let mut depth = 0usize;
    let mut i = 0usize;
    while i < bytes.len() - 1 {
        let b = bytes[i];
        if b == b'(' {
            depth += 1;
            i += 1;
        } else if b == b')' {
            depth = depth.saturating_sub(1);
            i += 1;
        } else if depth == 0 && bytes[i..].starts_with(b"=>") {
            return Some(i);
        } else if !b.is_ascii() {
            let ch = text[i..].chars().next().unwrap();
            i += ch.len_utf8();
        } else {
            i += 1;
        }
    }
    None
}

fn is_valid_ident_str(s: &str) -> bool {
    let mut chars = s.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    (first.is_ascii_alphabetic() || first == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn parse_bool_lit_eq(rest: &str) -> Option<(String, bool)> {
    if is_valid_ident_str(rest) {
        return Some((rest.to_string(), true));
    }
    if let Some(after_not) = rest.strip_prefix("not") {
        let ws = after_not.chars().next().is_some_and(char::is_whitespace);
        if ws {
            let ident = after_not.trim_start();
            if is_valid_ident_str(ident) {
                return Some((ident.to_string(), false));
            }
        }
    }
    if let Some(after_bang) = rest.strip_prefix('!') {
        let ident = after_bang.trim_start();
        if is_valid_ident_str(ident) {
            return Some((ident.to_string(), false));
        }
    }
    None
}

fn parse_cfg_eq_int(rest: &str) -> Option<(String, i64)> {
    let (lhs_raw, rhs_raw) = rest.split_once("==")?;
    let lhs = lhs_raw.trim_end();
    let rhs = rhs_raw.trim_start();
    if rhs.is_empty() || !rhs.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let val = rhs.parse::<i64>().ok()?;
    Some((lhs.to_string(), val))
}

fn is_replica_cfg_name(name: &str) -> bool {
    let Some(tail) = name.strip_prefix("cfg_") else {
        return false;
    };
    const SUFFIXES: &[&str] = &[
        "_replicas",
        "_count",
        "_min_available",
        "_pdb_min_available",
    ];
    for suf in SUFFIXES {
        if let Some(mid) = tail.strip_suffix(suf) {
            if !mid.is_empty() && mid.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                return true;
            }
        }
    }
    false
}

fn is_max_unavail_cfg_name(name: &str) -> bool {
    let Some(tail) = name.strip_prefix("cfg_") else {
        return false;
    };
    if let Some(mid) = tail.strip_suffix("_max_unavailable") {
        !mid.is_empty() && mid.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    } else {
        false
    }
}

fn split_head_rest(stripped: &str) -> (&str, &str) {
    let Some(ws_idx) = stripped.find(char::is_whitespace) else {
        return (stripped, "");
    };
    (&stripped[..ws_idx], stripped[ws_idx..].trim())
}

#[derive(Clone)]
struct MutantCase {
    label: String,
    mutated_text: String,
    allow_redundant: bool,
    kind: String,
    assume_target: String,
    line_idx: usize,
    meta_group: Option<String>,
    meta_role: Option<MetaRole>,
}

fn add_decl_mutant(
    mutants: &mut Vec<MutantCase>,
    seen_texts: &mut HashSet<String>,
    label: String,
    mut m_text: String,
    allow_mode: Option<AllowMode>,
    kind: &str,
    assume_target: String,
    line_idx: usize,
) {
    if !seen_texts.insert(m_text.clone()) {
        return;
    }
    // Deduplicate the original edits first to preserve mutation counts and IDs.
    if kind.starts_with("remove_") {
        crate::meta_common::detach_deleted_annotations(&mut m_text, line_idx);
    }
    mutants.push(MutantCase {
        label,
        mutated_text: m_text,
        allow_redundant: allows_mutant_kind(allow_mode, kind),
        kind: kind.to_string(),
        assume_target,
        line_idx,
        meta_group: None,
        meta_role: None,
    });
}

fn decl_replace_line(original_lines: &[&str], idx: usize, new_line: &str) -> String {
    let mut v = Vec::with_capacity(original_lines.len());
    v.extend_from_slice(&original_lines[..idx]);
    v.push(new_line);
    v.extend_from_slice(&original_lines[idx + 1..]);
    format!("{}\n", v.join("\n"))
}

fn decl_delete_line(original_lines: &[&str], idx: usize) -> String {
    let mut v = Vec::with_capacity(original_lines.len().saturating_sub(1));
    v.extend_from_slice(&original_lines[..idx]);
    v.extend_from_slice(&original_lines[idx + 1..]);
    if v.is_empty() {
        "\n".to_string()
    } else {
        format!("{}\n", v.join("\n"))
    }
}

fn mutate_clauses_when(
    schema: &DeclarativeSchema,
    original_lines: &[&str],
    allowed_kws: &HashSet<&str>,
    apply_kw: &str,
    mutants: &mut Vec<MutantCase>,
    seen_texts: &mut HashSet<String>,
    idx: usize,
    loc: &str,
    stripped: &str,
    line_prefix: &str,
    clauses_text: &str,
    allow_mode: Option<AllowMode>,
    is_action: bool,
) {
    let spans = find_clause_spans(clauses_text, allowed_kws);
    if let Some(when_idx) = spans.iter().position(|(_, _, kw)| kw == "when") {
        let (w_start, w_end, _) = spans[when_idx];
        let next_start = spans
            .get(when_idx + 1)
            .map(|s| s.0)
            .unwrap_or(clauses_text.len());
        let when_expr = clauses_text[w_end..next_start].trim();
        if !when_expr.is_empty() && when_expr != "true" {
            let new_clauses = if is_action && spans.len() == 1 {
                format!(
                    "{}when true{}",
                    &clauses_text[..w_start],
                    &clauses_text[next_start..]
                )
            } else {
                let before = clauses_text[..w_start].trim_end();
                let after = clauses_text[next_start..].trim_start();
                if !before.is_empty() && !after.is_empty() {
                    format!("{before} {after}").trim().to_string()
                } else if !before.is_empty() {
                    before.to_string()
                } else {
                    after.to_string()
                }
            };
            let new_line = if new_clauses.is_empty() {
                line_prefix.trim_end().to_string()
            } else {
                format!("{line_prefix} {new_clauses}").trim_end().to_string()
            };
            add_decl_mutant(
                mutants,
                seen_texts,
                format!("{loc}{stripped}  [drop when]"),
                decl_replace_line(original_lines, idx, &new_line),
                allow_mode,
                "weaken_guard_drop",
                String::new(),
                idx,
            );

            let conjuncts = split_top_level_and(when_expr);
            if conjuncts.len() >= 2 {
                for (ci, conj) in conjuncts.iter().enumerate() {
                    let kept: Vec<&str> = conjuncts
                        .iter()
                        .enumerate()
                        .filter(|&(j, _)| j != ci)
                        .map(|(_, s)| s.as_str())
                        .collect();
                    let tail_rest = clauses_text[next_start..].trim_start();
                    let new_cl = format!(
                        "{}when {}{}",
                        &clauses_text[..w_start],
                        kept.join(" and "),
                        if tail_rest.is_empty() {
                            String::new()
                        } else {
                            format!(" {tail_rest}")
                        }
                    );
                    let nl = format!("{line_prefix} {new_cl}").trim_end().to_string();
                    add_decl_mutant(
                        mutants,
                        seen_texts,
                        format!("{loc}{stripped}  [drop guard conjunct: {conj}]"),
                        decl_replace_line(original_lines, idx, &nl),
                        allow_mode,
                        "weaken_guard_conjunct",
                        String::new(),
                        idx,
                    );
                }
            }
        }
    }

    for (sp_idx, (a_start, a_end, kw)) in spans.iter().enumerate() {
        if kw != apply_kw {
            continue;
        }
        let a_next = spans
            .get(sp_idx + 1)
            .map(|s| s.0)
            .unwrap_or(clauses_text.len());
        let apply_call = clauses_text[*a_end..a_next].trim();
        if apply_call.is_empty() {
            continue;
        }
        let dropped_cl = if is_action && spans.len() == 1 {
            format!(
                "{}when true{}",
                &clauses_text[..*a_start],
                &clauses_text[a_next..]
            )
        } else {
            let before_a = clauses_text[..*a_start].trim_end();
            let after_a = clauses_text[a_next..].trim_start();
            if !before_a.is_empty() && !after_a.is_empty() {
                format!("{before_a} {after_a}").trim().to_string()
            } else if !before_a.is_empty() {
                before_a.to_string()
            } else {
                after_a.to_string()
            }
        };
        let dropped_line = if dropped_cl.is_empty() {
            line_prefix.trim_end().to_string()
        } else {
            format!("{line_prefix} {dropped_cl}").trim_end().to_string()
        };
        add_decl_mutant(
            mutants,
            seen_texts,
            format!("{loc}{stripped}  [drop {apply_kw}: {apply_call}]"),
            decl_replace_line(original_lines, idx, &dropped_line),
            allow_mode,
            "drop_apply",
            String::new(),
            idx,
        );

        if let Some((ef_name, ef_args)) = split_balanced_call(apply_call) {
            if let Some(ef_macro) = schema.effect_macros.get(&ef_name) {
                if ef_args.len() == ef_macro.params.len() {
                    for (pi, param) in ef_macro.params.iter().enumerate() {
                        if param.kind != "expr" {
                            continue;
                        }
                        let ph_tok = format!("{{{}}}", param.name);
                        let in_when = ef_macro.clauses.iter().any(|cl_s| {
                            cl_s.contains(&ph_tok) && cl_s.trim_start().starts_with("when ")
                        });
                        let in_do = ef_macro.clauses.iter().any(|cl_s| {
                            cl_s.contains(&ph_tok) && format!(" {cl_s}").contains("do ")
                        });
                        if !in_when || in_do {
                            continue;
                        }
                        let e_arg = ef_args[pi].trim();
                        if e_arg.is_empty() || e_arg == "true" {
                            continue;
                        }
                        let mut true_args = ef_args.clone();
                        true_args[pi] = "true".to_string();
                        let true_call = format!("{ef_name}({})", true_args.join(", "));
                        let tail_a = clauses_text[a_next..].trim_start();
                        let new_cl_true = format!(
                            "{}{apply_kw} {true_call}{}",
                            &clauses_text[..*a_start],
                            if tail_a.is_empty() {
                                String::new()
                            } else {
                                format!(" {tail_a}")
                            }
                        );
                        add_decl_mutant(
                            mutants,
                            seen_texts,
                            format!("{loc}{stripped}  [weaken {apply_kw} guard: {e_arg} -> true]"),
                            decl_replace_line(
                                original_lines,
                                idx,
                                format!("{line_prefix} {new_cl_true}").trim_end(),
                            ),
                            allow_mode,
                            "weaken_guard_drop",
                            String::new(),
                            idx,
                        );
                        let e_conjs = split_top_level_and(e_arg);
                        if e_conjs.len() >= 2 {
                            for (ci, conj) in e_conjs.iter().enumerate() {
                                let kept_e: Vec<&str> = e_conjs
                                    .iter()
                                    .enumerate()
                                    .filter(|&(j, _)| j != ci)
                                    .map(|(_, s)| s.as_str())
                                    .collect();
                                let mut conj_args = ef_args.clone();
                                conj_args[pi] = kept_e.join(" and ");
                                let conj_call = format!("{ef_name}({})", conj_args.join(", "));
                                let new_cl_conj = format!(
                                    "{}{apply_kw} {conj_call}{}",
                                    &clauses_text[..*a_start],
                                    if tail_a.is_empty() {
                                        String::new()
                                    } else {
                                        format!(" {tail_a}")
                                    }
                                );
                                add_decl_mutant(
                                    mutants,
                                    seen_texts,
                                    format!(
                                        "{loc}{stripped}  [drop {apply_kw} guard conjunct: {conj}]"
                                    ),
                                    decl_replace_line(
                                        original_lines,
                                        idx,
                                        format!("{line_prefix} {new_cl_conj}").trim_end(),
                                    ),
                                    allow_mode,
                                    "weaken_guard_conjunct",
                                    String::new(),
                                    idx,
                                );
                            }
                        }
                    }
                }
            }
        }
    }
}

fn collect_ascii_idents(text: &str, out: &mut HashSet<String>) {
    let bytes = text.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b.is_ascii_alphabetic() || b == b'_' {
            let start = i;
            i += 1;
            while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
            }
            out.insert(text[start..i].to_string());
        } else {
            i += 1;
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn build_decl_allowed_clause_kws<'a>(schema: &'a DeclarativeSchema) -> (HashSet<&'a str>, &'a str) {
    let mut allowed_kws: HashSet<&'a str> = HashSet::new();
    for &k in CLAUSE_KEYWORDS {
        if k != "havoc" && k != "apply" {
            allowed_kws.insert(k);
        }
    }
    if schema.features.queues {
        for &k in QUEUE_CLAUSE_KEYWORDS {
            allowed_kws.insert(k);
        }
    }
    if schema.features.bags {
        for &k in BAG_CLAUSE_KEYWORDS {
            allowed_kws.insert(k);
        }
    }
    if schema.features.maps {
        for &k in MAP_CLAUSE_KEYWORDS {
            allowed_kws.insert(k);
        }
    }
    let apply_kw = schema
        .keywords
        .get("apply")
        .map(String::as_str)
        .unwrap_or("apply");
    allowed_kws.insert(apply_kw);
    if let Some(hk) = schema.keywords.get("havoc") {
        allowed_kws.insert(hk.as_str());
    }
    (allowed_kws, apply_kw)
}

struct DeclStepMacroCtx {
    defs: Vec<StepMacroDef>,
    limits: StepMacroLimits,
    used_idents: HashSet<String>,
    bv_counter: usize,
}

impl DeclStepMacroCtx {
    fn new(schema: &DeclarativeSchema, original_lines: &[&str]) -> Self {
        let mut defs: Vec<StepMacroDef> = schema.step_macros.values().cloned().collect();
        defs.sort_by(|a, b| a.name.cmp(&b.name));
        let mut used_idents: HashSet<String> = HashSet::new();
        if !defs.is_empty() {
            for line in original_lines {
                collect_ascii_idents(line, &mut used_idents);
            }
            for k in schema.expr_macros.keys() {
                used_idents.insert(k.clone());
            }
            for kw in schema.keywords.values() {
                used_idents.insert(kw.clone());
            }
            for def in &defs {
                for st in &def.steps {
                    if let StepMacroStepBody::Leaf { ref clauses } = st.body {
                        collect_ascii_idents(clauses, &mut used_idents);
                    }
                }
            }
        }
        let limits = StepMacroLimits {
            max_step_macros: schema.limits.max_step_macros,
            max_steps_per_macro: schema.limits.max_steps_per_macro,
            max_step_macro_depth: schema.limits.max_step_macro_depth,
            max_expanded_steps_per_sequence: schema.limits.max_sequence_steps,
        };
        Self {
            defs,
            limits,
            used_idents,
            bv_counter: 0,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn expand_call(
        &mut self,
        schema: &DeclarativeSchema,
        states: &[String],
        seq_name: &str,
        call_label: &str,
        call_raw: &str,
        file: &Option<String>,
        line_no: usize,
    ) -> Option<StepMacroExpansion> {
        let (macro_name, args) = split_balanced_call(call_raw.trim())?;
        let req = StepMacroCallRequest {
            sequence_name: seq_name.to_string(),
            call_label: call_label.to_string(),
            macro_name,
            args,
            sequence_enabled: schema.features.sequences,
            existing_step_labels: HashSet::new(),
            source_file: file.clone(),
            source_line: Some(line_no),
            frontend_origin: None,
        };
        let mut alloc_fresh = || loop {
            let name = format!("_smmeta{}", self.bv_counter);
            self.bv_counter += 1;
            if self.used_idents.insert(name.clone()) {
                return name;
            }
        };
        let sm_planner = DefaultStepMacroPlanner;
        let mut resolve_meta_arg =
            |_mname: &str, param: &PropertyParam, raw_arg: &str| -> Result<String, DeclError> {
                if param.kind == "state_or_flag" {
                    if let Some(st_name) = raw_arg.strip_prefix("state:") {
                        return Ok(format!("(state == {st_name})"));
                    }
                    if let Some(fl_name) = raw_arg.strip_prefix("flag:") {
                        return Ok(fl_name.to_string());
                    }
                    if states.iter().any(|s| s == raw_arg) {
                        return Ok(format!("(state == {raw_arg})"));
                    }
                }
                Ok(raw_arg.to_string())
            };
        sm_planner
            .expand_call_validated(
                &self.defs,
                &req,
                &self.limits,
                &mut alloc_fresh,
                &mut resolve_meta_arg,
            )
            .ok()
    }
}

fn normalize_inline_step_clauses(raw: &str) -> String {
    raw.split(['\r', '\n'])
        .map(str::trim)
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

fn wrap_sequence_replacement(
    original_lines: &[&str],
    idx: usize,
    inline_prefix: &str,
    inline_suffix: &str,
    replacement_block: &str,
) -> String {
    if inline_prefix.is_empty() && inline_suffix.is_empty() {
        decl_replace_line(original_lines, idx, replacement_block)
    } else if replacement_block.contains('\n') {
        let wrapped = format!("{inline_prefix}\n{replacement_block}\n{inline_suffix}");
        decl_replace_line(original_lines, idx, &wrapped)
    } else {
        let wrapped = format!("{inline_prefix}{replacement_block}{inline_suffix}");
        decl_replace_line(original_lines, idx, &wrapped)
    }
}

fn disable_step_replacement(
    lbl: &str,
    body: &str,
    indent: &str,
    allowed_kws: &HashSet<&str>,
) -> Option<(&'static str, String)> {
    let trimmed = body.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Some(arrow_pos) = split_top_level_arrow_imp(trimmed) {
        let guard_s = trimmed[..arrow_pos].trim();
        let eff_s = trimmed[arrow_pos + 2..].trim();
        if guard_s == "false" {
            return None;
        }
        Some((
            "guard -> false",
            format!("{indent}step {lbl}: false => {eff_s}"),
        ))
    } else {
        let spans = find_clause_spans(trimmed, allowed_kws);
        if let Some(when_idx) = spans.iter().position(|(_, _, kw)| kw == "when") {
            let (ws, we, _) = spans[when_idx];
            let nx = spans.get(when_idx + 1).map(|s| s.0).unwrap_or(trimmed.len());
            if trimmed[we..nx].trim() == "false" {
                return None;
            }
            let new_cl = format!(
                "{}when false {}",
                &trimmed[..ws],
                trimmed[nx..].trim_start()
            )
            .trim()
            .to_string();
            Some(("disable transition", format!("{indent}step {lbl}: {new_cl}")))
        } else {
            Some((
                "disable transition",
                format!("{indent}step {lbl}: when false {trimmed}"),
            ))
        }
    }
}

fn mutate_sequence_entry(
    schema: &DeclarativeSchema,
    states: &[String],
    original_lines: &[&str],
    allowed_kws: &HashSet<&str>,
    apply_kw: &str,
    step_macro_ctx: &mut DeclStepMacroCtx,
    mutants: &mut Vec<MutantCase>,
    seen_texts: &mut HashSet<String>,
    idx: usize,
    file: &Option<String>,
    line_no: usize,
    loc: &str,
    seq_name: &str,
    inner_line: &str,
    inline_prefix: &str,
    inline_suffix: &str,
    line_allow_mode: Option<AllowMode>,
) {
    if inner_line.is_empty() {
        return;
    }
    let has_wrapper = !inline_prefix.is_empty() || !inline_suffix.is_empty();
    let wrap_mutated = |replacement_block: &str| -> String {
        wrap_sequence_replacement(original_lines, idx, inline_prefix, inline_suffix, replacement_block)
    };

    let (eword, erest) = split_head_rest(inner_line);
    if eword == "step" {
        if let Some((lbl_raw, body_raw)) = erest.split_once(':') {
            let lbl = lbl_raw.trim();
            let body = body_raw.trim();
            let local_lines = [inner_line];
            let (target_lines, target_idx): (&[&str], usize) = if has_wrapper {
                (&local_lines, 0)
            } else {
                (original_lines, idx)
            };
            let mut local_muts: Vec<MutantCase> = Vec::new();
            let mut local_seen: HashSet<String> = HashSet::new();
            let (out_muts, out_seen): (&mut Vec<MutantCase>, &mut HashSet<String>) =
                if has_wrapper {
                    (&mut local_muts, &mut local_seen)
                } else {
                    (&mut *mutants, &mut *seen_texts)
                };
            let before_len = out_muts.len();
            if let Some(arrow_pos) = split_top_level_arrow_imp(body) {
                let guard_s = body[..arrow_pos].trim();
                let eff_s = body[arrow_pos + 2..].trim();
                if !guard_s.is_empty() && guard_s != "true" {
                    add_decl_mutant(
                        out_muts,
                        out_seen,
                        format!("{loc}{inner_line}  [guard -> true]"),
                        decl_replace_line(
                            target_lines,
                            target_idx,
                            &format!("step {lbl}: true => {eff_s}"),
                        ),
                        line_allow_mode,
                        "weaken_guard_drop",
                        String::new(),
                        idx,
                    );
                    let conjuncts = split_top_level_and(guard_s);
                    if conjuncts.len() >= 2 {
                        for (ci, conj) in conjuncts.iter().enumerate() {
                            let kept: Vec<&str> = conjuncts
                                .iter()
                                .enumerate()
                                .filter(|&(j, _)| j != ci)
                                .map(|(_, s)| s.as_str())
                                .collect();
                            add_decl_mutant(
                                out_muts,
                                out_seen,
                                format!("{loc}{inner_line}  [drop guard conjunct: {conj}]"),
                                decl_replace_line(
                                    target_lines,
                                    target_idx,
                                    &format!("step {lbl}: {} => {eff_s}", kept.join(" and ")),
                                ),
                                line_allow_mode,
                                "weaken_guard_conjunct",
                                String::new(),
                                idx,
                            );
                        }
                    }
                }
            } else if !body.is_empty() {
                let pfx = format!("step {lbl}:");
                mutate_clauses_when(
                    schema,
                    target_lines,
                    allowed_kws,
                    apply_kw,
                    out_muts,
                    out_seen,
                    target_idx,
                    loc,
                    inner_line,
                    &pfx,
                    body,
                    line_allow_mode,
                    true,
                );
            }
            if has_wrapper {
                for mut lm in local_muts {
                    let replacement_block = lm.mutated_text.trim_end_matches('\n');
                    let full_text = wrap_mutated(replacement_block);
                    if !seen_texts.insert(full_text.clone()) {
                        continue;
                    }
                    lm.mutated_text = full_text;
                    lm.line_idx = idx;
                    lm.meta_group = Some(format!("sequence:{seq_name}"));
                    mutants.push(lm);
                }
            } else {
                for m in &mut mutants[before_len..] {
                    m.meta_group = Some(format!("sequence:{seq_name}"));
                }
            }
        }
    } else if eword == "apply" {
        if let Some((lbl_raw, call_raw)) = erest.split_once(':') {
            let call_label = lbl_raw.trim();
            if let Some(expanded) = step_macro_ctx.expand_call(
                schema,
                states,
                seq_name,
                call_label,
                call_raw,
                file,
                line_no,
            ) {
                let normalized_clauses: Vec<String> = expanded
                    .steps
                    .iter()
                    .map(|x| normalize_inline_step_clauses(&x.clauses))
                    .collect();
                let rendered_steps: Vec<String> = expanded
                        .steps
                        .iter()
                        .zip(normalized_clauses.iter())
                        .map(|(x, clauses)| format!("  step {}: {clauses}", x.label))
                        .collect();
                    let rendered_refs: Vec<&str> =
                        rendered_steps.iter().map(String::as_str).collect();
                    for (si, (es, clauses)) in expanded
                        .steps
                        .iter()
                        .zip(normalized_clauses.iter())
                        .enumerate()
                    {
                        let mut local_muts: Vec<MutantCase> = Vec::new();
                        let mut local_seen: HashSet<String> = HashSet::new();
                        let step_strip = rendered_steps[si].trim();
                        if let Some(arrow_pos) = split_top_level_arrow_imp(clauses) {
                            let guard_s = clauses[..arrow_pos].trim();
                            let eff_s = clauses[arrow_pos + 2..].trim();
                            if !guard_s.is_empty() && guard_s != "true" {
                                add_decl_mutant(
                                    &mut local_muts,
                                    &mut local_seen,
                                    format!("{loc}{step_strip}  [guard -> true]"),
                                    decl_replace_line(
                                        &rendered_refs,
                                        si,
                                        &format!("  step {}: true => {eff_s}", es.label),
                                    ),
                                    line_allow_mode,
                                    "weaken_guard_drop",
                                    String::new(),
                                    idx,
                                );
                                let conjuncts = split_top_level_and(guard_s);
                                if conjuncts.len() >= 2 {
                                    for (ci, conj) in conjuncts.iter().enumerate() {
                                        let kept: Vec<&str> = conjuncts
                                            .iter()
                                            .enumerate()
                                            .filter(|&(j, _)| j != ci)
                                            .map(|(_, s)| s.as_str())
                                            .collect();
                                        add_decl_mutant(
                                            &mut local_muts,
                                            &mut local_seen,
                                            format!(
                                                "{loc}{step_strip}  [drop guard conjunct: {conj}]"
                                            ),
                                            decl_replace_line(
                                                &rendered_refs,
                                                si,
                                                &format!(
                                                    "  step {}: {} => {eff_s}",
                                                    es.label,
                                                    kept.join(" and ")
                                                ),
                                            ),
                                            line_allow_mode,
                                            "weaken_guard_conjunct",
                                            String::new(),
                                            idx,
                                        );
                                    }
                                }
                            }
                        } else if !clauses.trim().is_empty() {
                            let pfx = format!("  step {}:", es.label);
                            mutate_clauses_when(
                                schema,
                                &rendered_refs,
                                allowed_kws,
                                apply_kw,
                                &mut local_muts,
                                &mut local_seen,
                                si,
                                loc,
                                step_strip,
                                &pfx,
                                clauses,
                                line_allow_mode,
                                true,
                            );
                        }
                        let m_role = match es.role {
                            StepMacroRole::Synthetic => MetaRole::Synthetic,
                            StepMacroRole::User => MetaRole::User,
                        };
                        for lm in local_muts {
                            let replacement_block = lm.mutated_text.trim_end_matches('\n');
                            let full_text = wrap_mutated(replacement_block);
                            if !seen_texts.insert(full_text.clone()) {
                                continue;
                            }
                            mutants.push(MutantCase {
                                label: lm.label,
                                mutated_text: full_text,
                                allow_redundant: lm.allow_redundant,
                                kind: lm.kind,
                                assume_target: lm.assume_target,
                                line_idx: idx,
                                meta_group: Some(es.group_id.clone()),
                                meta_role: Some(m_role),
                            });
                        }
                    }
            }
        }
    }
}

fn generate_decl_mutants(
    schema: &DeclarativeSchema,
    decl_spec: &DeclarativeSpec,
    resolved_lines: &[SourceLine],
    root_source_name: Option<&str>,
) -> Vec<MutantCase> {
    let original_lines: Vec<&str> = resolved_lines.iter().map(|sl| sl.text.as_str()).collect();
    let mut mutants = Vec::new();
    let mut seen_texts: HashSet<String> = HashSet::new();

    let (allowed_kws, apply_kw) = build_decl_allowed_clause_kws(schema);

    let mut block_depth: isize = 0;
    let mut in_sequence: Option<String> = None;
    let mut step_macro_ctx = DeclStepMacroCtx::new(schema, &original_lines);
    let mut pending_allow_mode: Option<AllowMode> = None;

    for (idx, sl) in resolved_lines.iter().enumerate() {
        let raw = &sl.text;
        let (code_part, comment_part) = match raw.find('#') {
            Some(hi) => (&raw[..hi], &raw[hi..]),
            None => (raw.as_str(), ""),
        };
        let stripped = code_part.trim();
        if stripped.is_empty() && comment_part.is_empty() {
            pending_allow_mode = None;
            continue;
        }
        if stripped.is_empty() {
            pending_allow_mode =
                combine_allow_modes(pending_allow_mode, parse_allow_redundant_mode(comment_part));
            continue;
        }
        if block_depth > 0 {
            let line_allow_mode =
                combine_allow_modes(pending_allow_mode, parse_allow_redundant_mode(comment_part));
            pending_allow_mode = None;
            let opens = stripped.matches('{').count() as isize;
            let closes = stripped.matches('}').count() as isize;
            let next_depth = (block_depth + opens - closes).max(0);
            if let Some(seq_name) = in_sequence.clone() {
                let (inner_line, inline_prefix, inline_suffix) = if next_depth == 0 {
                    if let Some(rb) = code_part.find('}') {
                        let inner_raw = &code_part[..rb];
                        let trimmed = inner_raw.trim();
                        if trimmed.is_empty() {
                            ("", "", "")
                        } else {
                            let lead = inner_raw.len() - inner_raw.trim_start().len();
                            let start = lead;
                            let end = start + trimmed.len();
                            (trimmed, &code_part[..start], &code_part[end..])
                        }
                    } else {
                        (stripped.split('}').next().unwrap_or("").trim(), "", "")
                    }
                } else {
                    (stripped, "", "")
                };
                if !inner_line.is_empty() {
                    let loc = match sl.file {
                        Some(ref f) => format!("{f}:{}: ", sl.line_no),
                        None => String::new(),
                    };
                    mutate_sequence_entry(
                        schema,
                        &decl_spec.states,
                        &original_lines,
                        &allowed_kws,
                        apply_kw,
                        &mut step_macro_ctx,
                        &mut mutants,
                        &mut seen_texts,
                        idx,
                        &sl.file,
                        sl.line_no,
                        &loc,
                        &seq_name,
                        inner_line,
                        inline_prefix,
                        inline_suffix,
                        line_allow_mode,
                    );
                }
            }
            block_depth = next_depth;
            if block_depth == 0 {
                in_sequence = None;
            }
            continue;
        }
        let line_allow_mode =
            combine_allow_modes(pending_allow_mode, parse_allow_redundant_mode(comment_part));
        pending_allow_mode = None;

        let (head, rest) = split_head_rest(stripped);
        let canon = schema.surface_to_canonical.get(head).map(String::as_str);

        if matches!(canon, Some("pool" | "struct" | "map" | "type" | "sequence")) {
            let opens = rest.matches('{').count() as isize;
            let closes = rest.matches('}').count() as isize;
            if opens > closes {
                block_depth = opens - closes;
                if canon == Some("sequence") {
                    let sname = rest.split('{').next().unwrap_or("").trim();
                    if !sname.is_empty() {
                        in_sequence = Some(sname.to_string());
                        if let Some(lb) = code_part.find('{') {
                            let inner_raw = &code_part[lb + 1..];
                            let inner_line = inner_raw.trim();
                            if !inner_line.is_empty() {
                                let inner_lead = inner_raw.len() - inner_raw.trim_start().len();
                                let inner_start = lb + 1 + inner_lead;
                                let inner_end = inner_start + inner_line.len();
                                let loc = match sl.file {
                                    Some(ref f) => format!("{f}:{}: ", sl.line_no),
                                    None => String::new(),
                                };
                                mutate_sequence_entry(
                                    schema,
                                    &decl_spec.states,
                                    &original_lines,
                                    &allowed_kws,
                                    apply_kw,
                                    &mut step_macro_ctx,
                                    &mut mutants,
                                    &mut seen_texts,
                                    idx,
                                    &sl.file,
                                    sl.line_no,
                                    &loc,
                                    sname,
                                    inner_line,
                                    &code_part[..inner_start],
                                    &code_part[inner_end..],
                                    line_allow_mode,
                                );
                            }
                        }
                    }
                }
            } else if canon == Some("sequence") && opens > 0 && opens == closes {
                let sname = rest.split('{').next().unwrap_or("").trim();
                if let (false, Some(lb), Some(rb)) =
                    (sname.is_empty(), code_part.find('{'), code_part.rfind('}'))
                {
                    if rb > lb {
                        let inner_raw = &code_part[lb + 1..rb];
                        let inner_line = inner_raw.trim();
                        if !inner_line.is_empty() {
                            let inner_lead = inner_raw.len() - inner_raw.trim_start().len();
                            let inner_start = lb + 1 + inner_lead;
                            let inner_end = inner_start + inner_line.len();
                            let loc = match sl.file {
                                Some(ref f) => format!("{f}:{}: ", sl.line_no),
                                None => String::new(),
                            };
                            mutate_sequence_entry(
                                schema,
                                &decl_spec.states,
                                &original_lines,
                                &allowed_kws,
                                apply_kw,
                                &mut step_macro_ctx,
                                &mut mutants,
                                &mut seen_texts,
                                idx,
                                &sl.file,
                                sl.line_no,
                                &loc,
                                sname,
                                inner_line,
                                &code_part[..inner_start],
                                &code_part[inner_end..],
                                line_allow_mode,
                            );
                        }
                    }
                }
            }
            continue;
        }

        let loc = match sl.file {
            Some(ref f) => format!("{f}:{}: ", sl.line_no),
            None => String::new(),
        };
        let is_included = match (sl.file.as_deref(), root_source_name) {
            (Some(f), Some(r)) => f != r,
            (Some(_), None) => true,
            (None, _) => false,
        };

        if canon == Some("transition") {
            if let Some((hdr, after_colon)) = rest.split_once(':') {
                if let Some((src_part, after_arrow)) = after_colon.split_once("->") {
                    let after_trim = after_arrow.trim();
                    if !after_trim.is_empty() {
                        let (dst, tail) = split_head_rest(after_trim);
                        let mut prefix = format!("{head} {}: {} -> {dst}", hdr.trim(), src_part.trim());
                        if tail == "by" || tail.starts_with("by ") || tail.starts_with("by\t") {
                            let after_by = tail[2..].trim();
                            let by_spans = find_clause_spans(after_by, &allowed_kws);
                            if let Some(first_sp) = by_spans.first() {
                                let role_part = after_by[..first_sp.0].trim();
                                let clauses_text = after_by[first_sp.0..].trim();
                                prefix = format!("{prefix} by {role_part}");
                                mutate_clauses_when(
                                    schema,
                                    &original_lines,
                                    &allowed_kws,
                                    apply_kw,
                                    &mut mutants,
                                    &mut seen_texts,
                                    idx,
                                    &loc,
                                    stripped,
                                    &prefix,
                                    clauses_text,
                                    line_allow_mode,
                                    false,
                                );
                            }
                        } else if !tail.is_empty() {
                            mutate_clauses_when(
                                schema,
                                &original_lines,
                                &allowed_kws,
                                apply_kw,
                                &mut mutants,
                                &mut seen_texts,
                                idx,
                                &loc,
                                stripped,
                                &prefix,
                                tail,
                                line_allow_mode,
                                false,
                            );
                        }
                    }
                    continue;
                }
            }
        }

        if canon == Some("action") {
            if let Some((hdr, body)) = rest.split_once(':') {
                if let Some(arrow_pos) = split_top_level_arrow_imp(body) {
                    let guard_s = body[..arrow_pos].trim();
                    let eff_s = body[arrow_pos + 2..].trim();
                    if !guard_s.is_empty() && guard_s != "true" {
                        add_decl_mutant(
                            &mut mutants,
                            &mut seen_texts,
                            format!("{loc}{stripped}  [guard -> true]"),
                            decl_replace_line(
                                &original_lines,
                                idx,
                                &format!("{head} {}: true => {eff_s}", hdr.trim()),
                            ),
                            line_allow_mode,
                            "weaken_guard_drop",
                            String::new(),
                            idx,
                        );
                        let conjuncts = split_top_level_and(guard_s);
                        if conjuncts.len() >= 2 {
                            for (ci, conj) in conjuncts.iter().enumerate() {
                                let kept: Vec<&str> = conjuncts
                                    .iter()
                                    .enumerate()
                                    .filter(|&(j, _)| j != ci)
                                    .map(|(_, s)| s.as_str())
                                    .collect();
                                add_decl_mutant(
                                    &mut mutants,
                                    &mut seen_texts,
                                    format!("{loc}{stripped}  [drop guard conjunct: {conj}]"),
                                    decl_replace_line(
                                        &original_lines,
                                        idx,
                                        &format!(
                                            "{head} {}: {} => {eff_s}",
                                            hdr.trim(),
                                            kept.join(" and ")
                                        ),
                                    ),
                                    line_allow_mode,
                                    "weaken_guard_conjunct",
                                    String::new(),
                                    idx,
                                );
                            }
                        }
                    }
                } else {
                    let clauses_text = body.trim();
                    if !clauses_text.is_empty() {
                        let pfx = format!("{head} {}:", hdr.trim());
                        mutate_clauses_when(
                            schema,
                            &original_lines,
                            &allowed_kws,
                            apply_kw,
                            &mut mutants,
                            &mut seen_texts,
                            idx,
                            &loc,
                            stripped,
                            &pfx,
                            clauses_text,
                            line_allow_mode,
                            true,
                        );
                    }
                }
                continue;
            }
        }

        let is_rule_alias =
            canon == Some("rule") || (canon == Some("assume") && head == "rule");
        if matches!(
            canon,
            Some("deny" | "assume" | "rule" | "fair" | "weak_fair" | "strong_fair")
        ) {
            let c_str = canon.unwrap();
            let tag = if is_rule_alias { "rule" } else { c_str };
            let target = if matches!(c_str, "assume" | "rule") {
                head.to_string()
            } else {
                String::new()
            };
            add_decl_mutant(
                &mut mutants,
                &mut seen_texts,
                format!("{loc}{stripped}  [remove {tag}]"),
                decl_delete_line(&original_lines, idx),
                line_allow_mode,
                &format!("remove_{tag}"),
                target,
                idx,
            );
        }

        if canon.is_none() {
            if let Some(pm) = schema.properties.get(head) {
                if pm.kind == "assume" {
                    add_decl_mutant(
                        &mut mutants,
                        &mut seen_texts,
                        format!("{loc}{stripped}  [remove assume macro {head}]"),
                        decl_delete_line(&original_lines, idx),
                        line_allow_mode,
                        "remove_assume_macro",
                        format!("assume macro {head}"),
                        idx,
                    );
                    continue;
                }
            }
        }

        if matches!(canon, Some("assume" | "rule" | "init")) && !rest.is_empty() {
            if let Some((vname, is_pos)) = parse_bool_lit_eq(rest) {
                if let Some(&vidx) = decl_spec.decl_idx_by_domain.get(&vname) {
                    let vdecl = &decl_spec.decls[vidx];
                    if matches!(vdecl.kind, VarKind::Var | VarKind::Flag)
                        && !vdecl.is_internal
                        && is_config_bool_name(&vname, is_included)
                    {
                        let allow_init_flip = canon != Some("init")
                            || vdecl.kind == VarKind::Var
                            || !schema.features.flags_init_false;
                        if allow_init_flip {
                            let flipped = if is_pos {
                                format!("{head} not {vname}")
                            } else {
                                format!("{head} {vname}")
                            };
                            add_decl_mutant(
                                &mut mutants,
                                &mut seen_texts,
                                format!("{loc}{stripped}  [flip config: {vname}]"),
                                decl_replace_line(&original_lines, idx, &flipped),
                                line_allow_mode,
                                "degrade_config_bool",
                                String::new(),
                                idx,
                            );
                        }
                    }
                }
            } else if matches!(canon, Some("assume" | "rule")) {
                if let Some((vname, val)) = parse_cfg_eq_int(rest) {
                    if is_replica_cfg_name(&vname) {
                        if let Some(&vidx) = decl_spec.decl_idx_by_domain.get(&vname) {
                            let vdecl = &decl_spec.decls[vidx];
                            if matches!(vdecl.kind, VarKind::Int | VarKind::Counter) && val >= 1 {
                                if let VarValues::Ints(ref ivs) = vdecl.values {
                                    if ivs.contains(&(val - 1)) {
                                        add_decl_mutant(
                                            &mut mutants,
                                            &mut seen_texts,
                                            format!("{loc}{stripped}  [degrade {vname}: {val} -> {}]", val - 1),
                                            decl_replace_line(&original_lines, idx, &format!("{head} {vname} == {}", val - 1)),
                                            line_allow_mode,
                                            "degrade_config_replicas",
                                            String::new(),
                                            idx,
                                        );
                                    }
                                }
                            }
                        }
                    } else if is_max_unavail_cfg_name(&vname) {
                        if let Some(&vidx) = decl_spec.decl_idx_by_domain.get(&vname) {
                            let vdecl = &decl_spec.decls[vidx];
                            if matches!(vdecl.kind, VarKind::Int | VarKind::Counter) {
                                if let VarValues::Ints(ref ivs) = vdecl.values {
                                    if ivs.contains(&(val + 1)) {
                                        add_decl_mutant(
                                            &mut mutants,
                                            &mut seen_texts,
                                            format!("{loc}{stripped}  [degrade {vname}: {val} -> {}]", val + 1),
                                            decl_replace_line(&original_lines, idx, &format!("{head} {vname} == {}", val + 1)),
                                            line_allow_mode,
                                            "degrade_config_max_unavailable",
                                            String::new(),
                                            idx,
                                        );
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    mutants
}

#[derive(Clone)]
struct DeclPropSource {
    entry: PropertyEntry,
    line_idx: Option<usize>,
    head: String,
    rest: String,
    macro_kind: &'static str,
}

fn extract_declarative_properties(
    schema: &DeclarativeSchema,
    decl_spec: &DeclarativeSpec,
    resolved_lines: &[SourceLine],
) -> Vec<DeclPropSource> {
    let mut raw_forbids: Vec<(usize, String, String, bool)> = Vec::new();
    let mut raw_ev: Vec<(usize, String, String, bool)> = Vec::new();
    let mut raw_ae: Vec<(usize, String, String, bool)> = Vec::new();
    let mut macro_props: Vec<(&str, usize, String, String, bool)> = Vec::new();

    let mut block_depth: isize = 0;
    let mut pending_stronger = false;

    for (idx, sl) in resolved_lines.iter().enumerate() {
        let raw = &sl.text;
        let (code_part, comment_part) = match raw.find('#') {
            Some(hi) => (&raw[..hi], &raw[hi..]),
            None => (raw.as_str(), ""),
        };
        let stripped = code_part.trim();
        if block_depth > 0 {
            pending_stronger = false;
            let opens = stripped.matches('{').count() as isize;
            let closes = stripped.matches('}').count() as isize;
            block_depth = (block_depth + opens - closes).max(0);
            continue;
        }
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

        let (head, rest) = split_head_rest(stripped);
        let canon = schema.surface_to_canonical.get(head).map(String::as_str);
        if matches!(canon, Some("pool" | "struct" | "map" | "type" | "sequence")) {
            let opens = rest.matches('{').count() as isize;
            let closes = rest.matches('}').count() as isize;
            if opens > closes {
                block_depth = opens - closes;
            }
            continue;
        }
        match canon {
            Some("forbid") => raw_forbids.push((idx, head.to_string(), rest.to_string(), allow_s)),
            Some("eventually") => raw_ev.push((idx, head.to_string(), rest.to_string(), allow_s)),
            Some("always_eventually") => {
                raw_ae.push((idx, head.to_string(), rest.to_string(), allow_s))
            }
            None => {
                if let Some(pm) = schema.properties.get(head) {
                    if matches!(
                        pm.kind.as_str(),
                        "forbid" | "eventually" | "always_eventually"
                    ) {
                        macro_props.push((
                            pm.kind.as_str(),
                            idx,
                            head.to_string(),
                            rest.to_string(),
                            allow_s,
                        ));
                    }
                }
            }
            _ => {}
        }
    }

    let mut out = Vec::new();
    let mut f_idx = 0usize;
    if decl_spec.mode == "bmc" || decl_spec.mode == "induction" {
        for d_expr in &schema.defaults_forbids {
            out.push(DeclPropSource {
                entry: PropertyEntry {
                    id: format!("F{}", f_idx + 1),
                    kind: "forbid".to_string(),
                    index: f_idx,
                    label: format!("default {d_expr}"),
                    allow_stronger: false,
                },
                line_idx: None,
                head: String::new(),
                rest: d_expr.clone(),
                macro_kind: "default_forbid",
            });
            f_idx += 1;
        }
    }
    for (lidx, head, rest, allow_s) in raw_forbids {
        out.push(DeclPropSource {
            entry: PropertyEntry {
                id: format!("F{}", f_idx + 1),
                kind: "forbid".to_string(),
                index: f_idx,
                label: format!("{head} {rest}"),
                allow_stronger: allow_s,
            },
            line_idx: Some(lidx),
            head,
            rest,
            macro_kind: "forbid",
        });
        f_idx += 1;
    }
    for (mk, lidx, head, rest, allow_s) in &macro_props {
        if *mk == "forbid" {
            out.push(DeclPropSource {
                entry: PropertyEntry {
                    id: format!("F{}", f_idx + 1),
                    kind: "forbid".to_string(),
                    index: f_idx,
                    label: format!("{head} {rest}").trim().to_string(),
                    allow_stronger: *allow_s,
                },
                line_idx: Some(*lidx),
                head: head.clone(),
                rest: rest.clone(),
                macro_kind: "macro_forbid",
            });
            f_idx += 1;
        }
    }

    let mut e_idx = 0usize;
    for (lidx, head, rest, allow_s) in raw_ev {
        out.push(DeclPropSource {
            entry: PropertyEntry {
                id: format!("E{}", e_idx + 1),
                kind: "eventually".to_string(),
                index: e_idx,
                label: format!("{head} {rest}"),
                allow_stronger: allow_s,
            },
            line_idx: Some(lidx),
            head,
            rest,
            macro_kind: "eventually",
        });
        e_idx += 1;
    }
    for (mk, lidx, head, rest, allow_s) in &macro_props {
        if *mk == "eventually" {
            out.push(DeclPropSource {
                entry: PropertyEntry {
                    id: format!("E{}", e_idx + 1),
                    kind: "eventually".to_string(),
                    index: e_idx,
                    label: format!("{head} {rest}").trim().to_string(),
                    allow_stronger: *allow_s,
                },
                line_idx: Some(*lidx),
                head: head.clone(),
                rest: rest.clone(),
                macro_kind: "macro_eventually",
            });
            e_idx += 1;
        }
    }

    let mut ae_idx = 0usize;
    for (lidx, head, rest, allow_s) in raw_ae {
        out.push(DeclPropSource {
            entry: PropertyEntry {
                id: format!("AE{}", ae_idx + 1),
                kind: "always_eventually".to_string(),
                index: ae_idx,
                label: format!("{head} {rest}"),
                allow_stronger: allow_s,
            },
            line_idx: Some(lidx),
            head,
            rest,
            macro_kind: "always_eventually",
        });
        ae_idx += 1;
    }
    for (mk, lidx, head, rest, allow_s) in &macro_props {
        if *mk == "always_eventually" {
            out.push(DeclPropSource {
                entry: PropertyEntry {
                    id: format!("AE{}", ae_idx + 1),
                    kind: "always_eventually".to_string(),
                    index: ae_idx,
                    label: format!("{head} {rest}").trim().to_string(),
                    allow_stronger: *allow_s,
                },
                line_idx: Some(*lidx),
                head: head.clone(),
                rest: rest.clone(),
                macro_kind: "macro_always_eventually",
            });
            ae_idx += 1;
        }
    }
    out
}

fn generate_decl_prop_strengthening_mutants(
    schema: &DeclarativeSchema,
    decl_spec: &DeclarativeSpec,
    resolved_lines: &[SourceLine],
    prop_sources: &[DeclPropSource],
) -> Vec<(DeclPropSource, &'static str, String, MutantCase)> {
    let original_lines: Vec<&str> = resolved_lines.iter().map(|sl| sl.text.as_str()).collect();
    let mut int_domains: HashMap<String, (i64, i64)> = HashMap::new();
    for vd in &decl_spec.decls {
        if matches!(vd.kind, VarKind::Int | VarKind::Counter) && !vd.is_internal {
            if let VarValues::Ints(ref ivs) = vd.values {
                if let (Some(&lo), Some(&hi)) = (ivs.iter().min(), ivs.iter().max()) {
                    int_domains.insert(vd.domain_name.clone(), (lo, hi));
                }
            }
        }
    }

    let mut cases = Vec::new();
    let mut seen_texts: HashSet<String> = HashSet::new();

    let mut add_case = |ps: &DeclPropSource, kind: &'static str, lbl: String, new_line: String| {
        let Some(lidx) = ps.line_idx else {
            return;
        };
        let mut v = Vec::with_capacity(original_lines.len());
        v.extend_from_slice(&original_lines[..lidx]);
        v.push(&new_line);
        v.extend_from_slice(&original_lines[lidx + 1..]);
        let m_text = format!("{}\n", v.join("\n"));
        if !seen_texts.insert(m_text.clone()) {
            return;
        }
        let mc = MutantCase {
            label: lbl.clone(),
            mutated_text: m_text,
            allow_redundant: ps.entry.allow_stronger,
            kind: kind.to_string(),
            assume_target: String::new(),
            line_idx: lidx,
            meta_group: None,
            meta_role: None,
        };
        cases.push((ps.clone(), kind, lbl, mc));
    };

    for ps in prop_sources {
        if ps.line_idx.is_none() {
            continue;
        }
        let ent = &ps.entry;
        match ps.macro_kind {
            "forbid" => {
                let conjs = split_top_level_and(&ps.rest);
                if conjs.len() >= 2 {
                    for c in conjs {
                        add_case(
                            ps,
                            "conjunct_split",
                            format!("{} ({}) [strengthen conjunct: {} {c}]", ent.id, ent.label, ps.head),
                            format!("{} {c}", ps.head),
                        );
                    }
                }
                for (desc, mut_e) in strengthen_int_comparisons(&ps.rest, &int_domains, false) {
                    add_case(
                        ps,
                        "int_boundary",
                        format!("{} ({}) [{desc}]", ent.id, ent.label),
                        format!("{} {mut_e}", ps.head),
                    );
                }
            }
            "macro_forbid" => {
                let pm = &schema.properties[&ps.head];
                let (body_main, tail_when) = if pm.optional_when {
                    let (bm, ws) = strip_optional_when(&ps.rest);
                    let tw = if ws == "true" {
                        String::new()
                    } else {
                        format!(" when {ws}")
                    };
                    if ws != "true" {
                        add_case(
                            ps,
                            "drop_when",
                            format!("{} ({}) [drop when]", ent.id, ent.label),
                            format!("{} {bm}", ps.head).trim().to_string(),
                        );
                        let w_conjs = split_top_level_and(&ws);
                        if w_conjs.len() >= 2 {
                            for (ci, wc) in w_conjs.iter().enumerate() {
                                let kept: Vec<&str> = w_conjs
                                    .iter()
                                    .enumerate()
                                    .filter(|&(j, _)| j != ci)
                                    .map(|(_, s)| s.as_str())
                                    .collect();
                                add_case(
                                    ps,
                                    "conjunct_split",
                                    format!(
                                        "{} ({}) [drop when conjunct: {wc}]",
                                        ent.id, ent.label
                                    ),
                                    format!("{} {bm} when {}", ps.head, kept.join(" and ")),
                                );
                            }
                        }
                        for (desc, mut_w) in strengthen_int_comparisons(&ws, &int_domains, false) {
                            add_case(
                                ps,
                                "int_boundary",
                                format!("{} ({}) [{desc}]", ent.id, ent.label),
                                format!("{} {bm} when {mut_w}", ps.head),
                            );
                        }
                    }
                    (bm, tw)
                } else {
                    (ps.rest.clone(), String::new())
                };
                if pm.params.len() == 1 && pm.params[0].kind == "expr" {
                    let pname = &pm.params[0].name;
                    let expr_tpl = pm.expr.trim();
                    let forbid_p1 = format!("{{{pname}}}");
                    let forbid_p2 = format!("({{{pname}}})");
                    let forbid_p3 = format!("({{{pname}}}) and ({{when}})");
                    let inv_p1 = format!("not ({{{pname}}})");
                    let inv_p2 = format!("(not ({{{pname}}})) and ({{when}})");
                    if expr_tpl == forbid_p1 || expr_tpl == forbid_p2 || expr_tpl == forbid_p3 {
                        let conjs = split_top_level_and(&body_main);
                        if conjs.len() >= 2 {
                            for c in conjs {
                                add_case(
                                    ps,
                                    "conjunct_split",
                                    format!(
                                        "{} ({}) [strengthen conjunct: {} {c}{tail_when}]",
                                        ent.id, ent.label, ps.head
                                    ),
                                    format!("{} {c}{tail_when}", ps.head),
                                );
                            }
                        }
                        for (desc, mut_e) in
                            strengthen_int_comparisons(&body_main, &int_domains, false)
                        {
                            add_case(
                                ps,
                                "int_boundary",
                                format!("{} ({}) [{desc}]", ent.id, ent.label),
                                format!("{} {mut_e}{tail_when}", ps.head),
                            );
                        }
                    } else if expr_tpl == inv_p1 || expr_tpl == inv_p2 {
                        if let Some((lhs_p, rhs_q)) = split_top_level_imp(&body_main) {
                            add_case(
                                ps,
                                "invariant_split",
                                format!(
                                    "{} ({}) [check antecedent reachable: {lhs_p}]",
                                    ent.id, ent.label
                                ),
                                format!("{} not ({lhs_p}){tail_when}", ps.head),
                            );
                            add_case(
                                ps,
                                "invariant_split",
                                format!(
                                    "{} ({}) [strengthen to: {} {rhs_q}{tail_when}]",
                                    ent.id, ent.label, ps.head
                                ),
                                format!("{} {rhs_q}{tail_when}", ps.head),
                            );
                        } else if let Some(neg_inner) = extract_negated_group(&body_main) {
                            let conjs = split_top_level_and(&neg_inner);
                            if conjs.len() >= 2 {
                                for c in conjs {
                                    add_case(
                                        ps,
                                        "conjunct_split",
                                        format!(
                                            "{} ({}) [strengthen conjunct: {} not ({c}){tail_when}]",
                                            ent.id, ent.label, ps.head
                                        ),
                                        format!("{} not ({c}){tail_when}", ps.head),
                                    );
                                }
                            }
                        }
                        for (desc, mut_e) in
                            strengthen_int_comparisons(&body_main, &int_domains, true)
                        {
                            add_case(
                                ps,
                                "int_boundary",
                                format!("{} ({}) [{desc}]", ent.id, ent.label),
                                format!("{} {mut_e}{tail_when}", ps.head),
                            );
                        }
                    }
                }
            }
            "always_eventually" => {
                if let Some((t_str, g_str)) = split_top_level_imp(&ps.rest) {
                    let t_conjs = split_top_level_and(&t_str);
                    if t_conjs.len() >= 2 {
                        for (ci, tc) in t_conjs.iter().enumerate() {
                            let kept: Vec<&str> = t_conjs
                                .iter()
                                .enumerate()
                                .filter(|&(j, _)| j != ci)
                                .map(|(_, s)| s.as_str())
                                .collect();
                            add_case(
                                ps,
                                "trigger_weaken",
                                format!(
                                    "{} ({}) [drop trigger conjunct: {tc}]",
                                    ent.id, ent.label
                                ),
                                format!("{} {} -> {g_str}", ps.head, kept.join(" and ")),
                            );
                        }
                    }
                }
            }
            "macro_always_eventually" => {
                let pm = &schema.properties[&ps.head];
                let (body_main, tail_when) = if pm.optional_when {
                    let (bm, ws) = strip_optional_when(&ps.rest);
                    let tw = if ws == "true" {
                        String::new()
                    } else {
                        format!(" when {ws}")
                    };
                    (bm, tw)
                } else {
                    (ps.rest.clone(), String::new())
                };
                if pm.params.len() == 2 && pm.params[0].kind == "expr" {
                    if let Some((t_str, g_str)) = split_top_level_imp(&body_main) {
                        let t_conjs = split_top_level_and(&t_str);
                        if t_conjs.len() >= 2 {
                            for (ci, tc) in t_conjs.iter().enumerate() {
                                let kept: Vec<&str> = t_conjs
                                    .iter()
                                    .enumerate()
                                    .filter(|&(j, _)| j != ci)
                                    .map(|(_, s)| s.as_str())
                                    .collect();
                                add_case(
                                    ps,
                                    "trigger_weaken",
                                    format!(
                                        "{} ({}) [drop trigger conjunct: {tc}]",
                                        ent.id, ent.label
                                    ),
                                    format!(
                                        "{} {} -> {g_str}{tail_when}",
                                        ps.head,
                                        kept.join(" and ")
                                    ),
                                );
                            }
                        }
                    }
                }
            }
            _ => {}
        }
    }

    cases
}

#[allow(clippy::too_many_arguments)]
fn mutate_sequence_step_liveness_support(
    schema: &DeclarativeSchema,
    states: &[String],
    original_lines: &[&str],
    allowed_kws: &HashSet<&str>,
    step_macro_ctx: &mut DeclStepMacroCtx,
    mutants: &mut Vec<MutantCase>,
    seen_texts: &mut HashSet<String>,
    idx: usize,
    file: &Option<String>,
    line_no: usize,
    loc: &str,
    seq_name: &str,
    inner_line: &str,
    inline_prefix: &str,
    inline_suffix: &str,
    allow_mode: Option<AllowMode>,
) {
    let is_allowed = allows_mutant_kind(allow_mode, "disable_transition");
    let (eword, erest) = split_head_rest(inner_line);
    if eword == "step" {
        let Some((lbl_raw, body_raw)) = erest.split_once(':') else {
            return;
        };
        let lbl = lbl_raw.trim();
        let Some((desc, replacement_step)) =
            disable_step_replacement(lbl, body_raw, "", allowed_kws)
        else {
            return;
        };
        let m_text = wrap_sequence_replacement(
            original_lines,
            idx,
            inline_prefix,
            inline_suffix,
            &replacement_step,
        );
        if !seen_texts.insert(m_text.clone()) {
            return;
        }
        mutants.push(MutantCase {
            label: format!("{loc}{inner_line}  [{desc}]"),
            mutated_text: m_text,
            allow_redundant: is_allowed,
            kind: "disable_transition".to_string(),
            assume_target: String::new(),
            line_idx: idx,
            meta_group: Some(format!("sequence:{seq_name}")),
            meta_role: None,
        });
    } else if eword == "apply" {
        let Some((lbl_raw, call_raw)) = erest.split_once(':') else {
            return;
        };
        let call_label = lbl_raw.trim();
        let Some(expanded) = step_macro_ctx.expand_call(
            schema,
            states,
            seq_name,
            call_label,
            call_raw,
            file,
            line_no,
        ) else {
            return;
        };
        let normalized_clauses: Vec<String> = expanded
            .steps
            .iter()
            .map(|x| normalize_inline_step_clauses(&x.clauses))
            .collect();
        let rendered_steps: Vec<String> = expanded
            .steps
            .iter()
            .zip(normalized_clauses.iter())
            .map(|(x, clauses)| format!("  step {}: {clauses}", x.label))
            .collect();
        let rendered_refs: Vec<&str> = rendered_steps.iter().map(String::as_str).collect();
        for (si, (es, clauses)) in expanded
            .steps
            .iter()
            .zip(normalized_clauses.iter())
            .enumerate()
        {
            let Some((desc, replacement_line)) =
                disable_step_replacement(&es.label, clauses, "  ", allowed_kws)
            else {
                continue;
            };
            let replacement_block = decl_replace_line(&rendered_refs, si, &replacement_line);
            let m_text = wrap_sequence_replacement(
                original_lines,
                idx,
                inline_prefix,
                inline_suffix,
                replacement_block.trim_end_matches('\n'),
            );
            if !seen_texts.insert(m_text.clone()) {
                continue;
            }
            let m_role = match es.role {
                StepMacroRole::Synthetic => MetaRole::Synthetic,
                StepMacroRole::User => MetaRole::User,
            };
            let step_strip = rendered_steps[si].trim();
            mutants.push(MutantCase {
                label: format!("{loc}{step_strip}  [{desc}]"),
                mutated_text: m_text,
                allow_redundant: is_allowed,
                kind: "disable_transition".to_string(),
                assume_target: String::new(),
                line_idx: idx,
                meta_group: Some(es.group_id.clone()),
                meta_role: Some(m_role),
            });
        }
    }
}

fn generate_decl_liveness_support_mutants(
    schema: &DeclarativeSchema,
    states: &[String],
    resolved_lines: &[SourceLine],
) -> Vec<MutantCase> {
    let original_lines: Vec<&str> = resolved_lines.iter().map(|sl| sl.text.as_str()).collect();
    let mut mutants = Vec::new();
    let mut seen_texts: HashSet<String> = HashSet::new();

    let (allowed_kws, _apply_kw) = build_decl_allowed_clause_kws(schema);
    let mut step_macro_ctx = DeclStepMacroCtx::new(schema, &original_lines);

    let mut block_depth: isize = 0;
    let mut in_seq: Option<String> = None;
    let mut pending_allow: Option<AllowMode> = None;

    for (idx, sl) in resolved_lines.iter().enumerate() {
        let raw = &sl.text;
        let (code_part, comment_part) = match raw.find('#') {
            Some(hi) => (&raw[..hi], &raw[hi..]),
            None => (raw.as_str(), ""),
        };
        let stripped = code_part.trim();
        if block_depth > 0 {
            if stripped.is_empty() {
                if in_seq.is_some() {
                    pending_allow = if comment_part.is_empty() {
                        None
                    } else {
                        combine_allow_modes(
                            pending_allow,
                            parse_allow_redundant_mode(comment_part),
                        )
                    };
                } else {
                    pending_allow = None;
                }
                continue;
            }
            let line_allow =
                combine_allow_modes(pending_allow, parse_allow_redundant_mode(comment_part));
            pending_allow = None;
            let opens = stripped.matches('{').count() as isize;
            let closes = stripped.matches('}').count() as isize;
            let next_depth = (block_depth + opens - closes).max(0);
            if let Some(seq_name) = in_seq.clone() {
                let (inner_line, inline_prefix, inline_suffix) = if next_depth == 0 {
                    if let Some(rb) = code_part.find('}') {
                        let inner_raw = &code_part[..rb];
                        let trimmed = inner_raw.trim();
                        if trimmed.is_empty() {
                            ("", "", "")
                        } else {
                            let start = inner_raw.len() - inner_raw.trim_start().len();
                            let end = start + trimmed.len();
                            (trimmed, &code_part[..start], &code_part[end..])
                        }
                    } else {
                        (stripped.split('}').next().unwrap_or("").trim(), "", "")
                    }
                } else {
                    (stripped, "", "")
                };
                if !inner_line.is_empty() {
                    let loc = match sl.file {
                        Some(ref f) => format!("{f}:{}: ", sl.line_no),
                        None => String::new(),
                    };
                    mutate_sequence_step_liveness_support(
                        schema,
                        states,
                        &original_lines,
                        &allowed_kws,
                        &mut step_macro_ctx,
                        &mut mutants,
                        &mut seen_texts,
                        idx,
                        &sl.file,
                        sl.line_no,
                        &loc,
                        &seq_name,
                        inner_line,
                        inline_prefix,
                        inline_suffix,
                        line_allow,
                    );
                }
            }
            block_depth = next_depth;
            if block_depth == 0 {
                in_seq = None;
                pending_allow = None;
            }
            continue;
        }
        if stripped.is_empty() && comment_part.is_empty() {
            pending_allow = None;
            continue;
        }
        if stripped.is_empty() {
            pending_allow =
                combine_allow_modes(pending_allow, parse_allow_redundant_mode(comment_part));
            continue;
        }
        let allow_mode = combine_allow_modes(pending_allow, parse_allow_redundant_mode(comment_part));
        pending_allow = None;

        let (head, rest) = split_head_rest(stripped);
        let canon = schema.surface_to_canonical.get(head).map(String::as_str);
        if matches!(canon, Some("pool" | "struct" | "map" | "type" | "sequence")) {
            let opens = rest.matches('{').count() as isize;
            let closes = rest.matches('}').count() as isize;
            if opens > closes {
                block_depth = opens - closes;
                if canon == Some("sequence") {
                    let sname = rest.split('{').next().unwrap_or("").trim();
                    if !sname.is_empty() {
                        in_seq = Some(sname.to_string());
                        if let Some(lb) = code_part.find('{') {
                            let inner_raw = &code_part[lb + 1..];
                            let inner_line = inner_raw.trim();
                            if !inner_line.is_empty() {
                                let inner_lead = inner_raw.len() - inner_raw.trim_start().len();
                                let inner_start = lb + 1 + inner_lead;
                                let inner_end = inner_start + inner_line.len();
                                let loc = match sl.file {
                                    Some(ref f) => format!("{f}:{}: ", sl.line_no),
                                    None => String::new(),
                                };
                                mutate_sequence_step_liveness_support(
                                    schema,
                                    states,
                                    &original_lines,
                                    &allowed_kws,
                                    &mut step_macro_ctx,
                                    &mut mutants,
                                    &mut seen_texts,
                                    idx,
                                    &sl.file,
                                    sl.line_no,
                                    &loc,
                                    sname,
                                    inner_line,
                                    &code_part[..inner_start],
                                    &code_part[inner_end..],
                                    allow_mode,
                                );
                            }
                        }
                    }
                }
            } else if canon == Some("sequence") && opens > 0 && opens == closes {
                let sname = rest.split('{').next().unwrap_or("").trim();
                if let (false, Some(lb), Some(rb)) =
                    (sname.is_empty(), code_part.find('{'), code_part.rfind('}'))
                {
                    if rb > lb {
                        let inner_raw = &code_part[lb + 1..rb];
                        let inner_line = inner_raw.trim();
                        if !inner_line.is_empty() {
                            let inner_lead = inner_raw.len() - inner_raw.trim_start().len();
                            let inner_start = lb + 1 + inner_lead;
                            let inner_end = inner_start + inner_line.len();
                            let loc = match sl.file {
                                Some(ref f) => format!("{f}:{}: ", sl.line_no),
                                None => String::new(),
                            };
                            mutate_sequence_step_liveness_support(
                                schema,
                                states,
                                &original_lines,
                                &allowed_kws,
                                &mut step_macro_ctx,
                                &mut mutants,
                                &mut seen_texts,
                                idx,
                                &sl.file,
                                sl.line_no,
                                &loc,
                                sname,
                                inner_line,
                                &code_part[..inner_start],
                                &code_part[inner_end..],
                                allow_mode,
                            );
                        }
                    }
                }
            }
            continue;
        }

        let loc = match sl.file {
            Some(ref f) => format!("{f}:{}: ", sl.line_no),
            None => String::new(),
        };
        let is_allowed = allows_mutant_kind(allow_mode, "disable_transition");

        let mut push_mut = |lbl: String, new_line: String| {
            let mut v = Vec::with_capacity(original_lines.len());
            v.extend_from_slice(&original_lines[..idx]);
            v.push(&new_line);
            v.extend_from_slice(&original_lines[idx + 1..]);
            let m_text = format!("{}\n", v.join("\n"));
            if !seen_texts.insert(m_text.clone()) {
                return;
            }
            mutants.push(MutantCase {
                label: lbl,
                mutated_text: m_text,
                allow_redundant: is_allowed,
                kind: "disable_transition".to_string(),
                assume_target: String::new(),
                line_idx: idx,
                meta_group: None,
                meta_role: None,
            });
        };

        if canon == Some("transition") {
            if let Some((hdr, after_colon)) = rest.split_once(':') {
                if let Some((src_part, after_arrow)) = after_colon.split_once("->") {
                    let after_trim = after_arrow.trim();
                    if after_trim.is_empty() {
                        continue;
                    }
                    let (dst, tail) = split_head_rest(after_trim);
                    let mut prefix = format!("{head} {}: {} -> {dst}", hdr.trim(), src_part.trim());
                    let mut clauses_text = tail.to_string();
                    if tail == "by" || tail.starts_with("by ") || tail.starts_with("by\t") {
                        let after_by = tail[2..].trim();
                        let by_spans = find_clause_spans(after_by, &allowed_kws);
                        if let Some(first_sp) = by_spans.first() {
                            prefix = format!("{prefix} by {}", after_by[..first_sp.0].trim());
                            clauses_text = after_by[first_sp.0..].trim().to_string();
                        } else {
                            prefix = format!("{prefix} by {after_by}");
                            clauses_text.clear();
                        }
                    }
                    let spans = find_clause_spans(&clauses_text, &allowed_kws);
                    if let Some(when_idx) = spans.iter().position(|(_, _, kw)| kw == "when") {
                        let (ws, we, _) = spans[when_idx];
                        let nx = spans.get(when_idx + 1).map(|s| s.0).unwrap_or(clauses_text.len());
                        if clauses_text[we..nx].trim() == "false" {
                            continue;
                        }
                        let new_cl = format!(
                            "{}when false {}",
                            &clauses_text[..ws],
                            clauses_text[nx..].trim_start()
                        )
                        .trim()
                        .to_string();
                        push_mut(
                            format!("{loc}{stripped}  [disable transition]"),
                            format!("{prefix} {new_cl}"),
                        );
                    } else {
                        let new_line = if clauses_text.is_empty() {
                            format!("{prefix} when false")
                        } else {
                            format!("{prefix} when false {clauses_text}")
                        };
                        push_mut(
                            format!("{loc}{stripped}  [disable transition]"),
                            new_line,
                        );
                    }
                }
            }
        } else if canon == Some("action") {
            if let Some((hdr, body)) = rest.split_once(':') {
                if let Some(arrow_pos) = split_top_level_arrow_imp(body) {
                    let guard_s = body[..arrow_pos].trim();
                    let eff_s = body[arrow_pos + 2..].trim();
                    if guard_s != "false" {
                        push_mut(
                            format!("{loc}{stripped}  [guard -> false]"),
                            format!("{head} {}: false => {eff_s}", hdr.trim()),
                        );
                    }
                }
            }
        }
    }
    mutants
}

struct MutantOutcome {
    case: MutantCase,
    status: &'static str,
    raw_status: String,
    detail: String,
    violated_properties: Vec<String>,
    parsed_xry: Option<Spec>,
}

fn verify_single_mutant(
    cfg: &SolverConfig,
    schema: &DeclarativeSchema,
    case: &MutantCase,
    source_name: &str,
    escalate_bound: Option<usize>,
    verify_tv: bool,
    prop_entries: Option<&[PropertyEntry]>,
    reference_timeout_s: Option<f64>,
    max_states: usize,
) -> Result<MutantOutcome, DeclRunErr> {
    let opts = ParseOptions {
        base_dir: None,
        source_name: Some(source_name),
        ..Default::default()
    };
    let m_decl = match parse_declarative_spec(schema, &case.mutated_text, &opts) {
        Ok(d) => d,
        Err(e) => {
            if e.kind == DeclErrorKind::Spec {
                return Ok(MutantOutcome {
                    case: case.clone(),
                    status: "INCONCLUSIVE",
                    raw_status: format!("SPEC ERROR: {}", e.message),
                    detail: String::new(),
                    violated_properties: Vec::new(),
                    parsed_xry: None,
                });
            }
            return Err(DeclRunErr::from_decl(e));
        }
    };

    let xry_text = match emit_xry_checked(&m_decl) {
        Ok(t) => t,
        Err(e) if e.kind == DeclErrorKind::Spec => {
            return Ok(MutantOutcome {
                case: case.clone(),
                status: "INCONCLUSIVE",
                raw_status: format!("SPEC ERROR: {}", e.message),
                detail: String::new(),
                violated_properties: Vec::new(),
                parsed_xry: None,
            });
        }
        Err(e) => return Err(DeclRunErr::from_decl(e)),
    };
    let parsed_xry = parse_xry_spec(&xry_text).map_err(DeclRunErr::Spec)?;
    let sem_obj = build_semantics(&m_decl).map_err(DeclRunErr::from_decl)?;
    let (mut sem_base, _) = sem_object_to_tv(&sem_obj).map_err(DeclRunErr::Tool)?;

    if verify_tv {
        run_mutant_tv_and_check(cfg, &sem_base, &parsed_xry, &case.label, &schema.name)?;
    }

    let (pipe_res, final_steps): (VerifyOutput, usize) =
        if let Some(esc) = escalate_bound.filter(|_| m_decl.mode == "induction" || m_decl.mode == "ltl_complete")
        {
            let start_st = m_decl.steps.max(if m_decl.mode == "ltl_complete" { 1 } else { 0 });
            let end_st = start_st.max(esc);
            let mut last_res: Option<VerifyOutput> = None;
            let mut last_st = start_st;
            for cur in start_st..=end_st {
                last_st = cur;
                let mut stepped = parsed_xry.clone();
                stepped.steps = cur;
                let r = verify_spec(cfg, &stepped).map_err(|e| match e {
                    SolveError::Solver(m) => DeclRunErr::Solver(m),
                    SolveError::Tool(m) => DeclRunErr::Tool(m),
                })?;
                let retry = (r.status == "INCONCLUSIVE"
                    || (r.status == "VACUOUS" && r.phase == "fair_run"))
                    && cur < end_st;
                last_res = Some(r);
                if !retry {
                    break;
                }
            }
            (last_res.unwrap(), last_st)
        } else {
            let r = verify_spec(cfg, &parsed_xry).map_err(|e| match e {
                SolveError::Solver(m) => DeclRunErr::Solver(m),
                SolveError::Tool(m) => DeclRunErr::Tool(m),
            })?;
            (r, m_decl.steps)
        };

    if pipe_res.status == "REJECTED" {
        return Ok(MutantOutcome {
            case: case.clone(),
            status: "INCONCLUSIVE",
            raw_status: "REJECTED".to_string(),
            detail: pipe_res.detail,
            violated_properties: Vec::new(),
            parsed_xry: Some(parsed_xry),
        });
    }

    sem_base.horizon = final_steps;
    let exp = cross_check_explicit(
        &pipe_res,
        &sem_base,
        final_steps,
        max_states,
        reference_timeout_s,
    )
    .map_err(|e| match e {
        DeclRunErr::DomainMismatch(m) => DeclRunErr::DomainMismatch(format!(
            "DOMAIN MISMATCH on mutant {:?} (declarative domain '{}'): {m}",
            case.label, schema.name
        )),
        other => other,
    })?;

    let mut hint = String::new();
    let raw_status: String = match (&*m_decl.mode, exp) {
        ("ltl", ExplicitCheck::Completed { status: "VIOLATION", .. }) if pipe_res.status == "VERIFIED" => {
            hint = "bounded LTL verified within steps, but explicit search found violation beyond bound"
                .to_string();
            "INCONCLUSIVE".to_string()
        }
        _ => {
            if pipe_res.status == "INCONCLUSIVE" && m_decl.mode == "induction" {
                if let ExplicitCheck::Completed { status: "VIOLATION", depth: Some(ed), .. } = exp {
                    hint = format!("explicit search saw violation at depth {ed}; try --depth {ed}");
                }
            }
            pipe_res.status.to_string()
        }
    };

    let mut vprops = Vec::new();
    let status: &'static str = if raw_status == "VIOLATION" {
        if let Some(entries) = prop_entries {
            vprops = identify_violated_properties(
                &parsed_xry,
                entries,
                pipe_res.trace.as_deref(),
                pipe_res.loop_start,
            );
        }
        if is_assume_removal_kind(&case.kind) {
            "ASSUME_REQUIRED"
        } else {
            "CAUGHT"
        }
    } else if raw_status == "VERIFIED" {
        if case.allow_redundant {
            "REDUNDANT_ALLOWED"
        } else {
            "SURVIVED"
        }
    } else if raw_status == "VACUOUS" {
        "VACUOUS"
    } else {
        "INCONCLUSIVE"
    };

    Ok(MutantOutcome {
        case: case.clone(),
        status,
        raw_status,
        detail: hint,
        violated_properties: vprops,
        parsed_xry: Some(parsed_xry),
    })
}

fn run_mutant_tv_and_check(
    cfg: &SolverConfig,
    sem_base: &crate::tv::BSemantics,
    parsed_xry: &crate::cnf::Spec,
    case_label: &str,
    schema_name: &str,
) -> Result<(), DeclRunErr> {
    let tv_res = validate_translation(cfg, sem_base, parsed_xry).map_err(|e| match e {
        SolveError::Solver(m) => DeclRunErr::Solver(m),
        SolveError::Tool(m) => DeclRunErr::Tool(m),
    })?;
    match tv_res.status {
        "PASS" => Ok(()),
        "FAIL" => Err(DeclRunErr::DomainMismatch(format!(
            "DOMAIN MISMATCH: 1-step translation validation failed on mutant {:?} (declarative domain '{}'): {}",
            case_label, schema_name, tv_res.reason
        ))),
        _ => Err(DeclRunErr::Tool(format!(
            "translation validation did not complete on mutant {:?}: {}",
            case_label, tv_res.reason
        ))),
    }
}

fn eval_mutants_parallel(
    cfg: &SolverConfig,
    schema: &DeclarativeSchema,
    mutants: &[MutantCase],
    source_name: &str,
    escalate_bound: Option<usize>,
    verify_tv: bool,
    jobs: Option<usize>,
    prop_entries: Option<&[PropertyEntry]>,
    reference_timeout_s: Option<f64>,
    max_states: usize,
) -> Result<Vec<MutantOutcome>, DeclRunErr> {
    if mutants.is_empty() {
        return Ok(Vec::new());
    }
    let default_workers = std::thread::available_parallelism()
        .map(|n| n.get().min(4))
        .unwrap_or(1)
        .max(1);
    let worker_count = jobs.unwrap_or_else(|| mutants.len().min(default_workers));
    let worker_count = worker_count.clamp(1, mutants.len());

    if worker_count == 1 {
        let mut out = Vec::with_capacity(mutants.len());
        for m in mutants {
            if cfg.is_cancelled() {
                return Err(DeclRunErr::Tool("verification cancelled".to_string()));
            }
            out.push(verify_single_mutant(
                cfg,
                schema,
                m,
                source_name,
                escalate_bound,
                verify_tv,
                prop_entries,
                reference_timeout_s,
                max_states,
            )?);
        }
        return Ok(out);
    }

    let min_err_idx = std::sync::atomic::AtomicUsize::new(usize::MAX);
    let best_err: Mutex<Option<(usize, DeclRunErr)>> = Mutex::new(None);
    let job_cancels: Vec<Arc<AtomicBool>> = (0..mutants.len())
        .map(|_| Arc::new(AtomicBool::new(false)))
        .collect();
    let slots: Vec<Mutex<Option<MutantOutcome>>> =
        (0..mutants.len()).map(|_| Mutex::new(None)).collect();
    let next_idx = std::sync::atomic::AtomicUsize::new(0);

    std::thread::scope(|s| {
        for _ in 0..worker_count {
            s.spawn(|| loop {
                if cfg.is_cancelled() {
                    break;
                }
                let idx = next_idx.fetch_add(1, Ordering::Relaxed);
                if idx >= mutants.len() || idx >= min_err_idx.load(Ordering::Acquire) {
                    break;
                }
                let jcfg = make_worker_solver_cfg(cfg, worker_count, Arc::clone(&job_cancels[idx]));
                match verify_single_mutant(
                    &jcfg,
                    schema,
                    &mutants[idx],
                    source_name,
                    escalate_bound,
                    verify_tv,
                    prop_entries,
                    reference_timeout_s,
                    max_states,
                ) {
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
    let mut out = Vec::with_capacity(mutants.len());
    for slot in slots {
        let val = slot
            .into_inner()
            .unwrap()
            .ok_or_else(|| DeclRunErr::Tool("verification cancelled".to_string()))?;
        out.push(val);
    }
    Ok(out)
}

fn check_exit_code(status: &str) -> i32 {
    match status {
        "VERIFIED" => 0,
        "VIOLATION" => 1,
        "INCONCLUSIVE" | "VACUOUS" => 3,
        "REJECTED" => 4,
        _ => 1,
    }
}

fn meta_role_str(role: MetaRole) -> &'static str {
    match role {
        MetaRole::User => "user",
        MetaRole::Synthetic => "synthetic",
    }
}

fn outcome_kind_for_status(status: &str) -> Option<MetaOutcomeKind> {
    match status {
        "CAUGHT" | "LIVENESS_REQUIRED" | "LIVENESS_TRIGGER_REQUIRED" | "NON_TRIVIAL"
        | "REACHABLE" => Some(MetaOutcomeKind::Passed),
        "REDUNDANT_ALLOWED" | "STRONGER_ALLOWED" => Some(MetaOutcomeKind::Waived),
        "ASSUME_REQUIRED" => Some(MetaOutcomeKind::ReviewRequired),
        "INCONCLUSIVE" => Some(MetaOutcomeKind::Inconclusive),
        "VACUOUS" => Some(MetaOutcomeKind::Vacuous),
        "SURVIVED" | "LIVENESS_REDUNDANT" | "ANTECEDENT_FAILURE" | "STRENGTHENED_SURVIVED" => {
            Some(MetaOutcomeKind::Failed)
        }
        _ => None,
    }
}

fn outcome_kind_str(kind: MetaOutcomeKind) -> &'static str {
    match kind {
        MetaOutcomeKind::Failed => "failed",
        MetaOutcomeKind::Vacuous => "vacuous",
        MetaOutcomeKind::Inconclusive => "inconclusive",
        MetaOutcomeKind::ReviewRequired => "review_required",
        MetaOutcomeKind::Waived => "waived",
        MetaOutcomeKind::Passed => "passed",
    }
}

#[allow(clippy::too_many_arguments)]
fn build_meta_record(
    policy: &DefaultMetaOriginPolicy,
    spec_annotations: &crate::annotations::SpecAnnotations,
    spec_origin: &SpecMetaOrigin,
    resolved_lines: &[SourceLine],
    id: String,
    category: MetaTargetCategory,
    kind: String,
    label: String,
    line_idx: Option<usize>,
) -> MetaTargetRecord {
    let (file, line) = match line_idx.and_then(|i| resolved_lines.get(i)) {
        Some(sl) => (sl.file.clone(), sl.line_no),
        None => (None, 0),
    };
    let role = if line > 0 {
        policy.effective_role(spec_origin, file.as_deref(), line)
    } else {
        MetaRole::User
    };
    let loc_key = (file.clone(), line);
    let origin_entry = (line > 0).then(|| spec_origin.by_loc.get(&loc_key)).flatten();
    let group = origin_entry.and_then(|o| o.group.clone());
    let src = origin_entry
        .map(|o| o.src.clone())
        .or_else(|| {
            (line > 0)
                .then(|| spec_annotations.by_loc.get(&loc_key))
                .flatten()
                .map(|a| a.src.clone())
        })
        .unwrap_or_default();
    MetaTargetRecord {
        id,
        category,
        kind,
        label,
        file,
        line,
        role,
        group,
        src,
        outcome: None,
    }
}

fn src_log_suffix(policy: &DefaultMetaOriginPolicy, src: &[String]) -> String {
    match policy.format_src_locations(src) {
        Some(s) => format!("  [src: {s}]"),
        None => String::new(),
    }
}

fn push_meta_origin_fields(
    pairs: &mut Vec<(String, Json)>,
    record: &MetaTargetRecord,
    has_origin_meta: bool,
) {
    if !has_origin_meta {
        return;
    }
    pairs.push(("role".to_string(), Json::Str(meta_role_str(record.role).to_string())));
    if let Some(ref g) = record.group {
        pairs.push(("group".to_string(), Json::Str(g.clone())));
    }
    if !record.src.is_empty() {
        pairs.push((
            "src".to_string(),
            Json::Array(record.src.iter().cloned().map(Json::Str).collect()),
        ));
    }
}

fn attach_meta_summary_fields(
    report: &mut Json,
    policy: &DefaultMetaOriginPolicy,
    frontend_origins: &[String],
    include_synthetic: bool,
    excluded_synthetic_count: usize,
    all_active_records: &[MetaTargetRecord],
) {
    let has_groups = all_active_records.iter().any(|r| r.group.is_some());
    if let Json::Object(pairs) = report {
        if has_groups {
            let groups = policy.group_targets(all_active_records);
            let group_json: Vec<Json> = groups
                .into_iter()
                .map(|g| {
                    let mut gp = vec![
                        (
                            "group_id".to_string(),
                            g.group_id.map(Json::Str).unwrap_or(Json::Null),
                        ),
                        (
                            "rollup_outcome".to_string(),
                            g.rollup_outcome
                                .map(|o| Json::Str(outcome_kind_str(o).to_string()))
                                .unwrap_or(Json::Null),
                        ),
                        ("member_count".to_string(), Json::Int(g.members.len() as i64)),
                        (
                            "member_ids".to_string(),
                            Json::Array(
                                g.members
                                    .iter()
                                    .map(|m| Json::Str(m.id.clone()))
                                    .collect(),
                            ),
                        ),
                    ];
                    if !g.src.is_empty() {
                        gp.push((
                            "src".to_string(),
                            Json::Array(g.src.into_iter().map(Json::Str).collect()),
                        ));
                    }
                    Json::Object(gp)
                })
                .collect();
            pairs.push(("groups".to_string(), Json::Array(group_json)));
        }
        if excluded_synthetic_count > 0 || include_synthetic {
            pairs.push(("include_synthetic".to_string(), Json::Bool(include_synthetic)));
            pairs.push((
                "excluded_synthetic_count".to_string(),
                Json::Int(excluded_synthetic_count as i64),
            ));
        }
        if !frontend_origins.is_empty() {
            pairs.push((
                "frontend_origins".to_string(),
                Json::Array(frontend_origins.iter().cloned().map(Json::Str).collect()),
            ));
        }
    }
    policy.attach_origin_evidence(report, frontend_origins);
}

fn collect_synthetic_action_xry_names(
    schema: &DeclarativeSchema,
    decl_spec: &DeclarativeSpec,
    resolved_lines: &[SourceLine],
    policy: &DefaultMetaOriginPolicy,
    spec_origin: &SpecMetaOrigin,
) -> HashSet<String> {
    let mut out = HashSet::new();
    let is_synthetic_loc = |file: Option<&str>, ln: usize| -> bool {
        ln > 0 && policy.effective_role(spec_origin, file, ln) == MetaRole::Synthetic
    };

    // 1. Sequence steps (macro-expanded or literal) and synthetic-annotated sequences.
    for seq in &decl_spec.sequences {
        let seq_synth = seq
            .origin
            .source_line
            .is_some_and(|ln| is_synthetic_loc(seq.origin.source_file.as_deref(), ln));
        for step in &seq.steps {
            let step_synth = step.origin.synthetic_role.as_deref() == Some("synthetic")
                || seq_synth
                || step
                    .origin
                    .source_line
                    .is_some_and(|ln| is_synthetic_loc(step.origin.source_file.as_deref(), ln));
            if step_synth {
                out.insert(seq.step_action_xry_name(&step.label));
            }
        }
    }

    // 2. Ordinary `transition` / `action` declarations (including `action first_match`).
    let mut synthetic_base_names: HashSet<String> = HashSet::new();
    let mut block_depth: isize = 0;
    let mut in_first_match: Option<bool> = None;
    for sl in resolved_lines {
        let code_part = sl.text.split('#').next().unwrap_or("");
        let stripped = code_part.trim();
        if stripped.is_empty() {
            continue;
        }
        let line_synth = is_synthetic_loc(sl.file.as_deref(), sl.line_no);
        if block_depth > 0 {
            let opens = stripped.matches('{').count() as isize;
            let closes = stripped.matches('}').count() as isize;
            let next_depth = (block_depth + opens - closes).max(0);
            if block_depth == 1 {
                if let Some(hdr_synth) = in_first_match {
                    let inner = if next_depth == 0 {
                        stripped.split('}').next().unwrap_or("").trim()
                    } else {
                        stripped
                    };
                    if !inner.is_empty() {
                        if let Some((branch_raw, _)) = inner.split_once(':') {
                            let branch = branch_raw.trim();
                            if !branch.is_empty() && (hdr_synth || line_synth) {
                                synthetic_base_names.insert(branch.to_string());
                            }
                        }
                    }
                }
            }
            block_depth = next_depth;
            if block_depth == 0 {
                in_first_match = None;
            }
            continue;
        }

        let (head, rest) = split_head_rest(stripped);
        let canon = schema.surface_to_canonical.get(head).map(String::as_str);

        if matches!(canon, Some("pool" | "struct" | "map" | "type" | "sequence")) {
            let opens = rest.matches('{').count() as isize;
            let closes = rest.matches('}').count() as isize;
            if opens > closes {
                block_depth = opens - closes;
            }
            continue;
        }

        if canon == Some("action")
            && rest
                .strip_prefix("first_match")
                .is_some_and(|r| r.starts_with(char::is_whitespace) || r.starts_with('{'))
        {
            let opens = rest.matches('{').count() as isize;
            let closes = rest.matches('}').count() as isize;
            if line_synth {
                if let Some((_, after_lb)) = rest.split_once('{') {
                    let inner = if opens == closes {
                        after_lb.split('}').next().unwrap_or("").trim()
                    } else {
                        after_lb.trim()
                    };
                    if let Some((branch_raw, _)) = inner.split_once(':') {
                        let branch = branch_raw.trim();
                        if !branch.is_empty() {
                            synthetic_base_names.insert(branch.to_string());
                        }
                    }
                }
            }
            if opens > closes {
                block_depth = opens - closes;
                in_first_match = Some(line_synth);
            }
            continue;
        }

        if matches!(canon, Some("transition" | "action")) && line_synth {
            if let Some((hdr, _)) = rest.split_once(':') {
                let hdr_trim = hdr.trim();
                if !hdr_trim.contains('(') && hdr_trim.contains(',') {
                    for part in hdr_trim.split(',') {
                        let name = part.trim();
                        if !name.is_empty() {
                            synthetic_base_names.insert(name.to_string());
                        }
                    }
                } else {
                    let base = hdr_trim
                        .split(|c: char| c == '(' || c == ':' || c.is_whitespace())
                        .next()
                        .unwrap_or("");
                    if !base.is_empty() {
                        synthetic_base_names.insert(base.to_string());
                    }
                }
            }
        }
    }

    if !synthetic_base_names.is_empty() {
        for act in &decl_spec.actions {
            if !act.is_stutter
                && synthetic_base_names.iter().any(|b| {
                    act.label == *b
                        || act.label.starts_with(&format!("{b}("))
                        || act.label.starts_with(&format!("{b} by "))
                        || act.label.starts_with(&format!("{b}__"))
                })
            {
                out.insert(act.xry_name.clone());
            }
        }
    }
    out
}

pub fn handle_decl_meta(cfg: &SolverConfig, payload: &Json) -> (bool, Json) {
    let res: Result<Json, DeclRunErr> = (|| {
        let depth = match payload.get("depth") {
            None | Some(Json::Null) => None,
            Some(Json::Int(n)) if *n >= 0 => Some(*n as usize),
            Some(Json::Int(_)) => {
                return Err(DeclRunErr::Tool(
                    "--depth must be a non-negative integer".to_string(),
                ))
            }
            Some(_) => return Err(DeclRunErr::Tool("invalid 'depth'".to_string())),
        };
        let auto_steps = match payload.get("auto_steps") {
            None | Some(Json::Null) => None,
            Some(Json::Int(n)) if *n >= 0 => Some(*n as usize),
            Some(Json::Int(_)) => {
                return Err(DeclRunErr::Tool(
                    "--auto-steps must be a non-negative integer".to_string(),
                ))
            }
            Some(_) => return Err(DeclRunErr::Tool("invalid 'auto_steps'".to_string())),
        };
        if depth.is_some() && auto_steps.is_some() {
            return Err(DeclRunErr::Tool(
                "cannot combine --depth and --auto-steps".to_string(),
            ));
        }
        let jobs = match payload.get("jobs") {
            None | Some(Json::Null) => None,
            Some(Json::Int(n)) if *n >= 1 => Some(*n as usize),
            Some(Json::Int(_)) => return Err(DeclRunErr::Tool("--jobs must be >= 1".to_string())),
            Some(_) => return Err(DeclRunErr::Tool("invalid 'jobs'".to_string())),
        };
        let strict = payload
            .get("strict")
            .and_then(Json::as_bool)
            .unwrap_or(false);
        let verify_mutants_tv = payload
            .get("verify_mutants_tv")
            .and_then(Json::as_bool)
            .unwrap_or(false);
        let no_reachability = payload
            .get("no_reachability")
            .and_then(Json::as_bool)
            .unwrap_or(false);
        let check_reachability_flag = payload
            .get("check_reachability")
            .and_then(Json::as_bool)
            .unwrap_or(false);
        if check_reachability_flag && no_reachability {
            return Err(DeclRunErr::Tool(
                "cannot combine --check-reachability and --no-reachability".to_string(),
            ));
        }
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
        let include_synthetic = payload
            .get("include_synthetic")
            .and_then(Json::as_bool)
            .unwrap_or(false);

        let reach_max_states = match payload.get("reachability_max_states") {
            None | Some(Json::Null) => DEFAULT_EXPLICIT_MAX_STATES,
            Some(Json::Int(n)) if *n >= 0 => *n as usize,
            Some(_) => {
                return Err(DeclRunErr::Tool(
                    "invalid 'reachability_max_states'".to_string(),
                ))
            }
        };
        let reach_timeout_s = match payload.get("reachability_timeout_s") {
            None | Some(Json::Null) => DEFAULT_REACHABILITY_TIMEOUT_S,
            Some(Json::Float(f)) => *f,
            Some(Json::Int(n)) => *n as f64,
            Some(_) => {
                return Err(DeclRunErr::Tool(
                    "invalid 'reachability_timeout_s'".to_string(),
                ))
            }
        };
        let mutant_timeout_s = match payload.get("mutant_timeout_s") {
            None | Some(Json::Null) => Some(DEFAULT_MUTANT_TIMEOUT_S),
            Some(Json::Float(f)) => Some(*f),
            Some(Json::Int(n)) => Some(*n as f64),
            Some(_) => {
                return Err(DeclRunErr::Tool("invalid 'mutant_timeout_s'".to_string()))
            }
        };
        let max_states = match payload.get("max_states") {
            None | Some(Json::Null) => DEFAULT_EXPLICIT_MAX_STATES,
            Some(Json::Int(n)) if *n >= 0 => *n as usize,
            Some(_) => return Err(DeclRunErr::Tool("invalid 'max_states'".to_string())),
        };

        let schema = load_schema_from_payload(payload)?;
        let spec_text = payload
            .get("spec_text")
            .and_then(Json::as_str)
            .ok_or_else(|| DeclRunErr::Tool("missing 'spec_text'".to_string()))?;
        let base_dir = payload.get("base_dir").and_then(Json::as_str).map(PathBuf::from);
        let source_name = payload
            .get("source_name")
            .and_then(Json::as_str)
            .unwrap_or("<spec>");
        let domain_display = payload
            .get("schema_display_path")
            .and_then(Json::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| schema.path.display().to_string());

        let resolved_lines = resolve_includes(
            spec_text,
            &schema.keywords["include"],
            schema.features.includes,
            base_dir.as_deref(),
            Some(source_name),
        )
        .map_err(DeclRunErr::from_decl)?;
        let snapshot_text = if resolved_lines.is_empty() {
            "\n".to_string()
        } else {
            format!(
                "{}\n",
                resolved_lines
                    .iter()
                    .map(|sl| sl.text.as_str())
                    .collect::<Vec<_>>()
                    .join("\n")
            )
        };
        let parse_opts = ParseOptions {
            base_dir: None,
            source_name: Some(source_name),
            ..Default::default()
        };
        let decl_spec =
            parse_declarative_spec(&schema, &snapshot_text, &parse_opts).map_err(DeclRunErr::from_decl)?;
        if check_liveness_support && decl_spec.mode != "ltl" && decl_spec.mode != "ltl_complete" {
            return Err(DeclRunErr::Tool(
                "--check-liveness-support requires mode ltl or ltl_complete".to_string(),
            ));
        }

        let spec_annotations = crate::annotations::read_dsl_annotations(
            spec_text,
            &schema,
            base_dir.as_deref(),
            Some(source_name),
        )
        .map_err(|e| match e {
            crate::annotations::DslAnnotationError::Spec(se) => DeclRunErr::from_decl(se),
            crate::annotations::DslAnnotationError::Annotation(ae) => {
                DeclRunErr::Annotation(ae.to_string())
            }
        })?;
        let meta_policy = DefaultMetaOriginPolicy;
        let spec_origin = meta_policy
            .extract_spec_origin(&spec_annotations)
            .map_err(|e| DeclRunErr::Annotation(e.to_string()))?;
        let frontend_origins = spec_origin.frontend_origins.clone();
        let has_origin_meta = !spec_origin.by_loc.is_empty()
            || !frontend_origins.is_empty()
            || spec_annotations.by_loc.values().any(|a| !a.src.is_empty());

        if !cfg.skip_protocol_check {
            verify_kernel_protocol(&cfg.kernel).map_err(|e| match e {
                SolveError::Solver(m) => DeclRunErr::Solver(m),
                SolveError::Tool(m) => DeclRunErr::Tool(m),
            })?;
        }
        let fast_cfg = SolverConfig {
            cadical: cfg.cadical.clone(),
            kernel: cfg.kernel.clone(),
            threads: cfg.threads,
            skip_protocol_check: true,
            cancel: cfg.cancel.clone(),
            parent_cancel: cfg.parent_cancel.clone(),
        };

        let mut base_auto_steps = auto_steps;
        if base_auto_steps.is_none() {
            if let Some(d) = depth {
                if decl_spec.mode == "induction" || decl_spec.mode == "ltl_complete" {
                    let start_st =
                        decl_spec.steps.max(if decl_spec.mode == "ltl_complete" { 1 } else { 0 });
                    if d >= start_st {
                        base_auto_steps = Some(d);
                    }
                }
            }
        }

        let base_meta = verify_one_decl(
            &fast_cfg,
            &schema,
            &snapshot_text,
            &CheckParams {
                base_dir: None,
                source_name: Some(source_name),
                auto_steps: base_auto_steps,
                require_reference: false,
                reference_timeout_s: Some(60.0),
                max_states,
                ..Default::default()
            },
        )?;
        let stderr_logs = base_meta.auto_steps_log;
        let mut logs: Vec<String> = Vec::new();

        logs.push(format!("[meta] Domain: {} ({domain_display})", schema.name));
        let base_suffix = if base_meta.detail.is_empty() {
            String::new()
        } else {
            format!(" ({})", base_meta.detail)
        };
        logs.push(format!("[meta] Base spec: {}{base_suffix}", base_meta.status));
        if !frontend_origins.is_empty() {
            logs.push(format!(
                "[meta] Assurance: {}",
                meta_policy.apply_origin_to_assurance("", &frontend_origins)
            ));
            logs.push(format!(
                "[meta] Unmodeled: {}",
                meta_policy.apply_origin_to_unmodeled("", &frontend_origins)
            ));
        }
        if base_meta.status != "VERIFIED" {
            logs.push("[meta] FAIL: Base spec must be VERIFIED before meta-check.".to_string());
            let code = check_exit_code(&base_meta.status);
            return Ok(Json::Object(vec![
                ("exit_code".to_string(), Json::Int(code as i64)),
                (
                    "logs".to_string(),
                    Json::Array(logs.into_iter().map(Json::Str).collect()),
                ),
                (
                    "stderr_logs".to_string(),
                    Json::Array(stderr_logs.into_iter().map(Json::Str).collect()),
                ),
                ("json_report".to_string(), Json::Null),
            ]));
        }

        // 2. Pre-mutation Reachability Sanity Pass
        let mut reach_warnings = 0usize;
        let mut reachability_over_budget = false;
        if no_reachability {
            logs.push("[meta] Reachability: skipped (--no-reachability)".to_string());
        } else {
            let reach_res = explore_reachability_b(
                &base_meta.sem_final,
                reach_max_states,
                reach_timeout_s,
                None,
                true,
            )
            .map_err(|e| DeclRunErr::Tool(e.message().to_string()))?;

            if reach_res.truncated {
                reachability_over_budget = true;
                if strict {
                    logs.push(format!(
                        "[meta] FAIL: Reachability truncated after {} states (explicit budget exceeded under --strict)",
                        reach_res.explored_states
                    ));
                } else {
                    logs.push(format!(
                        "[meta] Reachability: truncated after {} states (explicit budget exceeded; skipping unverified dead-state/action warnings)",
                        reach_res.explored_states
                    ));
                }
            } else {
                let mut dead_states = Vec::new();
                for s in &decl_spec.states {
                    if !reach_res.reached_wf_states.contains(&format!("st_{s}")) {
                        dead_states.push(s.clone());
                    }
                }
                let synthetic_action_xry_names: HashSet<String> = if include_synthetic {
                    HashSet::new()
                } else {
                    collect_synthetic_action_xry_names(
                        &schema,
                        &decl_spec,
                        &resolved_lines,
                        &meta_policy,
                        &spec_origin,
                    )
                };
                let mut dead_actions = Vec::new();
                let effective_actions = decl_spec.effective_action_entries();
                if !(base_meta.sem_final.mode == Mode::Bmc && base_meta.sem_final.horizon == 0) {
                    for (xry_name, label, is_stutter) in &effective_actions {
                        if !is_stutter
                            && !synthetic_action_xry_names.contains(xry_name)
                            && !reach_res.fired_actions.contains(xry_name)
                        {
                            dead_actions.push(label.clone());
                        }
                    }
                }
                if !dead_states.is_empty() || !dead_actions.is_empty() {
                    reach_warnings = dead_states.len() + dead_actions.len();
                    logs.push("[meta] Reachability warnings:".to_string());
                    let prefix = if strict { "FAIL" } else { "WARN" };
                    if decl_spec.mode == "bmc" {
                        for st_name in &dead_states {
                            logs.push(format!(
                                "[meta]   {prefix}: DEAD STATE (within {} steps): {st_name} not reached within BMC bound",
                                decl_spec.steps
                            ));
                        }
                        for act_label in &dead_actions {
                            logs.push(format!(
                                "[meta]   {prefix}: DEAD ACTION (within {} steps): {act_label} never fires within BMC bound",
                                decl_spec.steps
                            ));
                        }
                    } else {
                        for st_name in &dead_states {
                            logs.push(format!(
                                "[meta]   {prefix}: DEAD STATE: {st_name} is unreachable"
                            ));
                        }
                        for act_label in &dead_actions {
                            logs.push(format!(
                                "[meta]   {prefix}: DEAD ACTION: {act_label} can never fire"
                            ));
                        }
                    }
                } else {
                    let st_count = decl_spec.states.len();
                    let act_count = effective_actions
                        .iter()
                        .filter(|(xry_name, _, is_stutter)| {
                            !is_stutter && !synthetic_action_xry_names.contains(xry_name)
                        })
                        .count();
                    if synthetic_action_xry_names.is_empty() {
                        logs.push(format!(
                            "[meta] Reachability: {} state(s) explored; all {st_count} declared state(s) and {act_count} action(s) reachable",
                            reach_res.explored_states
                        ));
                    } else {
                        logs.push(format!(
                            "[meta] Reachability: {} state(s) explored; all {st_count} declared state(s) and {act_count} action(s) reachable ({} synthetic action(s) excluded)",
                            reach_res.explored_states,
                            synthetic_action_xry_names.len()
                        ));
                    }
                }
            }
        }

        // 3. Mutants & properties
        let prop_sources = extract_declarative_properties(&schema, &decl_spec, &resolved_lines);
        let prop_entries: Vec<PropertyEntry> =
            prop_sources.iter().map(|ps| ps.entry.clone()).collect();
        let need_vprops = traceability || include_json_report;
        let track_props = if need_vprops {
            Some(prop_entries.as_slice())
        } else {
            None
        };

        let raw_mutants = generate_decl_mutants(
            &schema,
            &decl_spec,
            &resolved_lines,
            Some(source_name),
        );
        let raw_weak_records: Vec<MetaTargetRecord> = raw_mutants
            .iter()
            .enumerate()
            .map(|(i, m)| {
                let mut rec = build_meta_record(
                    &meta_policy,
                    &spec_annotations,
                    &spec_origin,
                    &resolved_lines,
                    format!("M{}", i + 1),
                    MetaTargetCategory::Weakening,
                    m.kind.clone(),
                    m.label.clone(),
                    Some(m.line_idx),
                );
                if rec.group.is_none() {
                    rec.group = m.meta_group.clone();
                }
                if let Some(mr) = m.meta_role {
                    if mr == MetaRole::Synthetic || rec.role == MetaRole::User {
                        rec.role = mr;
                    }
                }
                rec
            })
            .collect();
        let mut has_origin_meta = has_origin_meta
            || raw_weak_records
                .iter()
                .any(|r| r.group.is_some() || r.role == MetaRole::Synthetic);
        let weak_filtered = meta_policy.filter_targets(&raw_weak_records, include_synthetic);
        let mut active_weak_records = weak_filtered.active;
        let mutants: Vec<MutantCase> = raw_mutants
            .into_iter()
            .zip(raw_weak_records.iter())
            .filter(|(_, r)| include_synthetic || r.role == MetaRole::User)
            .map(|(m, _)| m)
            .collect();
        let mut total_excluded_synthetic = weak_filtered.excluded_synthetic_count;

        if mutants.is_empty() && !(check_properties || check_liveness_support) {
            if total_excluded_synthetic > 0 {
                logs.push(format!(
                    "[meta] Filtered out {total_excluded_synthetic} synthetic target(s) (pass --include-synthetic to audit them)"
                ));
                logs.push(
                    "[meta] FAIL: no active mutants remaining after filtering synthetic scaffolding; nothing was shown to matter (pass --include-synthetic to audit synthetic targets)."
                        .to_string(),
                );
            } else {
                logs.push(
                    "[meta] FAIL: no mutants generated (no when / guard / apply / assume / rule / deny / fair clauses); nothing was shown to matter."
                        .to_string(),
                );
            }
            let early_report = if include_json_report
                && (total_excluded_synthetic > 0 || !frontend_origins.is_empty())
            {
                let mut r = Json::Object(vec![
                    ("domain".to_string(), Json::Str(schema.name.clone())),
                    ("base_status".to_string(), Json::Str(base_meta.status.clone())),
                    ("mode".to_string(), Json::Str(decl_spec.mode.clone())),
                    (
                        "traceability_scope".to_string(),
                        Json::Str("single_counterexample_witness".to_string()),
                    ),
                    ("properties".to_string(), Json::Array(Vec::new())),
                    ("weakening_mutants".to_string(), Json::Array(Vec::new())),
                    (
                        "property_strengthening".to_string(),
                        Json::Array(Vec::new()),
                    ),
                    ("liveness_support".to_string(), Json::Array(Vec::new())),
                ]);
                attach_meta_summary_fields(
                    &mut r,
                    &meta_policy,
                    &frontend_origins,
                    include_synthetic,
                    total_excluded_synthetic,
                    &[],
                );
                r
            } else {
                Json::Null
            };
            return Ok(Json::Object(vec![
                ("exit_code".to_string(), Json::Int(1)),
                (
                    "logs".to_string(),
                    Json::Array(logs.into_iter().map(Json::Str).collect()),
                ),
                (
                    "stderr_logs".to_string(),
                    Json::Array(stderr_logs.into_iter().map(Json::Str).collect()),
                ),
                ("json_report".to_string(), early_report),
            ]));
        }

        // 4. Parallel execution of weakening mutants
        let escalate_bound = auto_steps.or(depth);
        let outcomes = eval_mutants_parallel(
            &fast_cfg,
            &schema,
            &mutants,
            source_name,
            escalate_bound,
            verify_mutants_tv,
            jobs,
            track_props,
            mutant_timeout_s,
            max_states,
        )?;

        struct DeclRowOut {
            label: String,
            kind: String,
            status: &'static str,
            raw_status: String,
            violated_properties: Vec<String>,
            record: MetaTargetRecord,
        }

        let mut caught = 0usize;
        let mut assume_required = 0usize;
        let mut survived = 0usize;
        let mut redundant_allowed = 0usize;
        let mut vacuous = 0usize;
        let mut inconclusive = 0usize;
        let mut weakening_rows: Vec<DeclRowOut> = Vec::with_capacity(outcomes.len());

        for (out, mut rec) in outcomes.into_iter().zip(active_weak_records.drain(..)) {
            let lbl = printable(&out.case.label);
            let st = out.status;
            let src_suf = src_log_suffix(&meta_policy, &rec.src);
            rec.outcome = outcome_kind_for_status(st);
            weakening_rows.push(DeclRowOut {
                label: lbl.clone(),
                kind: out.case.kind.clone(),
                status: st,
                raw_status: out.raw_status.clone(),
                violated_properties: out.violated_properties,
                record: rec,
            });
            match st {
                "CAUGHT" => {
                    caught += 1;
                    logs.push(format!("[meta] PASS (caught): '{lbl}'{src_suf}"));
                }
                "ASSUME_REQUIRED" => {
                    assume_required += 1;
                    let what_src = if out.case.assume_target.is_empty() {
                        "assume"
                    } else {
                        out.case.assume_target.as_str()
                    };
                    let what = printable(what_src);
                    logs.push(format!(
                        "[meta] ASSUME-REQUIRED (review: removing '{what}' exposes VIOLATION — verify assumption holds in reality): '{lbl}'{src_suf}"
                    ));
                }
                "REDUNDANT_ALLOWED" => {
                    redundant_allowed += 1;
                    logs.push(format!("[meta] REDUNDANT (allowed): '{lbl}'{src_suf}"));
                }
                "SURVIVED" => {
                    survived += 1;
                    let tag = if strict { "FAIL" } else { "WARN" };
                    logs.push(format!("[meta] {tag} (survived -> VERIFIED): '{lbl}'{src_suf}"));
                }
                "VACUOUS" => {
                    vacuous += 1;
                    logs.push(format!("[meta] VACUOUS (not counted as caught): '{lbl}'{src_suf}"));
                }
                _ => {
                    inconclusive += 1;
                    let extra = if out.detail.is_empty() {
                        String::new()
                    } else {
                        format!("; {}", out.detail)
                    };
                    logs.push(format!(
                        "[meta] INCONCLUSIVE (mutant -> {}; not counted as caught{extra}): '{lbl}'{src_suf}",
                        out.raw_status
                    ));
                }
            }
        }

        let over_budget_suffix = if reachability_over_budget {
            " reachability_over_budget=1"
        } else {
            ""
        };
        logs.push(format!(
            "[meta] Summary: total={} caught={caught} assume_required={assume_required} survived={survived} redundant_allowed={redundant_allowed} vacuous={vacuous} inconclusive={inconclusive} reachability_warnings={reach_warnings}{over_budget_suffix}",
            weakening_rows.len()
        ));

        // Phase 1: Property strengthening & antecedent vacuity
        let mut strengthening_rows: Vec<PropertyCheckOutcome> = Vec::new();
        let mut strengthening_records: Vec<MetaTargetRecord> = Vec::new();
        let mut prop_failures = 0usize;
        if check_properties {
            let base_xry_text = emit_xry_checked(&decl_spec).map_err(DeclRunErr::from_decl)?;
            let base_xry_spec = parse_xry_spec(&base_xry_text).map_err(DeclRunErr::Spec)?;
            logs.push("[meta] Property strengthening:".to_string());

            let raw_ae_sources: Vec<&DeclPropSource> = prop_sources
                .iter()
                .filter(|ps| ps.entry.kind == "always_eventually")
                .collect();
            let raw_ae_records: Vec<MetaTargetRecord> = raw_ae_sources
                .iter()
                .enumerate()
                .map(|(i, ps)| {
                    build_meta_record(
                        &meta_policy,
                        &spec_annotations,
                        &spec_origin,
                        &resolved_lines,
                        format!("A{}", i + 1),
                        MetaTargetCategory::PropertyStrengthening,
                        "antecedent_reachability".to_string(),
                        format!("{}: {} [antecedent]", ps.entry.id, ps.entry.label),
                        ps.line_idx,
                    )
                })
                .collect();
            let ae_filtered = meta_policy.filter_targets(&raw_ae_records, include_synthetic);
            total_excluded_synthetic += ae_filtered.excluded_synthetic_count;
            let mut active_ae_records = ae_filtered.active;
            let ae_sources: Vec<&DeclPropSource> = raw_ae_sources
                .into_iter()
                .zip(raw_ae_records.iter())
                .filter(|(_, r)| include_synthetic || r.role == MetaRole::User)
                .map(|(ps, _)| ps)
                .collect();

            for (ps, mut rec) in ae_sources.iter().zip(active_ae_records.drain(..)) {
                let (ref trig_ast, _) = base_xry_spec.always_eventuallies[ps.entry.index];
                let (mut ant_st, ant_raw) =
                    check_antecedent_reachability(&fast_cfg, &base_xry_spec, trig_ast, escalate_bound)
                        .map_err(|e| match e {
                            SolveError::Solver(m) => DeclRunErr::Solver(m),
                            SolveError::Tool(m) => DeclRunErr::Tool(m),
                        })?;
                let plbl = printable(&format!("{}: {} [antecedent]", ps.entry.id, ps.entry.label));
                let src_suf = src_log_suffix(&meta_policy, &rec.src);
                if ant_st == "REACHABLE" {
                    logs.push(format!("[meta]   PASS (property non-trivial): '{plbl}'{src_suf}"));
                } else if ps.entry.allow_stronger {
                    logs.push(format!("[meta]   STRONGER (allowed): '{plbl}'{src_suf}"));
                    ant_st = "STRONGER_ALLOWED";
                } else if ant_st == "ANTECEDENT_FAILURE" {
                    let tag = if strict { "FAIL" } else { "WARN" };
                    logs.push(format!(
                        "[meta]   {tag} (antecedent failure -> unreachable trigger): '{plbl}'{src_suf}"
                    ));
                    prop_failures += 1;
                } else {
                    let tag = if strict { "FAIL" } else { "WARN" };
                    logs.push(format!("[meta]   {tag} (antecedent -> {ant_raw}): '{plbl}'{src_suf}"));
                    prop_failures += 1;
                }
                rec.outcome = outcome_kind_for_status(ant_st);
                strengthening_records.push(rec);
                strengthening_rows.push(PropertyCheckOutcome {
                    prop_id: ps.entry.id.clone(),
                    label: plbl,
                    kind: "antecedent_reachability".to_string(),
                    status: ant_st.to_string(),
                    raw_status: ant_raw,
                    allow_stronger: ps.entry.allow_stronger,
                });
            }

            let raw_prop_mut_specs = generate_decl_prop_strengthening_mutants(
                &schema,
                &decl_spec,
                &resolved_lines,
                &prop_sources,
            );
            let raw_prop_records: Vec<MetaTargetRecord> = raw_prop_mut_specs
                .iter()
                .enumerate()
                .map(|(i, (_, pkind, lbl, mc))| {
                    build_meta_record(
                        &meta_policy,
                        &spec_annotations,
                        &spec_origin,
                        &resolved_lines,
                        format!("P{}", i + 1),
                        MetaTargetCategory::PropertyStrengthening,
                        (*pkind).to_string(),
                        lbl.clone(),
                        Some(mc.line_idx),
                    )
                })
                .collect();
            let prop_filtered = meta_policy.filter_targets(&raw_prop_records, include_synthetic);
            total_excluded_synthetic += prop_filtered.excluded_synthetic_count;
            let mut active_prop_records = prop_filtered.active;
            let prop_mut_specs: Vec<_> = raw_prop_mut_specs
                .into_iter()
                .zip(raw_prop_records.iter())
                .filter(|(_, r)| include_synthetic || r.role == MetaRole::User)
                .map(|(spec_item, _)| spec_item)
                .collect();

            let prop_cases: Vec<MutantCase> =
                prop_mut_specs.iter().map(|(_, _, _, mc)| mc.clone()).collect();
            let prop_outcomes = eval_mutants_parallel(
                &fast_cfg,
                &schema,
                &prop_cases,
                source_name,
                escalate_bound,
                verify_mutants_tv,
                jobs,
                None,
                mutant_timeout_s,
                max_states,
            )?;
            for (((ps, pkind, lbl, _), pout), mut rec) in prop_mut_specs
                .iter()
                .zip(prop_outcomes.into_iter())
                .zip(active_prop_records.drain(..))
            {
                let plbl = printable(lbl);
                let src_suf = src_log_suffix(&meta_policy, &rec.src);
                let p_st: &'static str;
                if pout.raw_status == "VIOLATION" {
                    p_st = "NON_TRIVIAL";
                    logs.push(format!("[meta]   PASS (property non-trivial): '{plbl}'{src_suf}"));
                } else if pout.raw_status == "VERIFIED" {
                    if ps.entry.allow_stronger {
                        p_st = "STRONGER_ALLOWED";
                        logs.push(format!("[meta]   STRONGER (allowed): '{plbl}'{src_suf}"));
                    } else {
                        p_st = "STRENGTHENED_SURVIVED";
                        let tag = if strict { "FAIL" } else { "WARN" };
                        logs.push(format!(
                            "[meta]   {tag} (strengthened -> VERIFIED; vacuity risk): '{plbl}'{src_suf}"
                        ));
                        prop_failures += 1;
                    }
                } else {
                    p_st = "INCONCLUSIVE";
                    let tag = if strict { "FAIL" } else { "WARN" };
                    logs.push(format!(
                        "[meta]   {tag} (strengthened -> {}): '{plbl}'{src_suf}",
                        pout.raw_status
                    ));
                    prop_failures += 1;
                }
                rec.outcome = outcome_kind_for_status(p_st);
                strengthening_records.push(rec);
                strengthening_rows.push(PropertyCheckOutcome {
                    prop_id: ps.entry.id.clone(),
                    label: plbl,
                    kind: (*pkind).to_string(),
                    status: p_st.to_string(),
                    raw_status: pout.raw_status,
                    allow_stronger: ps.entry.allow_stronger,
                });
            }
            if strengthening_rows.is_empty() {
                logs.push("[meta]   (no strengthenable property clauses found)".to_string());
            }
        }

        // Phase 3A: LTL liveness-support transition checks
        let mut liveness_rows: Vec<DeclRowOut> = Vec::new();
        let mut liveness_failures = 0usize;
        if check_liveness_support {
            logs.push("[meta] Liveness support:".to_string());
            let raw_l_muts =
                generate_decl_liveness_support_mutants(&schema, &decl_spec.states, &resolved_lines);
            let raw_liv_records: Vec<MetaTargetRecord> = raw_l_muts
                .iter()
                .enumerate()
                .map(|(i, m)| {
                    let mut rec = build_meta_record(
                        &meta_policy,
                        &spec_annotations,
                        &spec_origin,
                        &resolved_lines,
                        format!("L{}", i + 1),
                        MetaTargetCategory::LivenessSupport,
                        m.kind.clone(),
                        m.label.clone(),
                        Some(m.line_idx),
                    );
                    if rec.group.is_none() {
                        rec.group = m.meta_group.clone();
                    }
                    if let Some(mr) = m.meta_role {
                        if mr == MetaRole::Synthetic || rec.role == MetaRole::User {
                            rec.role = mr;
                        }
                    }
                    rec
                })
                .collect();
            has_origin_meta = has_origin_meta
                || raw_liv_records
                    .iter()
                    .any(|r| r.group.is_some() || r.role == MetaRole::Synthetic);
            let liv_filtered = meta_policy.filter_targets(&raw_liv_records, include_synthetic);
            total_excluded_synthetic += liv_filtered.excluded_synthetic_count;
            let mut active_liv_records = liv_filtered.active;
            let l_muts: Vec<MutantCase> = raw_l_muts
                .into_iter()
                .zip(raw_liv_records.iter())
                .filter(|(_, r)| include_synthetic || r.role == MetaRole::User)
                .map(|(m, _)| m)
                .collect();

            let l_outcomes = eval_mutants_parallel(
                &fast_cfg,
                &schema,
                &l_muts,
                source_name,
                escalate_bound,
                verify_mutants_tv,
                jobs,
                track_props,
                mutant_timeout_s,
                max_states,
            )?;

            let ae_sources: Vec<&DeclPropSource> = prop_sources
                .iter()
                .filter(|ps| {
                    if ps.entry.kind != "always_eventually" {
                        return false;
                    }
                    if include_synthetic {
                        return true;
                    }
                    let role = match ps.line_idx.and_then(|i| resolved_lines.get(i)) {
                        Some(sl) if sl.line_no > 0 => {
                            meta_policy.effective_role(&spec_origin, sl.file.as_deref(), sl.line_no)
                        }
                        _ => MetaRole::User,
                    };
                    role == MetaRole::User
                })
                .collect();
            let any_verified = l_outcomes.iter().any(|o| o.raw_status == "VERIFIED");
            let base_reachable_ae: Vec<PropertyEntry> = if any_verified && !ae_sources.is_empty() {
                let base_xry_text = emit_xry_checked(&decl_spec).map_err(DeclRunErr::from_decl)?;
                let base_xry = parse_xry_spec(&base_xry_text).map_err(DeclRunErr::Spec)?;
                let mut reach = Vec::new();
                for ps_ae in &ae_sources {
                    let (ref trig_ast, _) = base_xry.always_eventuallies[ps_ae.entry.index];
                    let (ant_st, _) =
                        check_antecedent_reachability(&fast_cfg, &base_xry, trig_ast, escalate_bound)
                            .map_err(|e| match e {
                                SolveError::Solver(m) => DeclRunErr::Solver(m),
                                SolveError::Tool(m) => DeclRunErr::Tool(m),
                            })?;
                    if ant_st == "REACHABLE" {
                        reach.push(ps_ae.entry.clone());
                    }
                }
                reach
            } else {
                Vec::new()
            };

            for (lout, mut rec) in l_outcomes.into_iter().zip(active_liv_records.drain(..)) {
                let llbl = printable(&lout.case.label);
                let src_suf = src_log_suffix(&meta_policy, &rec.src);
                let mut vprops = lout.violated_properties;
                let mut raw_st_out = lout.raw_status.clone();
                let l_st: &'static str;
                if lout.raw_status == "VIOLATION" {
                    l_st = "LIVENESS_REQUIRED";
                    logs.push(format!(
                        "[meta]   PASS (liveness-supporting -> VIOLATION): '{llbl}'{src_suf}"
                    ));
                } else if lout.raw_status == "VACUOUS" {
                    l_st = "VACUOUS";
                    let tag = if strict { "FAIL" } else { "WARN" };
                    logs.push(format!(
                        "[meta]   {tag} (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting): '{llbl}'{src_suf}"
                    ));
                    liveness_failures += 1;
                } else if lout.raw_status == "VERIFIED" {
                    let mut broken_aes = Vec::new();
                    if !base_reachable_ae.is_empty() {
                        if let Some(ref m_xry) = lout.parsed_xry {
                            for pe in &base_reachable_ae {
                                let (ref m_trig, _) = m_xry.always_eventuallies[pe.index];
                                let (m_ant, _) = check_antecedent_reachability(
                                    &fast_cfg,
                                    m_xry,
                                    m_trig,
                                    escalate_bound,
                                )
                                .map_err(|e| match e {
                                    SolveError::Solver(m) => DeclRunErr::Solver(m),
                                    SolveError::Tool(m) => DeclRunErr::Tool(m),
                                })?;
                                if m_ant == "ANTECEDENT_FAILURE" {
                                    broken_aes.push(pe.id.clone());
                                }
                            }
                        }
                    }
                    if !broken_aes.is_empty() {
                        l_st = "LIVENESS_TRIGGER_REQUIRED";
                        raw_st_out = "VERIFIED (trigger unreachable)".to_string();
                        logs.push(format!(
                            "[meta]   PASS (liveness-supporting -> trigger unreachable): '{llbl}'{src_suf}"
                        ));
                        if need_vprops {
                            vprops = broken_aes;
                        }
                    } else if lout.case.allow_redundant {
                        l_st = "REDUNDANT_ALLOWED";
                        logs.push(format!("[meta]   REDUNDANT (allowed): '{llbl}'{src_suf}"));
                    } else {
                        l_st = "LIVENESS_REDUNDANT";
                        let tag = if strict { "FAIL" } else { "WARN" };
                        logs.push(format!(
                            "[meta]   {tag} (liveness-redundant -> VERIFIED): '{llbl}'{src_suf}"
                        ));
                        liveness_failures += 1;
                    }
                } else {
                    l_st = "INCONCLUSIVE";
                    let tag = if strict { "FAIL" } else { "WARN" };
                    logs.push(format!(
                        "[meta]   {tag} (liveness-support -> {}): '{llbl}'{src_suf}",
                        lout.raw_status
                    ));
                    liveness_failures += 1;
                }
                rec.outcome = outcome_kind_for_status(l_st);
                liveness_rows.push(DeclRowOut {
                    label: llbl,
                    kind: lout.case.kind,
                    status: l_st,
                    raw_status: raw_st_out,
                    violated_properties: vprops,
                    record: rec,
                });
            }
            if liveness_rows.is_empty() {
                logs.push("[meta]   (no mutable transitions/actions found)".to_string());
            }
        }

        if total_excluded_synthetic > 0 {
            logs.push(format!(
                "[meta] Filtered out {total_excluded_synthetic} synthetic target(s) (pass --include-synthetic to audit them)"
            ));
        }

        let all_active_records: Vec<MetaTargetRecord> = weakening_rows
            .iter()
            .map(|r| r.record.clone())
            .chain(strengthening_records.iter().cloned())
            .chain(liveness_rows.iter().map(|r| r.record.clone()))
            .collect();
        if all_active_records.iter().any(|r| r.group.is_some()) {
            logs.push("[meta] Groups:".to_string());
            for g in meta_policy.group_targets(&all_active_records) {
                let Some(ref gid) = g.group_id else {
                    continue;
                };
                let outcome = g
                    .rollup_outcome
                    .map(outcome_kind_str)
                    .unwrap_or("none");
                let src_suf = src_log_suffix(&meta_policy, &g.src);
                logs.push(format!(
                    "[meta]   group {gid}: outcome={outcome} members={}{src_suf}",
                    g.members.len()
                ));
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
                        ("label".to_string(), Json::Str(printable(&p.label))),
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
                    let mut pairs = vec![
                        ("label".to_string(), Json::Str(r.label.clone())),
                        ("kind".to_string(), Json::Str(r.kind.clone())),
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
                    ];
                    push_meta_origin_fields(&mut pairs, &r.record, has_origin_meta);
                    Json::Object(pairs)
                })
                .collect();

            let prop_str_json: Vec<Json> = strengthening_rows
                .iter()
                .zip(strengthening_records.iter())
                .map(|(c, rec)| {
                    let mut pairs = vec![
                        ("prop_id".to_string(), Json::Str(c.prop_id.clone())),
                        ("label".to_string(), Json::Str(c.label.clone())),
                        ("kind".to_string(), Json::Str(c.kind.clone())),
                        ("status".to_string(), Json::Str(c.status.clone())),
                        ("raw_status".to_string(), Json::Str(c.raw_status.clone())),
                        ("allow_stronger".to_string(), Json::Bool(c.allow_stronger)),
                    ];
                    push_meta_origin_fields(&mut pairs, rec, has_origin_meta);
                    Json::Object(pairs)
                })
                .collect();

            let liv_json: Vec<Json> = liveness_rows
                .iter()
                .map(|r| {
                    let mut pairs = vec![
                        ("label".to_string(), Json::Str(r.label.clone())),
                        ("kind".to_string(), Json::Str(r.kind.clone())),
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
                    ];
                    push_meta_origin_fields(&mut pairs, &r.record, has_origin_meta);
                    Json::Object(pairs)
                })
                .collect();

            let mut report = Json::Object(vec![
                ("domain".to_string(), Json::Str(schema.name.clone())),
                ("base_status".to_string(), Json::Str(base_meta.status.clone())),
                ("mode".to_string(), Json::Str(decl_spec.mode.clone())),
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
            ]);
            attach_meta_summary_fields(
                &mut report,
                &meta_policy,
                &frontend_origins,
                include_synthetic,
                total_excluded_synthetic,
                &all_active_records,
            );
            report
        } else {
            Json::Null
        };
        if let (Some(options @ Json::Object(_)), Json::Object(fields)) = (payload.get("observation"), &mut json_report) {
            let cases = weakening_rows.iter().zip(&mutants).map(|(r, m)| (r.status, m.mutated_text.as_str()));
            let observations = crate::cli::meta_obs::classify(options, &snapshot_text, Some(&schema), cases);
            fields.push(("survivor_observations".into(), observations));
        }


        let mut exit_code = 0i32;
        if mutants.is_empty() && strengthening_rows.is_empty() && liveness_rows.is_empty() {
            if total_excluded_synthetic > 0 {
                logs.push(
                    "[meta] FAIL: no active checks executed after filtering synthetic scaffolding; nothing was shown to matter (pass --include-synthetic to audit synthetic targets)."
                        .to_string(),
                );
            } else {
                logs.push(
                    "[meta] FAIL: no checks executed (no weakening mutants, strengthenable properties, or liveness-support transitions); nothing was shown to matter."
                        .to_string(),
                );
            }
            exit_code = 1;
        } else if survived > 0
            || (strict
                && (reach_warnings > 0
                    || reachability_over_budget
                    || vacuous > 0
                    || inconclusive > 0
                    || prop_failures > 0
                    || liveness_failures > 0))
        {
            exit_code = 1;
        }

        Ok(Json::Object(vec![
            ("exit_code".to_string(), Json::Int(exit_code as i64)),
            (
                "logs".to_string(),
                Json::Array(logs.into_iter().map(Json::Str).collect()),
            ),
            (
                "stderr_logs".to_string(),
                Json::Array(stderr_logs.into_iter().map(Json::Str).collect()),
            ),
            ("json_report".to_string(), json_report),
        ]))
    })();

    match res {
        Ok(j) => (true, j),
        Err(e) => e.to_json_pair(),
    }
}

pub fn run_decl_meta_cli(args: &[String]) -> ExitCode {
    let mut cadical = None;
    let mut kernel = None;
    let mut threads = 4usize;
    let mut domain: Option<String> = None;
    let mut depth: Option<i64> = None;
    let mut auto_steps: Option<i64> = None;
    let mut jobs: Option<i64> = None;
    let mut strict = false;
    let mut verify_mutants_tv = false;
    let mut no_reachability = false;
    let mut check_properties = false;
    let mut traceability = false;
    let mut json_out: Option<PathBuf> = None;
    let mut check_liveness_support = false;
    let mut check_reachability = false;
    let mut include_synthetic = false;
    let mut spec_path_str: Option<String> = None;

    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--domain" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --domain value");
                    return ExitCode::from(2);
                };
                domain = Some(v.clone());
            }
            "--cadical" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --cadical value");
                    return ExitCode::from(2);
                };
                cadical = Some(PathBuf::from(v));
            }
            "--kernel" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --kernel value");
                    return ExitCode::from(2);
                };
                kernel = Some(PathBuf::from(v));
            }
            "--threads" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --threads value");
                    return ExitCode::from(2);
                };
                match v.parse::<usize>() {
                    Ok(n) if n >= 1 => threads = n,
                    _ => {
                        eprintln!("decl-meta: invalid --threads value {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--depth" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --depth value");
                    return ExitCode::from(2);
                };
                match v.parse::<i64>() {
                    Ok(n) => depth = Some(n),
                    Err(_) => {
                        eprintln!("decl-meta: invalid --depth {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--auto-steps" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --auto-steps value");
                    return ExitCode::from(2);
                };
                match v.parse::<i64>() {
                    Ok(n) => auto_steps = Some(n),
                    Err(_) => {
                        eprintln!("decl-meta: invalid --auto-steps {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--jobs" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --jobs value");
                    return ExitCode::from(2);
                };
                match v.parse::<i64>() {
                    Ok(n) => jobs = Some(n),
                    Err(_) => {
                        eprintln!("decl-meta: invalid --jobs {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--strict" => strict = true,
            "--verify-mutants-tv" => verify_mutants_tv = true,
            "--no-reachability" => no_reachability = true,
            "--check-properties" | "--strengthen-properties" => check_properties = true,
            "--traceability" => traceability = true,
            "--json-out" | "--traceability-json" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-meta: missing --json-out value");
                    return ExitCode::from(2);
                };
                json_out = Some(PathBuf::from(v));
            }
            "--check-liveness-support" => check_liveness_support = true,
            "--check-reachability" => check_reachability = true,
            "--include-synthetic" => include_synthetic = true,
            s if s.starts_with('-') => {
                eprintln!("decl-meta: unknown flag {s:?}");
                return ExitCode::from(2);
            }
            s => {
                if spec_path_str.is_some() {
                    eprintln!("decl-meta: unexpected extra argument {s:?}");
                    return ExitCode::from(2);
                }
                spec_path_str = Some(s.to_string());
            }
        }
        i += 1;
    }

    let Some(schema_source) = domain else {
        eprintln!("Usage: xiryu-forge decl-meta --domain <name-or-toml> [options] <spec.dsl>");
        return ExitCode::from(2);
    };
    let Some(spec_path) = spec_path_str else {
        eprintln!("decl-meta: missing <spec.dsl>");
        return ExitCode::from(2);
    };
    let sp = PathBuf::from(&spec_path);
    let spec_text = match fs::read_to_string(&sp) {
        Ok(t) => t,
        Err(e) => {
            eprintln!("decl-meta: cannot read {spec_path}: {e}");
            return ExitCode::from(2);
        }
    };
    let source_name = sp
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| spec_path.clone());
    let base_dir = sp
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .map(|p| p.to_string_lossy().into_owned());
    let cfg = match make_cli_solver_config(cadical, kernel, threads) {
        Ok(c) => c,
        Err(m) => {
            eprintln!("decl-meta error: {m}");
            return ExitCode::from(2);
        }
    };

    let payload = Json::Object(vec![
        ("schema_source".to_string(), Json::Str(schema_source)),
        ("spec_text".to_string(), Json::Str(spec_text)),
        (
            "base_dir".to_string(),
            base_dir.map(Json::Str).unwrap_or(Json::Null),
        ),
        ("source_name".to_string(), Json::Str(source_name)),
        ("depth".to_string(), depth.map(Json::Int).unwrap_or(Json::Null)),
        (
            "auto_steps".to_string(),
            auto_steps.map(Json::Int).unwrap_or(Json::Null),
        ),
        ("jobs".to_string(), jobs.map(Json::Int).unwrap_or(Json::Null)),
        ("strict".to_string(), Json::Bool(strict)),
        (
            "verify_mutants_tv".to_string(),
            Json::Bool(verify_mutants_tv),
        ),
        ("no_reachability".to_string(), Json::Bool(no_reachability)),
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
        (
            "include_synthetic".to_string(),
            Json::Bool(include_synthetic),
        ),
    ]);

    let (ok_rpc, resp) = handle_decl_meta(&cfg, &payload);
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
        } else if ekind == "annotation" {
            eprintln!("[xiryu] ANNOTATION ERROR: {msg}");
        } else {
            eprintln!("[xiryu] ERROR: {msg}");
        }
        return ExitCode::from(2);
    }

    if let Some(arr) = resp.get("stderr_logs").and_then(Json::as_array) {
        for item in arr {
            if let Some(line) = item.as_str() {
                eprintln!("{line}");
            }
        }
    }
    if let Err(m) = write_report_then_logs(&resp, json_out.as_deref()) {
        eprintln!("[xiryu] ERROR: {m}");
        return ExitCode::from(2);
    }
    let code = resp
        .get("exit_code")
        .and_then(Json::as_i64)
        .unwrap_or(2)
        .clamp(0, 255) as u8;
    ExitCode::from(code)
}

/// The `meta` mutations of a declarative spec, neither solved nor run.
pub fn mutants(schema: &DeclarativeSchema, text: &str, base_dir: Option<&Path>, source_name: Option<&str>) -> Result<Mutants, CliErr> {
    let spec_err = |e: xiryu_decl_ir::DeclError| CliErr::spec(e.message);
    let source_name = Some(source_name.unwrap_or("<spec>"));
    let lines = resolve_includes(text, &schema.keywords["include"], schema.features.includes, base_dir, source_name).map_err(spec_err)?;
    let original = format!("{}\n", lines.iter().map(|l| l.text.as_str()).collect::<Vec<_>>().join("\n"));
    let opts = ParseOptions { base_dir: None, source_name, ..Default::default() };
    let spec = parse_declarative_spec(schema, &original, &opts).map_err(spec_err)?;
    let weakening = generate_decl_mutants(schema, &spec, &lines, source_name);
    let liveness = generate_decl_liveness_support_mutants(schema, &spec.states, &lines);
    let sources = extract_declarative_properties(schema, &spec, &lines);
    let strengthening = generate_decl_prop_strengthening_mutants(schema, &spec, &lines, &sources);

    let row = |id: String, category, kind: String, property: Option<String>, m: MutantCase| Mutant {
        id,
        category,
        kind,
        allow_redundant: m.allow_redundant,
        property,
        file: lines[m.line_idx].file.clone(),
        line: lines[m.line_idx].line_no,
        original_line: lines[m.line_idx].text.clone(),
        label: m.label,
        text: m.mutated_text,
    };
    let mut each = vec![];
    for (letter, category, group) in [("M", "weakening", weakening), ("L", "liveness_support", liveness)] {
        each.extend(group.into_iter().enumerate().map(|(i, m)| row(format!("{letter}{}", i + 1), category, m.kind.clone(), None, m)));
    }
    each.extend(strengthening.into_iter().enumerate().map(|(i, (source, kind, _, m))| {
        row(format!("P{}", i + 1), "property_strengthening", kind.to_string(), Some(source.entry.id), m)
    }));
    Ok(Mutants { format: "declarative", original, each })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use xiryu_decl_xry::emit_xry;

    fn test_cfg_and_templates() -> Option<(SolverConfig, String)> {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
        let tdir = repo_root.join("xiryu-forge/declarative_templates");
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
            (Some(c), Some(k)) => Some((
                SolverConfig {
                    cadical: c,
                    kernel: k,
                    threads: 2,
                    skip_protocol_check: false,
                    cancel: None,
                    parent_cancel: None,
                },
                tdir.to_string_lossy().into_owned(),
            )),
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

    #[test]
    fn mutant_tv_failure_returns_domain_mismatch_and_parent_cancel_aborts() {
        let Some((cfg, tdir)) = test_cfg_and_templates() else {
            return;
        };
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            "state_machine",
            None,
            Some(Path::new(&tdir)),
        )
        .unwrap();
        let dsl_a = "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\nforbid state == s1\n";
        let dsl_b = "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\nforbid state == s0\n";
        let opts = ParseOptions::default();
        let dec_a = parse_declarative_spec(&schema, dsl_a, &opts).unwrap();
        let dec_b = parse_declarative_spec(&schema, dsl_b, &opts).unwrap();
        let xry_b = parse_xry_spec(&emit_xry(&dec_b)).unwrap();
        let sem_a = build_semantics(&dec_a).unwrap();
        let (tv_sem_a, _) = sem_object_to_tv(&sem_a).unwrap();
        let err = run_mutant_tv_and_check(&cfg, &tv_sem_a, &xry_b, "faulty_mutant", &schema.name)
            .expect_err("TV failure on mismatched mutant must return DomainMismatch");
        assert!(matches!(err, DeclRunErr::DomainMismatch(_)), "{err:?}");

        let mut cancelled_cfg = cfg.clone();
        cancelled_cfg.cancel = Some(Arc::new(AtomicBool::new(true)));
        let mutants = vec![MutantCase {
            kind: "delete_constraint".to_string(),
            label: "m1".to_string(),
            mutated_text: dsl_a.to_string(),
            allow_redundant: false,
            assume_target: String::new(),
            line_idx: 0,
            meta_group: None,
            meta_role: None,
        }];
        let cerr = match eval_mutants_parallel(
            &cancelled_cfg,
            &schema,
            &mutants,
            "m.dsl",
            None,
            false,
            Some(2),
            None,
            None,
            100,
        ) {
            Ok(_) => panic!("cancelled parent cfg must abort eval_mutants_parallel"),
            Err(e) => e,
        };
        assert!(matches!(cerr, DeclRunErr::Tool(_)), "{cerr:?}");
    }

    #[test]
    fn decl_meta_runs_reachability_properties_traceability_and_liveness() {
        let Some((cfg, tdir)) = test_cfg_and_templates() else {
            return;
        };
        let dsl = "\
mode bmc
steps 2
states s0, s1
initial s0
var blocked
init blocked
transition go: s0 -> s1 when not blocked
forbid state == s1
";
        let payload = Json::Object(vec![
            ("schema_source".to_string(), Json::Str("state_machine".to_string())),
            ("templates_dir".to_string(), Json::Str(tdir.clone())),
            ("spec_text".to_string(), Json::Str(dsl.to_string())),
            ("source_name".to_string(), Json::Str("test.dsl".to_string())),
            ("check_properties".to_string(), Json::Bool(true)),
            ("traceability".to_string(), Json::Bool(true)),
            ("include_json_report".to_string(), Json::Bool(true)),
        ]);
        let (ok_rpc, resp) = handle_decl_meta(&cfg, &payload);
        assert!(ok_rpc, "{resp:?}");
        assert_eq!(resp.get("exit_code").and_then(Json::as_i64), Some(0));
        let j = resp.get("json_report").unwrap();
        assert_eq!(j.get("domain").and_then(Json::as_str), Some("state_machine"));
        assert_eq!(j.get("base_status").and_then(Json::as_str), Some("VERIFIED"));

        let ltl_dsl = "\
mode ltl_complete
steps 3
states s0, s1
initial s0
# meta:allow-redundant
transition stay0: s0 -> s0
transition go: s0 -> s1
# meta:allow-redundant
transition stay: s1 -> s1
weak_fair go
eventually state == s1
";
        let ltl_payload = Json::Object(vec![
            ("schema_source".to_string(), Json::Str("state_machine".to_string())),
            ("templates_dir".to_string(), Json::Str(tdir)),
            ("spec_text".to_string(), Json::Str(ltl_dsl.to_string())),
            ("source_name".to_string(), Json::Str("ltl.dsl".to_string())),
            ("auto_steps".to_string(), Json::Int(4)),
            ("check_liveness_support".to_string(), Json::Bool(true)),
            ("traceability".to_string(), Json::Bool(true)),
            ("include_json_report".to_string(), Json::Bool(true)),
        ]);
        let (ok_rpc2, resp2) = handle_decl_meta(&cfg, &ltl_payload);
        assert!(ok_rpc2, "{resp2:?}");
        assert_eq!(resp2.get("exit_code").and_then(Json::as_i64), Some(0), "{resp2:?}");
    }
}

/// Thin delegation helper for Tier 2 `VerifiedDomain` `xiryu meta` (`Issue #423`).
/// Kept separate from `handle_decl_meta` to minimize overlap with `#424`.
pub fn handle_verified_domain_meta(
    cfg: &SolverConfig,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
    domain_name: &str,
    source: &str,
    source_name: &str,
    include_synthetic: bool,
    include_json_report: bool,
) -> (bool, Json) {
    crate::verified_domain_registry::run_verified_domain_meta(
        cfg,
        registry,
        domain_name,
        source,
        source_name,
        include_synthetic,
        include_json_report,
    )
}
