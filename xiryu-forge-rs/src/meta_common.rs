//! Shared mutation-audit helpers shared by `xry_meta` (`.xry`) and `decl_meta` (declarative `.dsl`).
//! Exact 1-to-1 ports of `mutator.py` expression structural helpers, directive tag matchers,
//! traceability formatting, counterexample property attribution, and antecedent reachability probes.

use std::collections::{HashMap, HashSet};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use crate::cnf::{eval_ast, BoolAst, DeclKind, Mode, Spec, Val};
use crate::json::Json;
use crate::solver::{SolveError, SolverConfig};
use crate::verify::verify_spec;

/// A deleted directive leaves its preceding annotation block without a target.
/// Keep those lines as ordinary comments so they cannot attach to the next
/// declaration. Like the annotation reader, allow intervening comment lines.
pub(crate) fn detach_deleted_annotations(body: &mut String, deleted_idx: usize) {
    if !body.contains("#:") {
        return;
    }
    let mut pending = Vec::new();
    let mut offset = 0;
    for line in body.split('\n').take(deleted_idx) {
        let trimmed = line.trim_start();
        if trimmed.starts_with("#:") {
            pending.push(offset + line.len() - trimmed.len());
        } else if !trimmed.starts_with('#') {
            pending.clear();
        }
        offset += line.len() + 1;
    }
    for pos in pending {
        body.replace_range(pos..pos + 2, "# ");
    }
}

/// Sanitize untrusted strings so control/non-printable Unicode characters cannot forge CLI lines.
/// Matches `domain_tv.printable` (`py_text.printable`).
pub fn printable(s: &str) -> String {
    if is_all_py_printable(s) {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        if is_py_printable(ch) {
            out.push(ch);
        } else {
            out.push_str(&crate::py_text::escape(ch));
        }
    }
    out
}

fn is_all_py_printable(s: &str) -> bool {
    s.chars().all(is_py_printable)
}

pub use crate::py_text::is_py_printable;

fn has_directive_tag(text: &str, needle: &str, allow_trailing_colon: bool) -> bool {
    let text = text.split("#:").next().unwrap_or(text);
    let bytes = text.as_bytes();
    let nbytes = needle.as_bytes();
    if bytes.len() < nbytes.len() {
        return false;
    }
    let is_prev_bad = |b: u8| b.is_ascii_alphanumeric() || b == b'_' || b == b':' || b == b'-';
    let is_next_bad = |b: u8| {
        b.is_ascii_alphanumeric() || b == b'_' || b == b'-' || (!allow_trailing_colon && b == b':')
    };
    let mut pos = 0usize;
    while let Some(rel) = text[pos..].find(needle) {
        let start = pos + rel;
        let end = start + nbytes.len();
        let prev_ok = start == 0 || !is_prev_bad(bytes[start - 1]);
        let next_ok = end == bytes.len() || !is_next_bad(bytes[end]);
        if prev_ok && next_ok {
            return true;
        }
        pos = start + 1;
    }
    false
}

/// Matches `mutator.has_allow_stronger` (`(?<![A-Za-z0-9_:-])meta:allow-stronger(?![A-Za-z0-9_-])`).
pub fn has_allow_stronger(text: &str) -> bool {
    has_directive_tag(text, "meta:allow-stronger", true)
}

/// Matches `mutator.has_allow_redundant` (`(?<![A-Za-z0-9_:-])meta:allow-redundant(?![A-Za-z0-9_-])`).
pub fn has_allow_redundant_xry(text: &str) -> bool {
    has_directive_tag(text, "meta:allow-redundant", true)
}

/// Matches `declarative_meta._ALLOW_REDUNDANT_RE` (`(?![A-Za-z0-9_:-])`).
pub fn has_allow_redundant_decl(text: &str) -> bool {
    has_directive_tag(text, "meta:allow-redundant", false)
}

/// Matches `declarative_meta._ALLOW_REDUNDANT_ALL_RE` (`(?![A-Za-z0-9_:-])`).
pub fn has_allow_redundant_all(text: &str) -> bool {
    has_directive_tag(text, "meta:allow-redundant:all", false)
}

#[derive(Debug, Clone)]
pub struct PropertyEntry {
    pub id: String,
    pub kind: String, // "forbid" | "eventually" | "always_eventually"
    pub index: usize,
    pub label: String,
    pub allow_stronger: bool,
}

#[derive(Debug, Clone)]
pub struct PropertyCheckOutcome {
    pub prop_id: String,
    pub label: String,
    pub kind: String,
    pub status: String,
    pub raw_status: String,
    pub allow_stronger: bool,
}

/// Matches `mutator.summarize_property_non_triviality`.
pub fn summarize_property_non_triviality(
    checks: &[&PropertyCheckOutcome],
) -> (Option<bool>, &'static str) {
    if checks.is_empty() {
        return (None, "not_checked");
    }
    if checks
        .iter()
        .any(|c| c.status == "STRENGTHENED_SURVIVED" || c.status == "ANTECEDENT_FAILURE")
    {
        return (Some(false), "vacuity_risk");
    }
    if checks.iter().any(|c| c.status == "INCONCLUSIVE") {
        return (None, "inconclusive");
    }
    if checks.iter().any(|c| c.status == "STRONGER_ALLOWED") {
        return (None, "waived");
    }
    (Some(true), "non_trivial")
}

pub fn strip_outer_parens(expr: &str) -> &str {
    let mut s = expr.trim();
    while s.len() >= 2 && s.starts_with('(') && s.ends_with(')') {
        let mut depth = 0i32;
        let mut wraps_all = true;
        let last_idx = s.len() - 1;
        for (i, ch) in s.char_indices() {
            if ch == '(' {
                depth += 1;
            } else if ch == ')' {
                depth -= 1;
                if depth == 0 && i < last_idx {
                    wraps_all = false;
                    break;
                }
            }
        }
        if wraps_all && depth == 0 {
            s = s[1..s.len() - 1].trim();
        } else {
            break;
        }
    }
    s
}

/// Return inner expression if `expr` is strictly `not (<inner>)`, respecting precedence.
pub fn extract_negated_group(expr: &str) -> Option<String> {
    let s = strip_outer_parens(expr);
    let after_not = s.strip_prefix("not")?;
    if let Some(first) = after_not.chars().next() {
        if first.is_ascii_alphanumeric() || first == '_' {
            return None;
        }
    }
    let rest = after_not.trim_start();
    if rest.len() < 2 || !rest.starts_with('(') || !rest.ends_with(')') {
        return None;
    }
    let mut depth = 0i32;
    let last_idx = rest.len() - 1;
    for (i, ch) in rest.char_indices() {
        if ch == '(' {
            depth += 1;
        } else if ch == ')' {
            depth -= 1;
            if depth == 0 && i < last_idx {
                return None;
            }
        }
    }
    if depth != 0 {
        return None;
    }
    Some(rest[1..rest.len() - 1].trim().to_string())
}

/// Split boolean expression into top-level `and` conjuncts outside parens/brackets.
pub fn split_top_level_and(expr: &str) -> Vec<String> {
    let s = strip_outer_parens(expr);
    if s.is_empty() {
        return vec![s.to_string()];
    }
    let bytes = s.as_bytes();
    let n = bytes.len();
    let mut pdepth = 0usize;
    let mut bdepth = 0usize;
    let mut split_spans: Vec<(usize, usize)> = Vec::new();
    let mut i = 0usize;
    while i < n {
        let b = bytes[i];
        if b == b'(' {
            pdepth += 1;
            i += 1;
        } else if b == b')' {
            pdepth = pdepth.saturating_sub(1);
            i += 1;
        } else if b == b'[' {
            bdepth += 1;
            i += 1;
        } else if b == b']' {
            bdepth = bdepth.saturating_sub(1);
            i += 1;
        } else if pdepth == 0 && bdepth == 0 {
            if bytes[i..].starts_with(b"<->") || bytes[i..].starts_with(b"->") {
                return vec![s.to_string()];
            }
            if b.is_ascii_alphabetic() || b == b'_' {
                let mut j = i;
                while j < n && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                    j += 1;
                }
                let word = &s[i..j];
                if word == "or" {
                    return vec![s.to_string()];
                }
                if word == "and" {
                    split_spans.push((i, j));
                }
                i = j;
            } else if !b.is_ascii() {
                let ch = s[i..].chars().next().unwrap();
                i += ch.len_utf8();
            } else {
                i += 1;
            }
        } else if !b.is_ascii() {
            let ch = s[i..].chars().next().unwrap();
            i += ch.len_utf8();
        } else {
            i += 1;
        }
    }
    if split_spans.is_empty() {
        return vec![s.to_string()];
    }
    let mut parts = Vec::with_capacity(split_spans.len() + 1);
    let mut prev = 0usize;
    for (start, end) in split_spans {
        let chunk = s[prev..start].trim();
        if chunk.is_empty() {
            return vec![s.to_string()];
        }
        parts.push(chunk.to_string());
        prev = end;
    }
    let tail = s[prev..].trim();
    if tail.is_empty() {
        return vec![s.to_string()];
    }
    parts.push(tail.to_string());
    parts
}

/// Split `lhs -> rhs` when there is exactly one top-level `->` and no `<->`.
pub fn split_top_level_imp(expr: &str) -> Option<(String, String)> {
    let s = strip_outer_parens(expr);
    let bytes = s.as_bytes();
    let n = bytes.len();
    if n < 2 {
        return None;
    }
    let mut pdepth = 0usize;
    let mut bdepth = 0usize;
    let mut arrows: Vec<usize> = Vec::new();
    let mut i = 0usize;
    while i < n - 1 {
        let b = bytes[i];
        if b == b'(' {
            pdepth += 1;
            i += 1;
        } else if b == b')' {
            pdepth = pdepth.saturating_sub(1);
            i += 1;
        } else if b == b'[' {
            bdepth += 1;
            i += 1;
        } else if b == b']' {
            bdepth = bdepth.saturating_sub(1);
            i += 1;
        } else if pdepth == 0 && bdepth == 0 {
            if bytes[i..].starts_with(b"<->") {
                return None;
            }
            if bytes[i..].starts_with(b"->") {
                arrows.push(i);
                i += 2;
            } else if !b.is_ascii() {
                let ch = s[i..].chars().next().unwrap();
                i += ch.len_utf8();
            } else {
                i += 1;
            }
        } else if !b.is_ascii() {
            let ch = s[i..].chars().next().unwrap();
            i += ch.len_utf8();
        } else {
            i += 1;
        }
    }
    if arrows.len() != 1 {
        return None;
    }
    let idx = arrows[0];
    let lhs = s[..idx].trim();
    let rhs = s[idx + 2..].trim();
    if lhs.is_empty() || rhs.is_empty() {
        return None;
    }
    Some((lhs.to_string(), rhs.to_string()))
}

fn parse_simple_int_cmp(sub: &str) -> Option<(String, &'static str, i64)> {
    let bytes = sub.as_bytes();
    let n = bytes.len();
    if n == 0 || !(bytes[0].is_ascii_alphabetic() || bytes[0] == b'_') {
        return None;
    }
    let mut j = 1usize;
    while j < n && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
        j += 1;
    }
    let var = &sub[..j];
    let mut k = j;
    while k < n && bytes[k].is_ascii_whitespace() {
        k += 1;
    }
    let (op, op_len): (&'static str, usize) = if bytes[k..].starts_with(b">=") {
        (">=", 2)
    } else if bytes[k..].starts_with(b"<=") {
        ("<=", 2)
    } else if bytes[k..].starts_with(b">") {
        (">", 1)
    } else if bytes[k..].starts_with(b"<") {
        ("<", 1)
    } else {
        return None;
    };
    let mut m = k + op_len;
    while m < n && bytes[m].is_ascii_whitespace() {
        m += 1;
    }
    if m >= n {
        return None;
    }
    let num_str = &sub[m..];
    let num_bytes = num_str.as_bytes();
    let mut dstart = 0usize;
    if num_bytes[0] == b'-' {
        dstart = 1;
    }
    if dstart >= num_bytes.len() || !num_bytes[dstart..].iter().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let val = num_str.parse::<i64>().ok()?;
    Some((var.to_string(), op, val))
}

fn positive_cmp_spans_walk(
    expr: &str,
    seg_start: usize,
    seg_end: usize,
    pol: bool,
    results: &mut Vec<(usize, usize, String, &'static str, i64)>,
) {
    let raw = &expr[seg_start..seg_end];
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return;
    }
    let lead_ws = raw.len() - raw.trim_start().len();
    let trail_ws = raw.len() - raw.trim_end().len();
    let s0 = seg_start + lead_ws;
    let s1 = seg_end - trail_ws;
    let sub_s = &expr[s0..s1];
    if sub_s.len() >= 2 && sub_s.starts_with('(') && sub_s.ends_with(')') {
        let mut depth = 0i32;
        let mut wraps = true;
        let last_k = sub_s.len() - 1;
        for (k, ch) in sub_s.char_indices() {
            if ch == '(' {
                depth += 1;
            } else if ch == ')' {
                depth -= 1;
                if depth == 0 && k < last_k {
                    wraps = false;
                    break;
                }
            }
        }
        if wraps && depth == 0 {
            positive_cmp_spans_walk(expr, s0 + 1, s1 - 1, pol, results);
            return;
        }
    }

    let bytes = expr.as_bytes();
    let mut pdepth = 0usize;
    let mut bdepth = 0usize;
    let mut has_iff = false;
    let mut imp_pos: Option<usize> = None;
    let mut split_seps: Vec<(usize, usize)> = Vec::new();
    let mut i = s0;
    while i < s1 {
        let b = bytes[i];
        if b == b'(' {
            pdepth += 1;
            i += 1;
        } else if b == b')' {
            pdepth = pdepth.saturating_sub(1);
            i += 1;
        } else if b == b'[' {
            bdepth += 1;
            i += 1;
        } else if b == b']' {
            bdepth = bdepth.saturating_sub(1);
            i += 1;
        } else if pdepth == 0 && bdepth == 0 {
            if bytes[i..].starts_with(b"<->") {
                has_iff = true;
                break;
            }
            if bytes[i..].starts_with(b"->") {
                if imp_pos.is_some() {
                    has_iff = true;
                    break;
                }
                imp_pos = Some(i);
                i += 2;
            } else if b.is_ascii_alphabetic() || b == b'_' {
                let mut j = i;
                while j < s1 && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                    j += 1;
                }
                let w = &expr[i..j];
                if w == "and" || w == "or" {
                    split_seps.push((i, j));
                }
                i = j;
            } else if !b.is_ascii() {
                let ch = expr[i..].chars().next().unwrap();
                i += ch.len_utf8();
            } else {
                i += 1;
            }
        } else if !b.is_ascii() {
            let ch = expr[i..].chars().next().unwrap();
            i += ch.len_utf8();
        } else {
            i += 1;
        }
    }

    if has_iff {
        return;
    }
    if let Some(ip) = imp_pos {
        positive_cmp_spans_walk(expr, s0, ip, !pol, results);
        positive_cmp_spans_walk(expr, ip + 2, s1, pol, results);
        return;
    }
    if !split_seps.is_empty() {
        let mut prev = s0;
        for (a, b) in split_seps {
            positive_cmp_spans_walk(expr, prev, a, pol, results);
            prev = b;
        }
        positive_cmp_spans_walk(expr, prev, s1, pol, results);
        return;
    }

    if !pol {
        return;
    }
    let sub = &expr[s0..s1];
    if sub.starts_with("not ") || sub.starts_with('!') {
        return;
    }
    if let Some((var_name, op, val)) = parse_simple_int_cmp(sub) {
        results.push((s0, s1, var_name, op, val));
    }
}

/// Strengthen bounded integer comparisons occurring in positive polarity (`forbid x >= k` -> `x >= k-1`).
pub fn strengthen_int_comparisons(
    expr: &str,
    int_domains: &HashMap<String, (i64, i64)>,
    is_invariant: bool,
) -> Vec<(String, String)> {
    let mut spans = Vec::new();
    positive_cmp_spans_walk(expr, 0, expr.len(), true, &mut spans);
    let mut out = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    for (start, end, var_name, op, val) in spans {
        let Some(&(lo, hi)) = int_domains.get(&var_name) else {
            continue;
        };
        let new_val: Option<i64> = if !is_invariant {
            match op {
                ">=" => {
                    if val > hi {
                        Some(hi)
                    } else if val > lo && val <= hi {
                        val.checked_sub(1)
                    } else {
                        None
                    }
                }
                ">" => {
                    if val >= hi {
                        hi.checked_sub(1).filter(|&v| v >= lo)
                    } else if val > lo && val < hi {
                        val.checked_sub(1)
                    } else {
                        None
                    }
                }
                "<=" => {
                    if val < lo {
                        Some(lo)
                    } else if val >= lo && val < hi {
                        val.checked_add(1)
                    } else {
                        None
                    }
                }
                "<" => {
                    if val <= lo {
                        lo.checked_add(1).filter(|&v| v <= hi)
                    } else if val > lo && val < hi {
                        val.checked_add(1)
                    } else {
                        None
                    }
                }
                _ => None,
            }
        } else {
            match op {
                "<=" => {
                    if val >= hi {
                        hi.checked_sub(1).filter(|&v| v >= lo)
                    } else if val > lo && val < hi {
                        val.checked_sub(1)
                    } else {
                        None
                    }
                }
                "<" => {
                    if val > hi {
                        Some(hi)
                    } else if lo.checked_add(1).is_some_and(|lp1| val > lp1) && val <= hi {
                        val.checked_sub(1)
                    } else {
                        None
                    }
                }
                ">=" => {
                    if val <= lo {
                        lo.checked_add(1).filter(|&v| v <= hi)
                    } else if val > lo && val < hi {
                        val.checked_add(1)
                    } else {
                        None
                    }
                }
                ">" => {
                    if val < lo {
                        Some(lo)
                    } else if val >= lo && hi.checked_sub(1).is_some_and(|hm1| val < hm1) {
                        val.checked_add(1)
                    } else {
                        None
                    }
                }
                _ => None,
            }
        };
        let Some(nv) = new_val else {
            continue;
        };
        let new_cmp = format!("{var_name} {op} {nv}");
        let mutated = format!("{}{}{}", &expr[..start], new_cmp, &expr[end..]);
        if mutated != expr && seen.insert(mutated.clone()) {
            out.push((format!("{var_name} {op} {val} -> {new_cmp}"), mutated));
        }
    }
    out
}

/// Expand a `Spec` trace row (`Vec<Val>`) into flat `spec.num_atoms` atom bits for `cnf::eval_ast`.
pub fn vals_to_atoms(spec: &Spec, row: &[Val]) -> Vec<bool> {
    let mut atoms = vec![false; spec.num_atoms];
    for (d, v) in spec.decls.iter().zip(row.iter()) {
        match (d.kind, v) {
            (DeclKind::Bool, Val::Bool(b)) => {
                atoms[d.atom_slots[0]] = *b;
            }
            (DeclKind::Enum | DeclKind::Int, _) => {
                if let Some(pos) = d.values.iter().position(|dv| dv == v) {
                    atoms[d.atom_slots[pos]] = true;
                }
            }
            _ => {}
        }
    }
    atoms
}

/// Identify which property IDs are falsified by a concrete counterexample or lasso trace.
/// Exact port of `mutator.identify_violated_properties`.
pub fn identify_violated_properties(
    spec: &Spec,
    entries: &[PropertyEntry],
    trace: Option<&[Vec<Val>]>,
    loop_start: Option<usize>,
) -> Vec<String> {
    let Some(tr) = trace else {
        return Vec::new();
    };
    if tr.is_empty() || entries.is_empty() {
        return Vec::new();
    }
    let atom_rows: Vec<Vec<bool>> = tr.iter().map(|r| vals_to_atoms(spec, r)).collect();
    let n = atom_rows.len();
    let last = &atom_rows[n - 1];
    let mut violated = Vec::new();

    for ent in entries {
        match ent.kind.as_str() {
            "forbid" => {
                if let Some(f_ast) = spec.forbids.get(ent.index) {
                    if eval_ast(f_ast, last, None, None).unwrap_or(false) {
                        violated.push(ent.id.clone());
                    }
                }
            }
            "eventually" => {
                if let Some(goal) = spec.eventuallies.get(ent.index) {
                    if atom_rows
                        .iter()
                        .all(|st| !eval_ast(goal, st, None, None).unwrap_or(false))
                    {
                        violated.push(ent.id.clone());
                    }
                }
            }
            "always_eventually" => {
                if let Some(ls) = loop_start {
                    if ls < n - 1 {
                        if let Some((trig, goal)) = spec.always_eventuallies.get(ent.index) {
                            for t0 in 0..(n - 1) {
                                if !eval_ast(trig, &atom_rows[t0], None, None).unwrap_or(false) {
                                    continue;
                                }
                                let tail_start = if t0 < ls { t0 } else { ls };
                                if (tail_start..n).all(|t| {
                                    !eval_ast(goal, &atom_rows[t], None, None).unwrap_or(false)
                                }) {
                                    violated.push(ent.id.clone());
                                    break;
                                }
                            }
                        }
                    }
                }
            }
            _ => {}
        }
    }
    violated
}

/// The BMC Spec that searches for a state satisfying `trig_ast` from init. A derived Spec keeps the
/// name and origin tables of `base_spec` (Issue #119), like `mutator.check_antecedent_reachability`.
pub(crate) fn antecedent_probe(base_spec: &Spec, trig_ast: &BoolAst, steps: usize) -> Spec {
    Spec {
        mode: Mode::Bmc,
        steps,
        decls: base_spec.decls.clone(),
        num_atoms: base_spec.num_atoms,
        inits: base_spec.inits.clone(),
        rules: base_spec.rules.clone(),
        transitions: base_spec.transitions.clone(),
        forbids: vec![trig_ast.clone()],
        eventuallies: Vec::new(),
        always_eventuallies: Vec::new(),
        actions: base_spec.actions.clone(),
        justices: Vec::new(),
        compassions: Vec::new(),
        maps: base_spec.maps.clone(),
        public_names: base_spec.public_names.clone(),
        action_origins: base_spec.action_origins.clone(),
        init_origins: base_spec.init_origins.clone(),
        used_havoc_or_unchanged: base_spec.used_havoc_or_unchanged,
    }
}

/// Check whether LTL `always_eventually (T -> G)` trigger `T` is reachable from init.
/// Exact port of `mutator.check_antecedent_reachability`.
pub fn check_antecedent_reachability(
    cfg: &SolverConfig,
    base_spec: &Spec,
    trig_ast: &BoolAst,
    depth: Option<usize>,
) -> Result<(&'static str, String), SolveError> {
    let bmc_steps = base_spec.steps.max(depth.unwrap_or(0)).max(1);
    let mut bmc_probe = antecedent_probe(base_spec, trig_ast, bmc_steps);
    let bmc_res = verify_spec(cfg, &bmc_probe)?;
    if bmc_res.status == "VIOLATION" {
        return Ok(("REACHABLE", "VIOLATION".to_string()));
    }
    if bmc_res.status == "REJECTED" {
        return Err(SolveError::Tool(format!(
            "antecedent reachability proof rejected: {}",
            bmc_res.detail
        )));
    }
    if bmc_res.status != "VERIFIED" {
        return Ok(("INCONCLUSIVE", bmc_res.status.to_string()));
    }
    if base_spec.mode == Mode::Ltl {
        return Ok(("ANTECEDENT_FAILURE", "VERIFIED".to_string()));
    }

    let start_k = base_spec.steps.max(1);
    let end_k = match depth {
        Some(d) => start_k.max(d),
        None => start_k,
    };
    bmc_probe.mode = Mode::Induction;
    for cur in start_k..=end_k {
        bmc_probe.steps = cur;
        let ind_res = verify_spec(cfg, &bmc_probe)?;
        if ind_res.status == "VERIFIED" {
            return Ok(("ANTECEDENT_FAILURE", "VERIFIED".to_string()));
        }
        if ind_res.status == "VIOLATION" {
            return Ok(("REACHABLE", "VIOLATION".to_string()));
        }
        if ind_res.status == "REJECTED" {
            return Err(SolveError::Tool(format!(
                "antecedent reachability proof rejected: {}",
                ind_res.detail
            )));
        }
        if ind_res.status == "INCONCLUSIVE" && cur < end_k {
            continue;
        }
        return Ok(("INCONCLUSIVE", ind_res.status.to_string()));
    }
    Ok(("INCONCLUSIVE", "INCONCLUSIVE".to_string()))
}

/// Format bidirectional constraint <-> requirement traceability lines.
/// Exact port of `mutator.format_traceability_lines`.
pub fn format_traceability_lines(
    properties: &[PropertyEntry],
    constraint_rows: &[(String, Vec<String>)],
    strengthening_rows: &[PropertyCheckOutcome],
) -> Vec<String> {
    let mut lines = Vec::new();
    let mut by_prop: HashMap<&str, Vec<&str>> = HashMap::new();
    let mut prop_checks: HashMap<&str, Vec<&PropertyCheckOutcome>> = HashMap::new();
    for p in properties {
        by_prop.insert(p.id.as_str(), Vec::new());
        prop_checks.insert(p.id.as_str(), Vec::new());
    }
    for pr in strengthening_rows {
        if let Some(vec) = prop_checks.get_mut(pr.prop_id.as_str()) {
            vec.push(pr);
        }
    }

    lines.push("[meta] Traceability (Constraint -> Witnessed Violated Requirements):".to_string());
    let mut any_mapped = false;
    for (lbl, vprops) in constraint_rows {
        if !vprops.is_empty() {
            any_mapped = true;
            lines.push(format!("[meta]   {lbl}  ->  {}", vprops.join(", ")));
            for pid in vprops {
                if let Some(vec) = by_prop.get_mut(pid.as_str()) {
                    vec.push(lbl.as_str());
                }
            }
        }
    }
    if !any_mapped {
        lines.push("[meta]   (no constraint mapped to a violated requirement)".to_string());
    }

    lines.push(
        "[meta] Traceability (Requirement -> Witnessed Protecting Constraints & Non-Triviality):"
            .to_string(),
    );
    for p in properties {
        let prots = by_prop.get(p.id.as_str()).map(Vec::as_slice).unwrap_or(&[]);
        let prot_txt = if prots.is_empty() {
            "(none)".to_string()
        } else {
            prots.join(", ")
        };
        let checks = prop_checks
            .get(p.id.as_str())
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        let (_, nt_status) = summarize_property_non_triviality(checks);
        let nt_txt = match nt_status {
            "not_checked" => "not checked",
            "vacuity_risk" => "VACUITY RISK",
            "inconclusive" => "INCONCLUSIVE",
            "waived" => "STRONGER (allowed)",
            _ => "NON-TRIVIAL",
        };
        lines.push(format!(
            "[meta]   {} ({}: {}): non_trivial={nt_txt}; protected_by=[{prot_txt}]",
            p.id, p.kind, p.label
        ));
    }
    lines
}

/// Partition inner solver thread count safely across concurrent mutant worker threads.
pub fn make_worker_solver_cfg(
    cfg: &SolverConfig,
    workers: usize,
    cancel: Arc<AtomicBool>,
) -> SolverConfig {
    let per_worker_threads = (cfg.threads / workers.max(1)).max(1);
    SolverConfig {
        cadical: cfg.cadical.clone(),
        kernel: cfg.kernel.clone(),
        threads: per_worker_threads,
        skip_protocol_check: true,
        cancel: Some(cancel),
        parent_cancel: cfg.cancel.clone().or_else(|| cfg.parent_cancel.clone()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Issue #119: the probe Spec of the antecedent check keeps the name and origin tables, so the
    /// derived search never sees a spec whose internal names it cannot publicize.
    #[test]
    fn antecedent_probe_keeps_name_and_origin_tables() {
        let base = crate::xry_parser::parse_xry_spec(
            "mode ltl\nsteps 4\nset req : a | b = {}\n\
             action raise(k in req): not req[k] => next.req[k]\n\
             action serve(k in req): req[k] => not next.req[k]\n\
             fair not req[a]\nalways_eventually req[a] -> not req[a]\n",
        )
        .expect("spec parses");
        let trig = base.always_eventuallies[0].0.clone();
        let probe = antecedent_probe(&base, &trig, 4);
        let mut public: Vec<&str> = probe.public_names.values().map(String::as_str).collect();
        public.sort_unstable();
        assert_eq!(public, ["raise(a)", "raise(b)", "req[a]", "req[b]", "serve(a)", "serve(b)"]);
        assert_eq!(probe.public_names, base.public_names);
        assert_eq!(probe.maps, base.maps);
        assert_eq!(probe.action_origins, base.action_origins);
        assert_eq!(probe.init_origins, base.init_origins);
        assert_eq!(probe.mode, Mode::Bmc);
        assert_eq!(probe.forbids.len(), 1);
    }

    #[test]
    fn expr_structural_helpers_match_mutator_rules() {
        assert_eq!(strip_outer_parens("  ((a and b)) "), "a and b");
        assert_eq!(strip_outer_parens("(a) and (b)"), "(a) and (b)");

        assert_eq!(
            extract_negated_group("not (a and b)"),
            Some("a and b".to_string())
        );
        assert_eq!(extract_negated_group("not a and b"), None);
        assert_eq!(extract_negated_group("not (a) and (b)"), None);
        assert_eq!(extract_negated_group("notify(a)"), None);

        assert_eq!(
            split_top_level_and("a and (b or c) and d[0]"),
            vec!["a", "(b or c)", "d[0]"]
        );
        assert_eq!(split_top_level_and("a and b or c"), vec!["a and b or c"]);
        assert_eq!(split_top_level_and("a -> b and c"), vec!["a -> b and c"]);

        assert_eq!(
            split_top_level_imp("p and q -> r"),
            Some(("p and q".to_string(), "r".to_string()))
        );
        assert_eq!(split_top_level_imp("a -> b -> c"), None);
        assert_eq!(split_top_level_imp("a <-> b"), None);
    }

    #[test]
    fn int_strengthening_and_directives_work() {
        let mut doms = HashMap::new();
        doms.insert("n".to_string(), (0, 5));

        let f_muts = strengthen_int_comparisons("n >= 3", &doms, false);
        assert_eq!(f_muts, vec![("n >= 3 -> n >= 2".to_string(), "n >= 2".to_string())]);

        let i_muts = strengthen_int_comparisons("p -> n <= 5", &doms, true);
        assert_eq!(
            i_muts,
            vec![("n <= 5 -> n <= 4".to_string(), "p -> n <= 4".to_string())]
        );

        // Antecedent is negative polarity: must not be strengthened
        assert!(strengthen_int_comparisons("n >= 3 -> ok", &doms, false).is_empty());
        // Biconditional blocks polarity analysis
        assert!(strengthen_int_comparisons("n >= 3 <-> ok", &doms, false).is_empty());

        assert!(has_allow_stronger("# meta:allow-stronger: intentional"));
        assert!(!has_allow_stronger("# foo_meta:allow-stronger"));
        assert!(!has_allow_stronger("#: meta:allow-stronger description"));
        assert!(!has_allow_stronger("# note #: meta:allow-stronger"));
        assert!(has_allow_stronger("# meta:allow-stronger #: note"));

        assert!(has_allow_redundant_xry("# meta:allow-redundant: reason"));
        assert!(!has_allow_redundant_xry("#: meta:allow-redundant"));
        assert!(has_allow_redundant_decl("# meta:allow-redundant"));
        assert!(!has_allow_redundant_decl("# meta:allow-redundant:all"));
        assert!(!has_allow_redundant_decl("#: meta:allow-redundant"));
        assert!(!has_allow_redundant_decl("# desc #: meta:allow-redundant"));
        assert!(has_allow_redundant_all("# meta:allow-redundant:all"));
        assert!(!has_allow_redundant_all("#: meta:allow-redundant:all"));

        assert_eq!(printable("ok_α\n\t\x07"), "ok_α\\u{a}\\u{9}\\u{7}");
        assert!(!is_py_printable('\u{00a0}'));
        assert!(!is_py_printable('\u{2003}'));
        assert!(!is_py_printable('\u{3000}'));
    }

    /// The cases of the deleted Python `test_mutator_helpers_unit` (Issue #137 P2b), on the Rust helpers that
    /// native `meta` uses: clamping to the domain, the comparisons that strengthen to nothing, the negated group and
    /// split helpers, and every outcome of the non-triviality summary.
    #[test]
    fn mutator_helper_cases_from_the_python_suite() {
        let mut dom = HashMap::new();
        dom.insert("x".to_string(), (0, 5));
        let s = |e: &str, inv: bool| strengthen_int_comparisons(e, &dom, inv);
        let one = |label: &str, expr: &str| vec![(label.to_string(), expr.to_string())];
        // A bound outside the domain is clamped to its edge before it is strengthened.
        assert_eq!(s("x >= 7", false), one("x >= 7 -> x >= 5", "x >= 5"));
        assert_eq!(s("x <= 7", true), one("x <= 7 -> x <= 4", "x <= 4"));
        // Nothing stronger exists (or the comparison is under `not`): no mutant.
        for (e, inv) in [("not (x >= 3)", false), ("x > 0", false), ("x < 5", false), ("x < 1", true), ("x > 4", true)] {
            assert_eq!(s(e, inv), vec![], "{e} invariant={inv}");
        }

        assert_eq!(split_top_level_and("(a and b) and (c or d)"), vec!["(a and b)", "(c or d)"]);
        assert_eq!(split_top_level_and("((a and b))"), vec!["a", "b"]);
        assert_eq!(
            split_top_level_imp("p and q -> (r and s)"),
            Some(("p and q".to_string(), "(r and s)".to_string()))
        );
        assert_eq!(split_top_level_imp("not (p -> q)"), None);
        assert!(has_allow_stronger("# meta:allow-stronger"));
        assert!(!has_allow_stronger("# meta:allow-stronger2"));
        assert_eq!(extract_negated_group("not_x and y"), None);

        let o = |id: &str, kind: &str, status: &str, raw: &str, allow: bool| PropertyCheckOutcome {
            prop_id: id.into(),
            label: "l".into(),
            kind: kind.into(),
            status: status.into(),
            raw_status: raw.into(),
            allow_stronger: allow,
        };
        assert_eq!(summarize_property_non_triviality(&[]), (None, "not_checked"));
        let waived = o("F1", "conjunct_split", "STRONGER_ALLOWED", "VERIFIED", true);
        assert_eq!(summarize_property_non_triviality(&[&waived]), (None, "waived"));
        let inconclusive = o("F1", "conjunct_split", "INCONCLUSIVE", "INCONCLUSIVE", false);
        assert_eq!(summarize_property_non_triviality(&[&inconclusive]), (None, "inconclusive"));
        let survived = o("F1", "conjunct_split", "STRENGTHENED_SURVIVED", "VERIFIED", false);
        assert_eq!(summarize_property_non_triviality(&[&survived]), (Some(false), "vacuity_risk"));
        let reachable = o("AE1", "antecedent_reachability", "REACHABLE", "VIOLATION", false);
        let weakened = o("AE1", "trigger_weaken", "NON_TRIVIAL", "VIOLATION", false);
        assert_eq!(summarize_property_non_triviality(&[&reachable, &weakened]), (Some(true), "non_trivial"));
        // Precedence: a vacuity risk outranks inconclusive, which outranks waived.
        assert_eq!(summarize_property_non_triviality(&[&waived, &inconclusive]), (None, "inconclusive"));
        assert_eq!(summarize_property_non_triviality(&[&inconclusive, &survived]), (Some(false), "vacuity_risk"));
    }

    #[test]
    fn make_worker_solver_cfg_propagates_parent_cancel() {
        let parent = Arc::new(AtomicBool::new(false));
        let worker = Arc::new(AtomicBool::new(false));
        let base = SolverConfig {
            cadical: std::path::PathBuf::from("cadical"),
            kernel: std::path::PathBuf::from("xiryu-kernel"),
            threads: 4,
            skip_protocol_check: false,
            cancel: Some(Arc::clone(&parent)),
            parent_cancel: None,
        };
        let wcfg = make_worker_solver_cfg(&base, 2, Arc::clone(&worker));
        assert!(!wcfg.is_cancelled());
        parent.store(true, std::sync::atomic::Ordering::Release);
        assert!(wcfg.is_cancelled());

        parent.store(false, std::sync::atomic::Ordering::Release);
        assert!(!wcfg.is_cancelled());
        worker.store(true, std::sync::atomic::Ordering::Release);
        assert!(wcfg.is_cancelled());
    }
}

/// One `meta` mutation of a spec.
pub struct Mutant {
    /// `M1`, `L1` or `P1`.
    pub id: String,
    pub category: &'static str,
    pub kind: String,
    pub allow_redundant: bool,
    pub property: Option<String>,
    pub file: Option<String>,
    pub line: usize,
    pub original_line: String,
    pub label: String,
    /// The whole mutated spec.
    pub text: String,
}

/// The mutations of a spec whose `include` lines are resolved.
pub struct Mutants {
    pub format: &'static str,
    pub original: String,
    pub each: Vec<Mutant>,
}

impl Mutant {
    /// What the mutation can change.
    pub fn scope(&self) -> &'static str {
        if self.category == "property_strengthening" {
            "property_only"
        } else if self.kind.ends_with("fair") {
            "fairness_only"
        } else {
            "transitions"
        }
    }
    pub fn unchanged(&self) -> bool {
        self.scope() != "transitions"
    }
    pub fn class(&self) -> String {
        format!("{} / {} / {}", self.category, self.kind, self.scope())
    }
    pub fn place(&self) -> String {
        self.file.as_ref().map_or_else(|| format!("line {}", self.line), |f| format!("{f}:{}", self.line))
    }
    /// As reports show it; the listing also says whether a redundant one was allowed.
    pub fn fields(&self, listing: bool) -> Vec<(String, Json)> {
        let text = |s: &str| Json::Str(s.to_owned());
        let mut out = vec![
            ("id", text(&self.id)),
            ("category", text(self.category)),
            ("kind", text(&self.kind)),
            ("mutation_scope", text(self.scope())),
            ("leaves_transitions_unchanged", Json::Bool(self.unchanged())),
        ];
        if listing {
            out.push(("allow_redundant", Json::Bool(self.allow_redundant)));
        }
        if let Some(p) = &self.property {
            out.push(("property_id", text(p)));
        }
        let location = vec![
            ("file".to_owned(), self.file.clone().map_or(Json::Null, Json::Str)),
            ("line".to_owned(), Json::Int(self.line as i64)),
            ("original_line".to_owned(), text(&self.original_line)),
        ];
        out.push(("location", Json::Object(location)));
        out.push(("label", text(&self.label)));
        out.into_iter().map(|(k, v)| (k.to_owned(), v)).collect()
    }
}
