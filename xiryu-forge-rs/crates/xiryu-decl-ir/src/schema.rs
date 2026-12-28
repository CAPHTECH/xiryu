//! Schema loader, `extends` merging, keyword validation, macro template checks,
//! alpha-renaming, and DFS cycle detection for declarative DSFL schemas.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};

use crate::ast::{
    DeclError, DeclarativeSchema, EffectMacro, ExprMacro, FeaturesConfig, LimitsConfig,
    PropertyMacro, PropertyParam, SchemaExample,
};
use crate::step_macro_impl::DefaultStepMacroPlanner;
use crate::step_macro_spec::{
    StepMacroDef, StepMacroDefValidationInput, StepMacroLimits, StepMacroPlanner, StepMacroRole,
    StepMacroStepBody, StepMacroStepTemplate,
};
use crate::templates::builtin_template;
use crate::toml::{parse_toml, table_set, TomlVal};

pub const MODES: &[&str] = &["bmc", "induction", "ltl", "ltl_complete"];
pub const MAX_DOMAIN_VALUES: usize = 1024;
pub const MAX_INT_CMP_PRODUCT: usize = 4096;

pub const RENAMEABLE_KEYWORDS_ORDER: &[&str] = &[
    "steps",
    "states",
    "initial",
    "transition",
    "assume",
    "forbid",
];

pub const CANONICAL_KEYWORDS: &[&str] = &[
    "mode",
    "steps",
    "states",
    "initial",
    "roles",
    "user",
    "records",
    "flags",
    "var",
    "counter",
    "int",
    "enum",
    "pool",
    "queue",
    "bag",
    "map",
    "set",
    "rel",
    "struct",
    "type",
    "init",
    "assume",
    "rule",
    "deny",
    "transition",
    "action",
    "havoc",
    "apply",
    "trans",
    "forbid",
    "eventually",
    "always_eventually",
    "fair",
    "weak_fair",
    "strong_fair",
    "include",
];

pub const RESERVED_BASE: &[&str] = &[
    "not",
    "and",
    "or",
    "next",
    "unchanged",
    "true",
    "false",
];

pub const CLAUSE_KEYWORDS: &[&str] = &[
    "when",
    "set",
    "clear",
    "inc",
    "dec",
    "reset",
    "record",
    "clear_record",
    "do",
    "havoc",
    "apply",
];

pub const QUEUE_CLAUSE_KEYWORDS: &[&str] = &["enqueue", "dequeue"];
pub const BAG_CLAUSE_KEYWORDS: &[&str] = &["enqueue", "dequeue", "drop", "duplicate"];
pub const MAP_CLAUSE_KEYWORDS: &[&str] = &["insert", "remove"];

const VALID_PARAM_TYPES: &[&str] = &[
    "state",
    "flag",
    "int",
    "enum",
    "enum_value",
    "record",
    "role",
    "user",
    "expr",
    "state_or_flag",
    "pool",
    "queue",
    "bag",
    "map",
    "set",
    "struct",
];

const VALID_EXPECTS: &[&str] = &[
    "VERIFIED",
    "VIOLATION",
    "VACUOUS",
    "INCONCLUSIVE",
    "SPEC ERROR",
];

const CONTAINER_ATTR_NAMES: &[&str] = &[
    "len", "empty", "full", "head", "contains", "has", "count",
];

pub fn is_ident(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    let b0 = bytes[0];
    if !(b0.is_ascii_alphabetic() || b0 == b'_') {
        return false;
    }
    bytes[1..].iter().all(|&b| b.is_ascii_alphanumeric() || b == b'_')
}

pub fn is_enum_val_ident(s: &str) -> bool {
    !s.is_empty()
        && s.as_bytes()
            .iter()
            .all(|&b| b.is_ascii_alphanumeric() || b == b'_')
}

pub fn is_domain_name(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() || !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

pub fn is_non_renameable_keyword(s: &str) -> bool {
    if RENAMEABLE_KEYWORDS_ORDER.contains(&s) {
        return false;
    }
    CANONICAL_KEYWORDS.contains(&s)
        || RESERVED_BASE.contains(&s)
        || CLAUSE_KEYWORDS.contains(&s)
        || QUEUE_CLAUSE_KEYWORDS.contains(&s)
        || BAG_CLAUSE_KEYWORDS.contains(&s)
        || MAP_CLAUSE_KEYWORDS.contains(&s)
        || matches!(
            s,
            "forall" | "exists" | "count" | "in" | "actor" | "has_role" | "none" | "state" | "by"
        )
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TokKind {
    Ident,
    Int,
    LParen,
    RParen,
    LBrack,
    RBrack,
    Dot,
    Colon,
    Comma,
    Op,
    Ph,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tok {
    pub kind: TokKind,
    pub text: String,
    pub start: usize,
    pub end: usize,
}

pub fn tokenize_expr(expr: &str, ln: Option<usize>, file: Option<&str>) -> Result<Vec<Tok>, DeclError> {
    let bytes = expr.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    let mut toks = Vec::new();
    while i < n {
        let ch = bytes[i];
        if (ch as char).is_ascii_whitespace() {
            i += 1;
            continue;
        }
        // Check multi-char Unicode whitespace if needed via chars
        let rest_str = &expr[i..];
        let first_ch = rest_str.chars().next().unwrap();
        if first_ch.is_whitespace() {
            i += first_ch.len_utf8();
            continue;
        }
        if expr[i..].starts_with("<->") {
            toks.push(Tok { kind: TokKind::Op, text: "<->".to_string(), start: i, end: i + 3 });
            i += 3;
            continue;
        }
        for op in ["->", "==", "!=", "<=", ">="] {
            if expr[i..].starts_with(op) {
                toks.push(Tok { kind: TokKind::Op, text: op.to_string(), start: i, end: i + 2 });
                i += 2;
                continue;
            }
        }
        // Check again if multi-char matched above
        if toks.last().map(|t| t.end == i).unwrap_or(false) && expr[..i].ends_with(|c: char| !c.is_whitespace()) {
            // Note: we used continue above ONLY inside the inner for loop which continued outer? No!
        }
        // Let's write without inner-loop continue trap:
        let multi = if expr[i..].starts_with("<->") {
            Some((TokKind::Op, "<->", 3))
        } else if expr[i..].starts_with("->") {
            Some((TokKind::Op, "->", 2))
        } else if expr[i..].starts_with("==") {
            Some((TokKind::Op, "==", 2))
        } else if expr[i..].starts_with("!=") {
            Some((TokKind::Op, "!=", 2))
        } else if expr[i..].starts_with("<=") {
            Some((TokKind::Op, "<=", 2))
        } else if expr[i..].starts_with(">=") {
            Some((TokKind::Op, ">=", 2))
        } else {
            None
        };
        if let Some((kind, txt, len)) = multi {
            // Avoid double-push from earlier buggy check: restart clean below!
            let _ = (kind, txt, len);
        }
        break;
    }
    tokenize_expr_clean(expr, ln, file)
}

fn tokenize_expr_clean(expr: &str, ln: Option<usize>, file: Option<&str>) -> Result<Vec<Tok>, DeclError> {
    let bytes = expr.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    let mut toks = Vec::new();
    while i < n {
        let ch_first = expr[i..].chars().next().unwrap();
        if ch_first.is_whitespace() {
            i += ch_first.len_utf8();
            continue;
        }
        if expr[i..].starts_with("<->") {
            toks.push(Tok { kind: TokKind::Op, text: "<->".to_string(), start: i, end: i + 3 });
            i += 3;
        } else if expr[i..].starts_with("->") {
            toks.push(Tok { kind: TokKind::Op, text: "->".to_string(), start: i, end: i + 2 });
            i += 2;
        } else if expr[i..].starts_with("==") {
            toks.push(Tok { kind: TokKind::Op, text: "==".to_string(), start: i, end: i + 2 });
            i += 2;
        } else if expr[i..].starts_with("!=") {
            toks.push(Tok { kind: TokKind::Op, text: "!=".to_string(), start: i, end: i + 2 });
            i += 2;
        } else if expr[i..].starts_with("<=") {
            toks.push(Tok { kind: TokKind::Op, text: "<=".to_string(), start: i, end: i + 2 });
            i += 2;
        } else if expr[i..].starts_with(">=") {
            toks.push(Tok { kind: TokKind::Op, text: ">=".to_string(), start: i, end: i + 2 });
            i += 2;
        } else {
            let b = bytes[i];
            match b {
                b'(' => {
                    toks.push(Tok { kind: TokKind::LParen, text: "(".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b')' => {
                    toks.push(Tok { kind: TokKind::RParen, text: ")".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'[' => {
                    toks.push(Tok { kind: TokKind::LBrack, text: "[".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b']' => {
                    toks.push(Tok { kind: TokKind::RBrack, text: "]".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'.' => {
                    toks.push(Tok { kind: TokKind::Dot, text: ".".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b':' => {
                    toks.push(Tok { kind: TokKind::Colon, text: ":".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b',' => {
                    toks.push(Tok { kind: TokKind::Comma, text: ",".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'+' | b'-' | b'<' | b'>' | b'!' | b'@' => {
                    toks.push(Tok {
                        kind: TokKind::Op,
                        text: (b as char).to_string(),
                        start: i,
                        end: i + 1,
                    });
                    i += 1;
                }
                b'0'..=b'9' => {
                    let start = i;
                    while i < n && bytes[i].is_ascii_digit() {
                        i += 1;
                    }
                    toks.push(Tok {
                        kind: TokKind::Int,
                        text: expr[start..i].to_string(),
                        start,
                        end: i,
                    });
                }
                _ if b.is_ascii_alphabetic() || b == b'_' => {
                    let start = i;
                    while i < n && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                        i += 1;
                    }
                    toks.push(Tok {
                        kind: TokKind::Ident,
                        text: expr[start..i].to_string(),
                        start,
                        end: i,
                    });
                }
                _ => {
                    return Err(spec_err(
                        &format!("unexpected character {:?} in expression {:?}", ch_first, expr),
                        ln,
                        file,
                    ));
                }
            }
        }
    }
    Ok(toks)
}

pub fn spec_err(msg: &str, ln: Option<usize>, file: Option<&str>) -> DeclError {
    let full = match (file.filter(|f| !f.is_empty()), ln) {
        (Some(f), Some(l)) => format!("{f}:{l}: {msg}"),
        (None, Some(l)) => format!("line {l}: {msg}"),
        (Some(f), None) => format!("{f}: {msg}"),
        (None, None) => msg.to_string(),
    };
    DeclError::spec(full)
}

pub struct ParsedClauses {
    pub clauses: HashMap<String, String>,
    pub container_ops: Vec<(String, String)>,
    pub apply_calls: Vec<String>,
}

pub fn parse_transition_clauses(
    body: &str,
    ln: Option<usize>,
    file: Option<&str>,
    container_kws: &HashSet<String>,
    havoc_kw: Option<&str>,
    apply_kw: Option<&str>,
) -> Result<ParsedClauses, DeclError> {
    let mut allowed: HashSet<String> = CLAUSE_KEYWORDS
        .iter()
        .copied()
        .filter(|&k| k != "havoc" && k != "apply")
        .map(str::to_string)
        .collect();
    if let Some(hk) = havoc_kw {
        allowed.insert(hk.to_string());
    }
    if let Some(ak) = apply_kw {
        allowed.insert(ak.to_string());
    }
    for ck in container_kws {
        allowed.insert(ck.clone());
    }

    let bytes = body.as_bytes();
    let n = bytes.len();
    let mut spans: Vec<(usize, usize, String)> = Vec::new();
    let mut depth = 0usize;
    let mut i = 0usize;
    while i < n {
        let ch = bytes[i];
        if ch == b'(' {
            depth += 1;
            i += 1;
        } else if ch == b')' && depth > 0 {
            depth -= 1;
            i += 1;
        } else if depth == 0 && (ch.is_ascii_alphabetic() || ch == b'_') {
            let mut j = i;
            while j < n && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                j += 1;
            }
            let word = &body[i..j];
            let prev_ok = i == 0 || body[..i].chars().next_back().map_or(false, char::is_whitespace);
            let next_ok = j < n && body[j..].chars().next().map_or(false, char::is_whitespace);
            if prev_ok && next_ok && allowed.contains(word) {
                spans.push((i, j, word.to_string()));
            }
            i = j;
        } else {
            i += 1;
        }
    }

    let mut clauses = HashMap::new();
    let mut container_ops = Vec::new();
    let mut apply_calls = Vec::new();
    if spans.is_empty() {
        let tr = body.trim();
        if !tr.is_empty() {
            return Err(spec_err(
                &format!("unrecognized trailing transition clause: {tr:?}"),
                ln,
                file,
            ));
        }
        return Ok(ParsedClauses {
            clauses,
            container_ops,
            apply_calls,
        });
    }
    let head_prefix = body[..spans[0].0].trim();
    if !head_prefix.is_empty() {
        return Err(spec_err(
            &format!("unexpected text before `{}`: {:?}", spans[0].2, head_prefix),
            ln,
            file,
        ));
    }
    for idx in 0..spans.len() {
        let (_, e, ref kw) = spans[idx];
        let nxt_start = if idx + 1 < spans.len() { spans[idx + 1].0 } else { n };
        let val = body[e..nxt_start].trim();
        if val.is_empty() {
            return Err(spec_err(&format!("`{kw}` clause cannot be empty"), ln, file));
        }
        if container_kws.contains(kw) {
            container_ops.push((kw.clone(), val.to_string()));
        } else if apply_kw == Some(kw.as_str()) {
            apply_calls.push(val.to_string());
        } else {
            let norm_kw = if havoc_kw == Some(kw.as_str()) {
                "havoc".to_string()
            } else {
                kw.clone()
            };
            if clauses.contains_key(&norm_kw) {
                return Err(spec_err(
                    &format!("duplicate `{kw}` clause in transition"),
                    ln,
                    file,
                ));
            }
            clauses.insert(norm_kw, val.to_string());
        }
    }
    Ok(ParsedClauses {
        clauses,
        container_ops,
        apply_calls,
    })
}

pub fn split_balanced_call(text: &str) -> Option<(String, Vec<String>)> {
    let s = text.trim();
    if s.is_empty() {
        return None;
    }
    let bytes = s.as_bytes();
    if !(bytes[0].is_ascii_alphabetic() || bytes[0] == b'_') {
        return None;
    }
    let mut i = 0usize;
    while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
        i += 1;
    }
    let name = &s[..i];
    let rest = s[i..].trim();
    if rest.is_empty() {
        return Some((name.to_string(), Vec::new()));
    }
    if !rest.starts_with('(') || !rest.ends_with(')') {
        return None;
    }
    let inner = &rest[1..rest.len() - 1];
    if inner.trim().is_empty() {
        return Some((name.to_string(), Vec::new()));
    }
    let mut args = Vec::new();
    let mut pdepth = 0usize;
    let mut bdepth = 0usize;
    let mut cur = String::new();
    for ch in inner.chars() {
        match ch {
            '(' => {
                pdepth += 1;
                cur.push(ch);
            }
            ')' => {
                if pdepth == 0 {
                    return None;
                }
                pdepth -= 1;
                cur.push(ch);
            }
            '[' => {
                bdepth += 1;
                cur.push(ch);
            }
            ']' => {
                if bdepth == 0 {
                    return None;
                }
                bdepth -= 1;
                cur.push(ch);
            }
            ',' if pdepth == 0 && bdepth == 0 => {
                let piece = cur.trim();
                if piece.is_empty() {
                    return None;
                }
                args.push(piece.to_string());
                cur.clear();
            }
            _ => cur.push(ch),
        }
    }
    if pdepth != 0 || bdepth != 0 {
        return None;
    }
    let tail = cur.trim();
    if tail.is_empty() {
        return None;
    }
    args.push(tail.to_string());
    Some((name.to_string(), args))
}

pub fn scan_template_tokens(tmpl: &str, err_fn: &dyn Fn(String) -> DeclError) -> Result<Vec<Tok>, DeclError> {
    let bytes = tmpl.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    let mut toks = Vec::new();
    while i < n {
        let ch_first = tmpl[i..].chars().next().unwrap();
        if ch_first.is_whitespace() {
            i += ch_first.len_utf8();
            continue;
        }
        if bytes[i] == b'{' {
            let start = i;
            i += 1;
            let mut inner = String::new();
            while i < n && bytes[i] != b'{' && bytes[i] != b'}' {
                let c = tmpl[i..].chars().next().unwrap();
                inner.push(c);
                i += c.len_utf8();
            }
            if i >= n || bytes[i] != b'}' {
                return Err(err_fn(format!("unexpected placeholder syntax in template {tmpl:?}")));
            }
            i += 1;
            toks.push(Tok { kind: TokKind::Ph, text: inner, start, end: i });
        } else if tmpl[i..].starts_with("<->") {
            toks.push(Tok { kind: TokKind::Op, text: "<->".to_string(), start: i, end: i + 3 });
            i += 3;
        } else if let Some((op, len)) = if tmpl[i..].starts_with("->") {
            Some(("->", 2))
        } else if tmpl[i..].starts_with("=>") {
            Some(("=>", 2))
        } else if tmpl[i..].starts_with("==") {
            Some(("==", 2))
        } else if tmpl[i..].starts_with("!=") {
            Some(("!=", 2))
        } else if tmpl[i..].starts_with("<=") {
            Some(("<=", 2))
        } else if tmpl[i..].starts_with(">=") {
            Some((">=", 2))
        } else {
            None
        } {
            toks.push(Tok { kind: TokKind::Op, text: op.to_string(), start: i, end: i + len });
            i += len;
        } else {
            let b = bytes[i];
            match b {
                b'(' => {
                    toks.push(Tok { kind: TokKind::LParen, text: "(".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b')' => {
                    toks.push(Tok { kind: TokKind::RParen, text: ")".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'[' => {
                    toks.push(Tok { kind: TokKind::LBrack, text: "[".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b']' => {
                    toks.push(Tok { kind: TokKind::RBrack, text: "]".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'.' => {
                    toks.push(Tok { kind: TokKind::Dot, text: ".".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b':' => {
                    toks.push(Tok { kind: TokKind::Colon, text: ":".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b',' => {
                    toks.push(Tok { kind: TokKind::Comma, text: ",".to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'+' | b'-' | b'<' | b'>' | b'!' | b'@' => {
                    toks.push(Tok { kind: TokKind::Op, text: (b as char).to_string(), start: i, end: i + 1 });
                    i += 1;
                }
                b'0'..=b'9' => {
                    let start = i;
                    while i < n && bytes[i].is_ascii_digit() {
                        i += 1;
                    }
                    toks.push(Tok { kind: TokKind::Int, text: tmpl[start..i].to_string(), start, end: i });
                }
                _ if b.is_ascii_alphabetic() || b == b'_' => {
                    let start = i;
                    while i < n && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                        i += 1;
                    }
                    toks.push(Tok { kind: TokKind::Ident, text: tmpl[start..i].to_string(), start, end: i });
                }
                _ => {
                    return Err(err_fn(format!(
                        "unexpected character {:?} in macro template {:?}",
                        ch_first, tmpl
                    )));
                }
            }
        }
    }
    Ok(toks)
}

pub fn is_bound_var_ref_token(
    toks: &[Tok],
    k: usize,
    bound_names: &HashSet<String>,
    non_bv_lhs: Option<&HashSet<String>>,
) -> bool {
    if k + 1 < toks.len() && toks[k + 1].kind == TokKind::Dot {
        if k >= 1 && toks[k - 1].kind == TokKind::Dot {
            return k >= 2
                && toks[k - 2].kind == TokKind::Ident
                && toks[k - 2].text == "next"
                && !(k >= 3 && toks[k - 3].kind == TokKind::Dot);
        }
        return true;
    }
    if k >= 1 && toks[k - 1].kind == TokKind::Dot {
        return false;
    }
    if k >= 1
        && toks[k - 1].kind == TokKind::Ident
        && (toks[k - 1].text == "in" || toks[k - 1].text == "has_role")
    {
        return false;
    }
    if k >= 3
        && toks[k - 1].kind == TokKind::LParen
        && toks[k - 2].kind == TokKind::Ident
        && matches!(toks[k - 2].text.as_str(), "contains" | "has" | "count")
        && toks[k - 3].kind == TokKind::Dot
    {
        return false;
    }
    if k >= 1 && toks[k - 1].kind == TokKind::Op && (toks[k - 1].text == "==" || toks[k - 1].text == "!=") {
        if k < 2 || (k >= 3 && toks[k - 3].kind == TokKind::Dot) {
            return false;
        }
        let lhs = &toks[k - 2];
        if lhs.kind == TokKind::Ph {
            return true;
        }
        if lhs.kind == TokKind::Ident {
            if let Some(nbv) = non_bv_lhs {
                return !nbv.contains(&lhs.text);
            }
            return bound_names.contains(&lhs.text);
        }
        return false;
    }
    true
}

pub fn alpha_rename_template(
    tmpl: &str,
    alloc_fresh: &mut dyn FnMut() -> String,
) -> Result<String, DeclError> {
    let toks = scan_template_tokens(tmpl, &|m| DeclError::spec(m))?;
    let mut replacements: HashMap<usize, String> = HashMap::new();

    fn walk(
        toks: &[Tok],
        lo: usize,
        hi: usize,
        env: &HashMap<String, String>,
        alloc_fresh: &mut dyn FnMut() -> String,
        replacements: &mut HashMap<usize, String>,
    ) {
        let mut k = lo;
        while k < hi {
            let t = &toks[k];
            if t.kind == TokKind::Ident
                && matches!(t.text.as_str(), "forall" | "exists" | "count")
                && (k == 0 || toks[k - 1].kind != TokKind::Dot)
                && k + 5 < hi
                && toks[k + 1].kind == TokKind::LParen
                && toks[k + 2].kind == TokKind::Ident
                && toks[k + 3].kind == TokKind::Ident
                && toks[k + 3].text == "in"
                && (toks[k + 4].kind == TokKind::Ident || toks[k + 4].kind == TokKind::Ph)
                && toks[k + 5].kind == TokKind::Colon
            {
                let mut depth = 1usize;
                let mut close_idx = k + 2;
                while close_idx < hi && depth > 0 {
                    if toks[close_idx].kind == TokKind::LParen {
                        depth += 1;
                    } else if toks[close_idx].kind == TokKind::RParen {
                        depth -= 1;
                        if depth == 0 {
                            break;
                        }
                    }
                    close_idx += 1;
                }
                let fresh_bv = alloc_fresh();
                let orig_bv = toks[k + 2].text.clone();
                replacements.insert(k + 2, fresh_bv.clone());
                let mut sub_env = env.clone();
                sub_env.insert(orig_bv, fresh_bv);
                walk(toks, k + 6, close_idx, &sub_env, alloc_fresh, replacements);
                k = close_idx + 1;
                continue;
            }
            if t.kind == TokKind::Ident {
                if let Some(fresh) = env.get(&t.text) {
                    let bnames: HashSet<String> = env.keys().cloned().collect();
                    if is_bound_var_ref_token(toks, k, &bnames, None) {
                        replacements.insert(k, fresh.clone());
                    }
                }
            }
            k += 1;
        }
    }

    walk(&toks, 0, toks.len(), &HashMap::new(), alloc_fresh, &mut replacements);
    if replacements.is_empty() {
        return Ok(tmpl.to_string());
    }
    let mut keys: Vec<usize> = replacements.keys().copied().collect();
    keys.sort_unstable();
    let mut out = String::with_capacity(tmpl.len() + 32);
    let mut last_end = 0usize;
    for idx in keys {
        let tok = &toks[idx];
        out.push_str(&tmpl[last_end..tok.start]);
        out.push_str(&replacements[&idx]);
        last_end = tok.end;
    }
    out.push_str(&tmpl[last_end..]);
    Ok(out)
}

pub fn default_limits() -> LimitsConfig {
    LimitsConfig {
        max_steps: 64,
        max_states: 32,
        max_enums: 16,
        max_enum_values: 64,
        max_flags: 32,
        max_ints: 16,
        max_int_width: 64,
        max_roles: 16,
        max_users: 8,
        max_records: 4,
        max_transitions: 128,
        max_pools: 4,
        max_pool_size: 8,
        max_pool_fields: 8,
        max_queues: 4,
        max_queue_cap: 6,
        max_bags: 4,
        max_bag_cap: 6,
        max_bag_items: 16,
        max_maps: 8,
        max_map_cells: 256,
        max_structs: 8,
        max_types: 16,
        max_sequences: crate::sequence_spec::DEFAULT_MAX_SEQUENCES,
        max_sequence_steps: crate::sequence_spec::DEFAULT_MAX_SEQUENCE_STEPS,
        max_step_macros: crate::step_macro_spec::DEFAULT_MAX_STEP_MACROS,
        max_steps_per_macro: crate::step_macro_spec::DEFAULT_MAX_STEPS_PER_MACRO,
        max_step_macro_depth: crate::step_macro_spec::DEFAULT_MAX_STEP_MACRO_DEPTH,
    }
}

pub fn default_features() -> FeaturesConfig {
    FeaturesConfig {
        state_machine: true,
        initial_required: true,
        roles: false,
        users: false,
        flags: true,
        flags_init_false: true,
        vars: true,
        ints: true,
        enums: true,
        init: true,
        assume: true,
        actions: true,
        raw_trans: false,
        raw_forbid: true,
        raw_liveness: true,
        fairness: true,
        includes: true,
        stutter: false,
        default_fairness: "none".to_string(),
        pools: false,
        queues: false,
        bags: false,
        maps: false,
        sequences: false,
    }
}

pub fn active_directives(f: &FeaturesConfig) -> Vec<&'static str> {
    let mut out = vec!["mode", "steps"];
    if f.includes { out.push("include"); }
    if f.state_machine { out.push("states"); out.push("initial"); }
    if f.roles { out.push("roles"); out.push("deny"); }
    if f.users { out.push("user"); out.push("records"); }
    if f.flags { out.push("flags"); }
    if f.vars { out.push("var"); }
    if f.ints { out.push("counter"); out.push("int"); }
    if f.enums { out.push("enum"); }
    if f.init { out.push("init"); }
    if f.assume { out.push("assume"); out.push("rule"); }
    if f.actions {
        out.push("action");
        if f.state_machine {
            out.push("transition");
        }
    }
    if f.raw_trans { out.push("trans"); }
    if f.raw_forbid { out.push("forbid"); }
    if f.raw_liveness { out.push("eventually"); out.push("always_eventually"); }
    if f.fairness { out.push("fair"); out.push("weak_fair"); out.push("strong_fair"); }
    if f.pools { out.push("pool"); }
    if f.queues { out.push("queue"); }
    if f.bags { out.push("bag"); }
    if f.maps {
        out.push("map");
        out.push("set");
        out.push("rel");
        out.push("struct");
        out.push("type");
    }
    if f.sequences {
        out.push("sequence");
    }
    out
}

enum LoadedTomlSource {
    Disk(PathBuf),
    Embedded { name: String, text: &'static str },
}

fn resolve_extends_source(
    ext: &str,
    cur_dir: Option<&Path>,
    templates_dir: Option<&Path>,
) -> Result<LoadedTomlSource, DeclError> {
    if !ext.contains('/') && !ext.contains('\\') && !ext.ends_with(".toml") && is_domain_name(ext) {
        if let Some(tdir) = templates_dir {
            let tp = tdir.join(format!("{ext}.toml"));
            if tp.is_file() {
                return Ok(LoadedTomlSource::Disk(tp));
            }
        }
        if let Some(raw) = builtin_template(ext) {
            return Ok(LoadedTomlSource::Embedded {
                name: ext.to_string(),
                text: raw,
            });
        }
    }
    let Some(dir) = cur_dir else {
        return Err(DeclError::schema(format!(
            "cannot resolve relative `extends` {ext:?} from embedded schema"
        )));
    };
    let mut cand = dir.join(ext);
    if let Ok(canon) = cand.canonicalize() {
        cand = crate::expr::strip_verbatim_prefix(canon);
    }
    if cand.is_dir() {
        cand = cand.join("domain.toml");
    }
    Ok(LoadedTomlSource::Disk(cand))
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum SchemaVisitKey {
    Disk(PathBuf),
    Embedded(String),
}

struct MergedRaw {
    root: Vec<(String, TomlVal)>,
    own_properties: Vec<String>,
    own_expr_macros: Vec<String>,
    own_effect_macros: Vec<String>,
    own_step_macros: Vec<String>,
}

fn read_raw_toml_merged(
    source: &LoadedTomlSource,
    templates_dir: Option<&Path>,
    visited: &mut Vec<SchemaVisitKey>,
) -> Result<MergedRaw, DeclError> {
    let (vkey, label, raw_text, cur_dir): (SchemaVisitKey, String, String, Option<PathBuf>) = match source {
        LoadedTomlSource::Disk(p) => {
            let canon = crate::expr::strip_verbatim_prefix(
                p.canonicalize().unwrap_or_else(|_| p.to_path_buf()),
            );
            if !canon.is_file() {
                return Err(DeclError::schema(format!(
                    "declarative schema file not found: {}",
                    p.display()
                )));
            }
            let text = std::fs::read_to_string(&canon).map_err(|e| {
                DeclError::schema(format!("cannot read declarative schema {}: {e}", canon.display()))
            })?;
            let parent = canon.parent().map(Path::to_path_buf);
            let lbl = canon.display().to_string();
            (SchemaVisitKey::Disk(canon), lbl, text, parent)
        }
        LoadedTomlSource::Embedded { name, text } => (
            SchemaVisitKey::Embedded(name.clone()),
            format!("<builtin:{name}.toml>"),
            (*text).to_string(),
            None,
        ),
    };

    if let Some(idx) = visited.iter().position(|v| v == &vkey) {
        let mut chain: Vec<String> = visited[idx..]
            .iter()
            .map(|k| match k {
                SchemaVisitKey::Disk(p) => p.display().to_string(),
                SchemaVisitKey::Embedded(n) => format!("{n}.toml"),
            })
            .collect();
        chain.push(match &vkey {
            SchemaVisitKey::Disk(p) => p.display().to_string(),
            SchemaVisitKey::Embedded(n) => format!("{n}.toml"),
        });
        return Err(DeclError::schema(format!(
            "circular `extends` in declarative schema: {}",
            chain.join(" -> ")
        )));
    }
    visited.push(vkey);

    let raw_doc = parse_toml(&raw_text)
        .map_err(|e| DeclError::schema(format!("invalid TOML in {label}: {e}")))?;
    let raw_entries = raw_doc
        .as_table()
        .ok_or_else(|| DeclError::schema(format!("{label}: top-level TOML must be a table")))?
        .to_vec();

    const ALLOWED_TOP: &[&str] = &[
        "domain",
        "limits",
        "features",
        "keywords",
        "properties",
        "exprs",
        "effects",
        "steps",
        "defaults",
        "examples",
    ];
    let bad_top: BTreeSet<&str> = raw_entries
        .iter()
        .map(|(k, _)| k.as_str())
        .filter(|k| !ALLOWED_TOP.contains(k))
        .collect();
    if !bad_top.is_empty() {
        return Err(DeclError::schema(format!(
            "{label}: unknown top-level section(s): {:?}",
            bad_top.into_iter().collect::<Vec<_>>()
        )));
    }

    let own_properties: Vec<String> = match raw_doc.get("properties") {
        None => Vec::new(),
        Some(TomlVal::Table(t)) => t.iter().map(|(k, _)| k.clone()).collect(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{label}: [properties] must be a table, got {}",
                other.type_name()
            )));
        }
    };
    let own_expr_macros: Vec<String> = match raw_doc.get("exprs") {
        None => Vec::new(),
        Some(TomlVal::Table(t)) => t.iter().map(|(k, _)| k.clone()).collect(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{label}: [exprs] must be a table, got {}",
                other.type_name()
            )));
        }
    };
    let own_effect_macros: Vec<String> = match raw_doc.get("effects") {
        None => Vec::new(),
        Some(TomlVal::Table(t)) => t.iter().map(|(k, _)| k.clone()).collect(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{label}: [effects] must be a table, got {}",
                other.type_name()
            )));
        }
    };
    let own_step_macros: Vec<String> = match raw_doc.get("steps") {
        None => Vec::new(),
        Some(TomlVal::Table(t)) => t.iter().map(|(k, _)| k.clone()).collect(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{label}: [steps] must be a table, got {}",
                other.type_name()
            )));
        }
    };

    let dom_tbl = match raw_doc.get("domain") {
        Some(TomlVal::Table(t)) => t,
        _ => return Err(DeclError::schema(format!("{label}: missing or non-table [domain] section"))),
    };
    let ext_val = dom_tbl.iter().find(|(k, _)| k == "extends").map(|(_, v)| v);
    if let Some(ev) = ext_val {
        let Some(ext_str) = ev.as_str() else {
            return Err(DeclError::schema(format!(
                "{label}: `[domain].extends` must be a non-empty string"
            )));
        };
        if ext_str.trim().is_empty() {
            return Err(DeclError::schema(format!(
                "{label}: `[domain].extends` must be a non-empty string"
            )));
        }
        let parent_src = resolve_extends_source(ext_str, cur_dir.as_deref(), templates_dir)?;
        let parent = read_raw_toml_merged(&parent_src, templates_dir, visited)?;
        visited.pop();

        let mut merged_root = parent.root;
        // examples are never inherited.
        let child_examples = raw_doc
            .get("examples")
            .cloned()
            .unwrap_or_else(|| TomlVal::Array(Vec::new()));
        table_set(&mut merged_root, "examples".to_string(), child_examples);

        // [domain]
        let mut child_dom: Vec<(String, TomlVal)> = dom_tbl
            .iter()
            .filter(|(k, _)| k != "extends")
            .cloned()
            .collect();
        let mut parent_dom: Vec<(String, TomlVal)> = merged_root
            .iter()
            .find(|(k, _)| k == "domain")
            .and_then(|(_, v)| v.as_table())
            .map(|t| t.to_vec())
            .unwrap_or_default();

        let child_has_default_mode = child_dom.iter().find(|(k, _)| k == "default_mode").and_then(|(_, v)| v.as_str()).map(str::to_string);
        let child_has_allowed = child_dom.iter().any(|(k, _)| k == "allowed_modes");
        if let Some(dm) = child_has_default_mode {
            if !child_has_allowed {
                let mut cur_allowed: Vec<String> = parent_dom
                    .iter()
                    .find(|(k, _)| k == "allowed_modes")
                    .and_then(|(_, v)| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(TomlVal::as_str)
                            .map(str::to_string)
                            .collect()
                    })
                    .unwrap_or_else(|| {
                        let pdm = parent_dom
                            .iter()
                            .find(|(k, _)| k == "default_mode")
                            .and_then(|(_, v)| v.as_str())
                            .unwrap_or("bmc");
                        vec![pdm.to_string()]
                    });
                if !cur_allowed.contains(&dm) {
                    cur_allowed.insert(0, dm);
                }
                table_set(
                    &mut parent_dom,
                    "allowed_modes".to_string(),
                    TomlVal::Array(cur_allowed.into_iter().map(TomlVal::Str).collect()),
                );
            }
        }
        for (k, v) in child_dom.drain(..) {
            table_set(&mut parent_dom, k, v);
        }
        table_set(&mut merged_root, "domain".to_string(), TomlVal::Table(parent_dom));

        // shallow sections: limits, features, keywords
        for sec in ["limits", "features", "keywords"] {
            if let Some(csec) = raw_doc.get(sec) {
                let ctbl = csec.as_table().ok_or_else(|| {
                    DeclError::schema(format!("{label}: [{sec}] must be a table, got {}", csec.type_name()))
                })?;
                let mut ptbl = merged_root
                    .iter()
                    .find(|(k, _)| k == sec)
                    .and_then(|(_, v)| v.as_table())
                    .map(|t| t.to_vec())
                    .unwrap_or_default();
                for (k, v) in ctbl {
                    table_set(&mut ptbl, k.clone(), v.clone());
                }
                table_set(&mut merged_root, sec.to_string(), TomlVal::Table(ptbl));
            }
        }

        // per-macro sections: properties, exprs, effects, steps
        for sec in ["properties", "exprs", "effects", "steps"] {
            if let Some(csec) = raw_doc.get(sec) {
                let ctbl = csec.as_table().ok_or_else(|| {
                    DeclError::schema(format!("{label}: [{sec}] must be a table, got {}", csec.type_name()))
                })?;
                let mut ptbl = merged_root
                    .iter()
                    .find(|(k, _)| k == sec)
                    .and_then(|(_, v)| v.as_table())
                    .map(|t| t.to_vec())
                    .unwrap_or_default();
                for (k, v) in ctbl {
                    table_set(&mut ptbl, k.clone(), v.clone());
                }
                table_set(&mut merged_root, sec.to_string(), TomlVal::Table(ptbl));
            }
        }

        // defaults: concatenate lists
        if let Some(cdef) = raw_doc.get("defaults") {
            let ctbl = cdef.as_table().ok_or_else(|| {
                DeclError::schema(format!("{label}: [defaults] must be a table, got {}", cdef.type_name()))
            })?;
            let mut ptbl = merged_root
                .iter()
                .find(|(k, _)| k == "defaults")
                .and_then(|(_, v)| v.as_table())
                .map(|t| t.to_vec())
                .unwrap_or_default();
            for (dk, dv) in ctbl {
                let carr = dv.as_array().ok_or_else(|| {
                    DeclError::schema(format!("{label}: `[defaults].{dk}` must be a list"))
                })?;
                let mut p_arr = ptbl
                    .iter()
                    .find(|(k, _)| k == dk)
                    .and_then(|(_, v)| v.as_array())
                    .map(|a| a.to_vec())
                    .unwrap_or_default();
                p_arr.extend(carr.iter().cloned());
                table_set(&mut ptbl, dk.clone(), TomlVal::Array(p_arr));
            }
            table_set(&mut merged_root, "defaults".to_string(), TomlVal::Table(ptbl));
        }

        return Ok(MergedRaw {
            root: merged_root,
            own_properties,
            own_expr_macros,
            own_effect_macros,
            own_step_macros,
        });
    }

    visited.pop();
    Ok(MergedRaw {
        root: raw_entries,
        own_properties,
        own_expr_macros,
        own_effect_macros,
        own_step_macros,
    })
}

fn require_table<'a>(root: &'a [(String, TomlVal)], key: &str, ctx: &str) -> Result<&'a [(String, TomlVal)], DeclError> {
    match root.iter().find(|(k, _)| k == key) {
        None => Ok(&[]),
        Some((_, TomlVal::Table(t))) => Ok(t.as_slice()),
        Some((_, other)) => Err(DeclError::schema(format!(
            "{ctx}: [{key}] must be a table, got {}",
            other.type_name()
        ))),
    }
}

fn tbl_get<'a>(tbl: &'a [(String, TomlVal)], key: &str) -> Option<&'a TomlVal> {
    tbl.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

fn parse_macro_params_and_distinct(
    tbl: &[(String, TomlVal)],
    sec_label: &str,
    forbid_when_param: bool,
) -> Result<(Vec<PropertyParam>, Vec<(String, String)>), DeclError> {
    let raw_params = match tbl_get(tbl, "params") {
        None => Vec::new(),
        Some(TomlVal::Array(a)) => a.clone(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{sec_label}.params must be a list of {{name, type}} tables, got {}",
                other.type_name()
            )));
        }
    };
    let mut params = Vec::new();
    let mut seen_pnames = HashSet::new();
    for item in raw_params {
        let Some(ptbl) = item.as_table() else {
            return Err(DeclError::schema(format!(
                "{sec_label}.params entries must be tables"
            )));
        };
        let Some(pn) = tbl_get(ptbl, "name").and_then(TomlVal::as_str) else {
            return Err(DeclError::schema(format!(
                "{sec_label}.params entry has invalid 'name'"
            )));
        };
        if !is_ident(pn) {
            return Err(DeclError::schema(format!(
                "{sec_label}.params entry has invalid 'name' {pn:?}"
            )));
        }
        if forbid_when_param && pn == "when" {
            return Err(DeclError::schema(format!(
                "{sec_label}.params cannot declare a parameter named 'when' when `optional_when = true`"
            )));
        }
        if !seen_pnames.insert(pn.to_string()) {
            return Err(DeclError::schema(format!(
                "{sec_label}.params duplicate parameter name {pn:?}"
            )));
        }
        let Some(pt) = tbl_get(ptbl, "type").and_then(TomlVal::as_str) else {
            return Err(DeclError::schema(format!(
                "{sec_label}.params[{pn}].type is invalid"
            )));
        };
        if !VALID_PARAM_TYPES.contains(&pt) {
            return Err(DeclError::schema(format!(
                "{sec_label}.params[{pn}].type={pt:?} is invalid"
            )));
        }
        params.push(PropertyParam {
            name: pn.to_string(),
            kind: pt.to_string(),
        });
    }

    let raw_dist = match tbl_get(tbl, "distinct_params") {
        None => Vec::new(),
        Some(TomlVal::Array(a)) => a.clone(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{sec_label}.distinct_params must be a list of [param1, param2] pairs, got {}",
                other.type_name()
            )));
        }
    };
    let mut distinct_params = Vec::new();
    for pair in raw_dist {
        let Some(arr) = pair.as_array() else {
            return Err(DeclError::schema(format!(
                "{sec_label}.distinct_params entries must be 2-element param name lists"
            )));
        };
        if arr.len() != 2 {
            return Err(DeclError::schema(format!(
                "{sec_label}.distinct_params entries must be 2-element param name lists"
            )));
        }
        let (Some(a), Some(b)) = (arr[0].as_str(), arr[1].as_str()) else {
            return Err(DeclError::schema(format!(
                "{sec_label}.distinct_params entries must be strings"
            )));
        };
        if !seen_pnames.contains(a) || !seen_pnames.contains(b) {
            return Err(DeclError::schema(format!(
                "{sec_label}.distinct_params references unknown parameter(s)"
            )));
        }
        distinct_params.push((a.to_string(), b.to_string()));
    }
    Ok((params, distinct_params))
}

fn validate_template_quantifiers_and_dots(
    toks: &[Tok],
    tmpl: &str,
    is_parameterized: bool,
    err_fn: &dyn Fn(String) -> DeclError,
) -> Result<(), DeclError> {
    fn walk(
        toks: &[Tok],
        tmpl: &str,
        lo: usize,
        hi: usize,
        bound_set: &HashSet<String>,
        is_parameterized: bool,
        err_fn: &dyn Fn(String) -> DeclError,
    ) -> Result<(), DeclError> {
        let mut k = lo;
        while k < hi {
            let t = &toks[k];
            if t.kind == TokKind::Ident
                && matches!(t.text.as_str(), "forall" | "exists" | "count")
                && (k == 0 || toks[k - 1].kind != TokKind::Dot)
                && k + 1 < hi
                && toks[k + 1].kind == TokKind::LParen
            {
                if k + 5 >= hi
                    || toks[k + 2].kind != TokKind::Ident
                    || toks[k + 3].kind != TokKind::Ident
                    || toks[k + 3].text != "in"
                    || !(toks[k + 4].kind == TokKind::Ident || toks[k + 4].kind == TokKind::Ph)
                    || toks[k + 5].kind != TokKind::Colon
                {
                    return Err(err_fn(format!(
                        "invalid `{}(...)` quantifier header in template {:?}",
                        t.text, tmpl
                    )));
                }
                let bv = &toks[k + 2].text;
                if bv.contains("__") {
                    return Err(err_fn(format!(
                        "`{}` bound variable {:?} must not contain '__' in template {:?}",
                        t.text, bv, tmpl
                    )));
                }
                if RESERVED_BASE.contains(&bv.as_str())
                    || matches!(
                        bv.as_str(),
                        "in" | "forall" | "exists" | "count" | "actor" | "none" | "has_role" | "state"
                    )
                {
                    return Err(err_fn(format!(
                        "`{}` bound variable {:?} is reserved in template {:?}",
                        t.text, bv, tmpl
                    )));
                }
                if bound_set.contains(bv) {
                    return Err(err_fn(format!(
                        "`{}` bound variable {:?} shadows an enclosing bound variable in {:?}",
                        t.text, bv, tmpl
                    )));
                }
                let mut depth = 1usize;
                let mut close_idx = k + 2;
                while close_idx < hi && depth > 0 {
                    if toks[close_idx].kind == TokKind::LParen {
                        depth += 1;
                    } else if toks[close_idx].kind == TokKind::RParen {
                        depth -= 1;
                        if depth == 0 {
                            break;
                        }
                    }
                    close_idx += 1;
                }
                if depth != 0 || close_idx >= hi {
                    return Err(err_fn(format!(
                        "unclosed `{}(...)` in template {:?}",
                        t.text, tmpl
                    )));
                }
                let mut next_bset = bound_set.clone();
                next_bset.insert(bv.clone());
                walk(toks, tmpl, k + 6, close_idx, &next_bset, is_parameterized, err_fn)?;
                k = close_idx + 1;
                continue;
            }

            if is_parameterized
                && t.kind == TokKind::Ident
                && t.text != "next"
                && !bound_set.contains(&t.text)
                && (k == 0
                    || toks[k - 1].kind != TokKind::Dot
                    || (k >= 2 && toks[k - 2].kind == TokKind::Ident && toks[k - 2].text == "next"))
                && k + 2 < hi
                && toks[k + 1].kind == TokKind::Dot
                && toks[k + 2].kind == TokKind::Ident
                && !CONTAINER_ATTR_NAMES.contains(&toks[k + 2].text.as_str())
            {
                return Err(err_fn(format!(
                    "unbound identifier {:?} in `{}.{}` inside parameterized template {:?}",
                    t.text,
                    t.text,
                    toks[k + 2].text,
                    tmpl
                )));
            }
            k += 1;
        }
        Ok(())
    }

    walk(toks, tmpl, 0, toks.len(), &HashSet::new(), is_parameterized, err_fn)
}

fn check_macro_template(
    ctx_path: &str,
    sec_label: &str,
    tmpl: &TomlVal,
    allowed_placeholders: &HashSet<String>,
    is_parameterized: bool,
) -> Result<String, DeclError> {
    let err_fn = |msg: String| DeclError::schema(format!("{ctx_path}: {msg}"));
    let Some(s) = tmpl.as_str() else {
        return Err(err_fn(format!("{sec_label} must be a non-empty string")));
    };
    if s.trim().is_empty() {
        return Err(err_fn(format!("{sec_label} must be a non-empty string")));
    }
    let toks = scan_template_tokens(s, &err_fn)?;
    for tok in &toks {
        if tok.kind == TokKind::Ph && !allowed_placeholders.contains(&tok.text) {
            return Err(err_fn(format!(
                "{sec_label} references unknown placeholder {{{}}}",
                tok.text
            )));
        }
    }
    let mut paren = 0usize;
    let mut brack = 0usize;
    for tok in &toks {
        match tok.kind {
            TokKind::LParen => paren += 1,
            TokKind::RParen => {
                if paren == 0 {
                    return Err(err_fn(format!("unmatched ')' in {sec_label} {s:?}")));
                }
                paren -= 1;
            }
            TokKind::LBrack => brack += 1,
            TokKind::RBrack => {
                if brack == 0 {
                    return Err(err_fn(format!("unmatched ']' in {sec_label} {s:?}")));
                }
                brack -= 1;
            }
            _ => {}
        }
    }
    if paren != 0 {
        return Err(err_fn(format!("unclosed '(' in {sec_label} {s:?}")));
    }
    if brack != 0 {
        return Err(err_fn(format!("unclosed '[' in {sec_label} {s:?}")));
    }
    validate_template_quantifiers_and_dots(&toks, s, is_parameterized, &err_fn)?;
    Ok(s.to_string())
}

fn check_all_params_referenced(
    ctx_path: &str,
    sec_label: &str,
    params: &[PropertyParam],
    templates: &[&str],
) -> Result<(), DeclError> {
    if params.is_empty() {
        return Ok(());
    }
    let mut used = HashSet::new();
    for tmpl in templates {
        let toks = scan_template_tokens(tmpl, &|m| DeclError::schema(format!("{ctx_path}: {m}")))?;
        for tok in toks {
            if tok.kind == TokKind::Ph {
                used.insert(tok.text);
            }
        }
    }
    let missing: Vec<&str> = params
        .iter()
        .map(|p| p.name.as_str())
        .filter(|n| !used.contains(*n))
        .collect();
    if !missing.is_empty() {
        return Err(DeclError::schema(format!(
            "{ctx_path}: {sec_label} parameter(s) {missing:?} never referenced in template (did you forget braces?)"
        )));
    }
    Ok(())
}

fn validate_macro_name(
    ctx_path: &str,
    section: &str,
    name: &str,
    forbidden: &HashSet<String>,
) -> Result<(), DeclError> {
    if !is_ident(name) {
        return Err(DeclError::schema(format!(
            "{ctx_path}: invalid macro name {name:?} in [{section}]"
        )));
    }
    if name.contains("__") {
        return Err(DeclError::schema(format!(
            "{ctx_path}: macro name {name:?} in [{section}] must not contain '__'"
        )));
    }
    if forbidden.contains(name) {
        return Err(DeclError::schema(format!(
            "{ctx_path}: [{section}.{name}] collides with reserved or keyword name {name:?}"
        )));
    }
    Ok(())
}

fn check_macro_cycles(
    ctx_path: &str,
    kind_label: &str,
    deps: &HashMap<String, Vec<String>>,
) -> Result<(), DeclError> {
    let mut state: HashMap<&str, u8> = HashMap::new(); // 1=visiting, 2=done
    fn dfs<'a>(
        node: &'a str,
        stack: &mut Vec<&'a str>,
        deps: &'a HashMap<String, Vec<String>>,
        state: &mut HashMap<&'a str, u8>,
        ctx_path: &str,
        kind_label: &str,
    ) -> Result<(), DeclError> {
        state.insert(node, 1);
        stack.push(node);
        if let Some(nbrs) = deps.get(node) {
            for nxt in nbrs {
                let st = state.get(nxt.as_str()).copied().unwrap_or(0);
                if st == 1 {
                    let cyc_idx = stack.iter().position(|&s| s == nxt).unwrap_or(0);
                    let mut cycle: Vec<&str> = stack[cyc_idx..].to_vec();
                    cycle.push(nxt.as_str());
                    return Err(DeclError::schema(format!(
                        "{ctx_path}: cyclic {kind_label} reference: {}",
                        cycle.join(" -> ")
                    )));
                }
                if st == 0 {
                    dfs(nxt.as_str(), stack, deps, state, ctx_path, kind_label)?;
                }
            }
        }
        stack.pop();
        state.insert(node, 2);
        Ok(())
    }

    let mut keys: Vec<&str> = deps.keys().map(String::as_str).collect();
    keys.sort_unstable();
    for name in keys {
        if state.get(name).copied().unwrap_or(0) == 0 {
            dfs(name, &mut Vec::new(), deps, &mut state, ctx_path, kind_label)?;
        }
    }
    Ok(())
}

fn replace_placeholders_for_dep_scan(tmpl: &str) -> String {
    let mut out = String::with_capacity(tmpl.len());
    let mut i = 0usize;
    let bytes = tmpl.as_bytes();
    while i < bytes.len() {
        if bytes[i] == b'{' {
            if let Some(rel) = tmpl[i + 1..].find('}') {
                out.push_str("__ph__");
                i = i + 1 + rel + 1;
                continue;
            }
        }
        let c = tmpl[i..].chars().next().unwrap();
        out.push(c);
        i += c.len_utf8();
    }
    out
}

fn extract_expr_macro_refs(tmpl: &str, expr_macro_names: &HashSet<String>) -> Result<Vec<String>, DeclError> {
    let dummy = replace_placeholders_for_dep_scan(tmpl);
    let toks = tokenize_expr(&dummy, None, None)?;
    let mut refs = Vec::new();
    for (k, tok) in toks.iter().enumerate() {
        if tok.kind != TokKind::Ident || !expr_macro_names.contains(&tok.text) {
            continue;
        }
        if k >= 1 && toks[k - 1].kind == TokKind::Dot {
            continue;
        }
        if k >= 1 && toks[k - 1].kind == TokKind::Op && (toks[k - 1].text == "==" || toks[k - 1].text == "!=") {
            continue;
        }
        if k >= 1
            && toks[k - 1].kind == TokKind::Ident
            && (toks[k - 1].text == "has_role" || toks[k - 1].text == "in")
        {
            continue;
        }
        if k >= 2
            && toks[k - 1].kind == TokKind::LParen
            && toks[k - 2].kind == TokKind::Ident
            && matches!(toks[k - 2].text.as_str(), "forall" | "exists" | "count")
        {
            continue;
        }
        refs.push(tok.text.clone());
    }
    Ok(refs)
}

fn extract_effect_macro_refs(
    ctx_path: &str,
    mname: &str,
    clauses_list: &[String],
    effect_macro_names: &HashSet<String>,
    active_ckws: &HashSet<String>,
    havoc_kw: &str,
    apply_kw: &str,
) -> Result<Vec<String>, DeclError> {
    let mut refs = Vec::new();
    let mut total_clauses = 0usize;
    for cl_tmpl in clauses_list {
        let dummy = replace_placeholders_for_dep_scan(cl_tmpl);
        let parsed = parse_transition_clauses(
            &dummy,
            None,
            None,
            active_ckws,
            Some(havoc_kw),
            Some(apply_kw),
        )?;
        total_clauses += parsed.clauses.len() + parsed.container_ops.len() + parsed.apply_calls.len();
        for ac in parsed.apply_calls {
            let Some((target, _)) = split_balanced_call(&ac) else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: [effects.{mname}] invalid `{apply_kw}` call {ac:?}"
                )));
            };
            if !effect_macro_names.contains(&target) {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: [effects.{mname}] `{apply_kw}` references unknown effect macro {target:?}"
                )));
            }
            refs.push(target);
        }
    }
    if total_clauses == 0 {
        return Err(DeclError::schema(format!(
            "{ctx_path}: [effects.{mname}] clauses must produce at least one transition clause"
        )));
    }
    Ok(refs)
}

pub fn load_declarative_schema_from_source(
    source: &str,
    domains_dir: Option<&Path>,
    templates_dir: Option<&Path>,
) -> Result<DeclarativeSchema, DeclError> {
    let resolved_src = resolve_schema_source(source, domains_dir, templates_dir)?;
    let ctx_path = match &resolved_src {
        LoadedTomlSource::Disk(p) => p.display().to_string(),
        LoadedTomlSource::Embedded { name, .. } => format!("<builtin:{name}.toml>"),
    };
    let mut visited = Vec::new();
    let merged = read_raw_toml_merged(&resolved_src, templates_dir, &mut visited)?;
    let root = &merged.root;

    let dom_tbl = require_table(root, "domain", &ctx_path)?;
    let name = tbl_get(dom_tbl, "name")
        .and_then(TomlVal::as_str)
        .filter(|s| is_ident(s))
        .ok_or_else(|| DeclError::schema(format!("{ctx_path}: `[domain].name` must be an identifier")))?
        .to_string();
    let description = match tbl_get(dom_tbl, "description") {
        None => String::new(),
        Some(TomlVal::Str(s)) => s.clone(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[domain].description` must be string, got {}",
                other.type_name()
            )));
        }
    };
    let default_mode = match tbl_get(dom_tbl, "default_mode") {
        None => "bmc".to_string(),
        Some(TomlVal::Str(s)) => s.clone(),
        Some(other) => {
            return Err(DeclError::schema(format!(
                "{ctx_path}: invalid `[domain].default_mode` ({})",
                other.type_name()
            )));
        }
    };
    if !MODES.contains(&default_mode.as_str()) {
        return Err(DeclError::schema(format!(
            "{ctx_path}: invalid `[domain].default_mode` {default_mode:?}"
        )));
    }
    let allowed_modes: Vec<String> = match tbl_get(dom_tbl, "allowed_modes") {
        None => vec![default_mode.clone()],
        Some(TomlVal::Array(arr)) if !arr.is_empty() => {
            let mut out = Vec::with_capacity(arr.len());
            for item in arr {
                let Some(s) = item.as_str() else {
                    return Err(DeclError::schema(format!(
                        "{ctx_path}: invalid `[domain].allowed_modes` item"
                    )));
                };
                if !MODES.contains(&s) {
                    return Err(DeclError::schema(format!(
                        "{ctx_path}: invalid `[domain].allowed_modes` {s:?}"
                    )));
                }
                out.push(s.to_string());
            }
            out
        }
        _ => {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[domain].allowed_modes` must be a non-empty list of modes"
            )));
        }
    };
    if !allowed_modes.contains(&default_mode) {
        return Err(DeclError::schema(format!(
            "{ctx_path}: default_mode {default_mode:?} must be in allowed_modes {allowed_modes:?}"
        )));
    }
    let default_steps: usize = match tbl_get(dom_tbl, "default_steps") {
        None => {
            if matches!(default_mode.as_str(), "ltl" | "ltl_complete") {
                1
            } else {
                5
            }
        }
        Some(TomlVal::Int(n)) if *n >= 0 => *n as usize,
        _ => {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[domain].default_steps` must be a non-negative integer"
            )));
        }
    };

    // [limits]
    let mut limits = default_limits();
    let lim_tbl = require_table(root, "limits", &ctx_path)?;
    for (lk, lv) in lim_tbl {
        let Some(n) = lv.as_int().filter(|&x| x >= 0) else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[limits].{lk}` must be a non-negative integer"
            )));
        };
        let nu = n as usize;
        match lk.as_str() {
            "max_steps" => limits.max_steps = nu,
            "max_states" => limits.max_states = nu,
            "max_enums" => limits.max_enums = nu,
            "max_enum_values" => limits.max_enum_values = nu,
            "max_flags" => limits.max_flags = nu,
            "max_ints" => limits.max_ints = nu,
            "max_int_width" => limits.max_int_width = nu,
            "max_roles" => limits.max_roles = nu,
            "max_users" => limits.max_users = nu,
            "max_records" => limits.max_records = nu,
            "max_transitions" => limits.max_transitions = nu,
            "max_pools" => limits.max_pools = nu,
            "max_pool_size" => limits.max_pool_size = nu,
            "max_pool_fields" => limits.max_pool_fields = nu,
            "max_queues" => limits.max_queues = nu,
            "max_queue_cap" => limits.max_queue_cap = nu,
            "max_bags" => limits.max_bags = nu,
            "max_bag_cap" => limits.max_bag_cap = nu,
            "max_bag_items" => limits.max_bag_items = nu,
            "max_maps" => limits.max_maps = nu,
            "max_map_cells" => limits.max_map_cells = nu,
            "max_structs" => limits.max_structs = nu,
            "max_types" => limits.max_types = nu,
            "max_sequences" => limits.max_sequences = nu,
            "max_sequence_steps" => limits.max_sequence_steps = nu,
            "max_step_macros" => limits.max_step_macros = nu,
            "max_steps_per_macro" => limits.max_steps_per_macro = nu,
            "max_step_macro_depth" => limits.max_step_macro_depth = nu,
            _ => return Err(DeclError::schema(format!("{ctx_path}: unknown `[limits]` key {lk:?}"))),
        }
    }
    if limits.max_enum_values > MAX_DOMAIN_VALUES {
        return Err(DeclError::schema(format!(
            "{ctx_path}: `max_enum_values`={} exceeds {MAX_DOMAIN_VALUES}",
            limits.max_enum_values
        )));
    }
    if limits.max_int_width > MAX_DOMAIN_VALUES {
        return Err(DeclError::schema(format!(
            "{ctx_path}: `max_int_width`={} exceeds {MAX_DOMAIN_VALUES}",
            limits.max_int_width
        )));
    }

    // [features]
    let mut features = default_features();
    let feat_tbl = require_table(root, "features", &ctx_path)?;
    for (fk, fv) in feat_tbl {
        if fk == "default_fairness" {
            let Some(s) = fv.as_str() else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[features].default_fairness` must be 'none', 'weak', or 'strong'"
                )));
            };
            if !matches!(s, "none" | "weak" | "strong") {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[features].default_fairness` must be 'none', 'weak', or 'strong'"
                )));
            }
            features.default_fairness = s.to_string();
        } else {
            let Some(b) = fv.as_bool() else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[features].{fk}` must be a boolean"
                )));
            };
            match fk.as_str() {
                "state_machine" => features.state_machine = b,
                "initial_required" => features.initial_required = b,
                "roles" => features.roles = b,
                "users" => features.users = b,
                "flags" => features.flags = b,
                "flags_init_false" => features.flags_init_false = b,
                "vars" => features.vars = b,
                "ints" => features.ints = b,
                "enums" => features.enums = b,
                "init" => features.init = b,
                "assume" => features.assume = b,
                "actions" => features.actions = b,
                "raw_trans" => features.raw_trans = b,
                "raw_forbid" => features.raw_forbid = b,
                "raw_liveness" => features.raw_liveness = b,
                "fairness" => features.fairness = b,
                "includes" => features.includes = b,
                "stutter" => features.stutter = b,
                "pools" => features.pools = b,
                "queues" => features.queues = b,
                "bags" => features.bags = b,
                "maps" => features.maps = b,
                "sequences" => features.sequences = b,
                _ => return Err(DeclError::schema(format!("{ctx_path}: unknown `[features]` key {fk:?}"))),
            }
        }
    }

    // [keywords]
    let mut keywords: HashMap<String, String> = CANONICAL_KEYWORDS
        .iter()
        .map(|&k| (k.to_string(), k.to_string()))
        .collect();
    if features.sequences {
        keywords.insert("sequence".to_string(), "sequence".to_string());
    }
    let kw_tbl = require_table(root, "keywords", &ctx_path)?;
    for (kk, kv) in kw_tbl {
        if !RENAMEABLE_KEYWORDS_ORDER.contains(&kk.as_str()) {
            let allowed_list = RENAMEABLE_KEYWORDS_ORDER.join(", ");
            if CANONICAL_KEYWORDS.contains(&kk.as_str()) || (features.sequences && kk == "sequence") {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: cannot rename `{kk}`; allowed renameable keywords: {allowed_list}"
                )));
            }
            return Err(DeclError::schema(format!(
                "{ctx_path}: unknown `[keywords]` key {kk:?}; allowed renameable keywords: {allowed_list}"
            )));
        }
        let Some(kvs) = kv.as_str() else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[keywords].{kk}` must be a string identifier, got {}",
                kv.type_name()
            )));
        };
        if !is_ident(kvs) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[keywords].{kk}` must be an identifier, got {kvs:?}"
            )));
        }
        if kvs.contains("__") {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[keywords].{kk}` must not contain '__'"
            )));
        }
        if is_non_renameable_keyword(kvs)
            || (features.sequences && kvs == "sequence")
            || (kvs != kk && RENAMEABLE_KEYWORDS_ORDER.contains(&kvs))
        {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[keywords].{kk}` cannot be renamed to structural or reserved keyword {kvs:?}"
            )));
        }
        keywords.insert(kk.clone(), kvs.to_string());
    }

    let mut active_sorted = active_directives(&features);
    active_sorted.sort_unstable();
    let mut surface_to_canonical = HashMap::new();
    for canon in active_sorted {
        let surf = keywords[canon].clone();
        if let Some(other) = surface_to_canonical.get(&surf) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: duplicate surface keyword {surf:?} for `{other}` and `{canon}`"
            )));
        }
        surface_to_canonical.insert(surf, canon.to_string());
    }

    // [properties.*]
    let mut properties = HashMap::new();
    let props_tbl = require_table(root, "properties", &ctx_path)?;
    for (pname, pval) in props_tbl {
        if !is_ident(pname) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: invalid property macro name {pname:?}"
            )));
        }
        if surface_to_canonical.contains_key(pname.as_str()) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: property macro {pname:?} collides with directive keyword {pname:?}"
            )));
        }
        let Some(ptbl) = pval.as_table() else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[properties.{pname}]` must be a table"
            )));
        };
        let pkind = tbl_get(ptbl, "kind")
            .and_then(TomlVal::as_str)
            .ok_or_else(|| {
                DeclError::schema(format!(
                    "{ctx_path}: `[properties.{pname}].kind` must be 'forbid', 'eventually', 'always_eventually', 'assume', or 'init'"
                ))
            })?;
        if !matches!(pkind, "forbid" | "eventually" | "always_eventually" | "assume" | "init") {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[properties.{pname}].kind` must be 'forbid', 'eventually', 'always_eventually', 'assume', or 'init'"
            )));
        }
        let opt_when = match tbl_get(ptbl, "optional_when") {
            None => false,
            Some(TomlVal::Bool(b)) => *b,
            Some(other) => {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[properties.{pname}].optional_when` must be bool, got {}",
                    other.type_name()
                )));
            }
        };
        let (params, distinct_params) =
            parse_macro_params_and_distinct(ptbl, &format!("[properties.{pname}]"), opt_when)?;
        let mut allowed_phs: HashSet<String> = params.iter().map(|p| p.name.clone()).collect();
        if opt_when {
            allowed_phs.insert("when".to_string());
        }
        let is_param = !params.is_empty();
        let (expr_t, trig_t, goal_t) = if matches!(pkind, "forbid" | "eventually" | "assume" | "init") {
            let Some(ev) = tbl_get(ptbl, "expr") else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[properties.{pname}].expr` must be a non-empty string"
                )));
            };
            let es = check_macro_template(
                &ctx_path,
                &format!("[properties.{pname}].expr"),
                ev,
                &allowed_phs,
                is_param,
            )?;
            check_all_params_referenced(&ctx_path, &format!("[properties.{pname}]"), &params, &[&es])?;
            (es, String::new(), String::new())
        } else {
            let Some(tv) = tbl_get(ptbl, "trigger") else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[properties.{pname}].trigger` must be a non-empty string"
                )));
            };
            let Some(gv) = tbl_get(ptbl, "goal") else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[properties.{pname}].goal` must be a non-empty string"
                )));
            };
            let ts = check_macro_template(
                &ctx_path,
                &format!("[properties.{pname}].trigger"),
                tv,
                &allowed_phs,
                is_param,
            )?;
            let gs = check_macro_template(
                &ctx_path,
                &format!("[properties.{pname}].goal"),
                gv,
                &allowed_phs,
                is_param,
            )?;
            check_all_params_referenced(
                &ctx_path,
                &format!("[properties.{pname}]"),
                &params,
                &[&ts, &gs],
            )?;
            (String::new(), ts, gs)
        };
        properties.insert(
            pname.clone(),
            PropertyMacro {
                name: pname.clone(),
                kind: pkind.to_string(),
                params,
                optional_when: opt_when,
                distinct_params,
                expr: expr_t,
                trigger: trig_t,
                goal: goal_t,
            },
        );
    }

    // Forbidden macro names
    let mut macro_forbidden: HashSet<String> = HashSet::new();
    for s in RESERVED_BASE
        .iter()
        .chain(CLAUSE_KEYWORDS.iter())
        .chain(QUEUE_CLAUSE_KEYWORDS.iter())
        .chain(BAG_CLAUSE_KEYWORDS.iter())
        .chain(MAP_CLAUSE_KEYWORDS.iter())
        .chain(CANONICAL_KEYWORDS.iter())
    {
        macro_forbidden.insert((*s).to_string());
    }
    for s in surface_to_canonical.keys() {
        macro_forbidden.insert(s.clone());
    }
    macro_forbidden.insert(keywords["havoc"].clone());
    macro_forbidden.insert(keywords["apply"].clone());
    for s in ["forall", "exists", "count", "in", "actor", "has_role", "none"] {
        macro_forbidden.insert(s.to_string());
    }
    if features.state_machine {
        macro_forbidden.insert("state".to_string());
    }

    // [exprs.*]
    let mut expr_macros = HashMap::new();
    let exprs_tbl = require_table(root, "exprs", &ctx_path)?;
    for (ename, eval) in exprs_tbl {
        validate_macro_name(&ctx_path, "exprs", ename, &macro_forbidden)?;
        if properties.contains_key(ename.as_str()) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: expression macro {ename:?} collides with `[properties.{ename}]`"
            )));
        }
        let Some(etbl) = eval.as_table() else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[exprs.{ename}]` must be a table"
            )));
        };
        for (ek, _) in etbl {
            if !matches!(ek.as_str(), "params" | "expr" | "distinct_params") {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[exprs.{ename}]` unknown key(s): [{ek:?}]"
                )));
            }
        }
        let (params, distinct_params) =
            parse_macro_params_and_distinct(etbl, &format!("[exprs.{ename}]"), false)?;
        let allowed_phs: HashSet<String> = params.iter().map(|p| p.name.clone()).collect();
        let Some(ev) = tbl_get(etbl, "expr") else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[exprs.{ename}].expr` is required"
            )));
        };
        let es = check_macro_template(
            &ctx_path,
            &format!("[exprs.{ename}].expr"),
            ev,
            &allowed_phs,
            !params.is_empty(),
        )?;
        check_all_params_referenced(&ctx_path, &format!("[exprs.{ename}]"), &params, &[&es])?;
        expr_macros.insert(
            ename.clone(),
            ExprMacro {
                name: ename.clone(),
                params,
                distinct_params,
                expr: es,
            },
        );
    }

    // [effects.*]
    let mut effect_macros = HashMap::new();
    let effs_tbl = require_table(root, "effects", &ctx_path)?;
    for (efname, efval) in effs_tbl {
        validate_macro_name(&ctx_path, "effects", efname, &macro_forbidden)?;
        if properties.contains_key(efname.as_str()) || expr_macros.contains_key(efname.as_str()) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: effect macro {efname:?} collides with existing macro name"
            )));
        }
        let Some(eftbl) = efval.as_table() else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[effects.{efname}]` must be a table"
            )));
        };
        for (ek, _) in eftbl {
            if !matches!(ek.as_str(), "params" | "clauses" | "distinct_params") {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[effects.{efname}]` unknown key(s): [{ek:?}]"
                )));
            }
        }
        let (params, distinct_params) =
            parse_macro_params_and_distinct(eftbl, &format!("[effects.{efname}]"), false)?;
        let allowed_phs: HashSet<String> = params.iter().map(|p| p.name.clone()).collect();
        let is_param = !params.is_empty();
        let raw_clauses = tbl_get(eftbl, "clauses").ok_or_else(|| {
            DeclError::schema(format!(
                "{ctx_path}: `[effects.{efname}].clauses` is required"
            ))
        })?;
        let clause_vals: Vec<TomlVal> = match raw_clauses {
            TomlVal::Str(_) => vec![raw_clauses.clone()],
            TomlVal::Array(a) if !a.is_empty() => a.clone(),
            _ => {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[effects.{efname}].clauses` must be a non-empty string or list of strings"
                )));
            }
        };
        let mut checked_clauses = Vec::with_capacity(clause_vals.len());
        for (ci, cv) in clause_vals.iter().enumerate() {
            checked_clauses.push(check_macro_template(
                &ctx_path,
                &format!("[effects.{efname}].clauses[{ci}]"),
                cv,
                &allowed_phs,
                is_param,
            )?);
        }
        let refs_slice: Vec<&str> = checked_clauses.iter().map(String::as_str).collect();
        check_all_params_referenced(&ctx_path, &format!("[effects.{efname}]"), &params, &refs_slice)?;
        effect_macros.insert(
            efname.clone(),
            EffectMacro {
                name: efname.clone(),
                params,
                distinct_params,
                clauses: checked_clauses,
            },
        );
    }

    // Macro dependency / cycle checks
    if !expr_macros.is_empty() {
        let em_names: HashSet<String> = expr_macros.keys().cloned().collect();
        let mut expr_deps = HashMap::new();
        for (en, em) in &expr_macros {
            expr_deps.insert(en.clone(), extract_expr_macro_refs(&em.expr, &em_names)?);
        }
        check_macro_cycles(&ctx_path, "expression macro", &expr_deps)?;
    }
    if !effect_macros.is_empty() {
        let ef_names: HashSet<String> = effect_macros.keys().cloned().collect();
        let mut active_ckws = HashSet::new();
        if features.queues {
            for k in QUEUE_CLAUSE_KEYWORDS {
                active_ckws.insert((*k).to_string());
            }
        }
        if features.bags {
            for k in BAG_CLAUSE_KEYWORDS {
                active_ckws.insert((*k).to_string());
            }
        }
        if features.maps {
            for k in MAP_CLAUSE_KEYWORDS {
                active_ckws.insert((*k).to_string());
            }
        }
        let mut eff_deps = HashMap::new();
        for (efn, efm) in &effect_macros {
            eff_deps.insert(
                efn.clone(),
                extract_effect_macro_refs(
                    &ctx_path,
                    efn,
                    &efm.clauses,
                    &ef_names,
                    &active_ckws,
                    &keywords["havoc"],
                    &keywords["apply"],
                )?,
            );
        }
        check_macro_cycles(&ctx_path, "effect macro", &eff_deps)?;
    }

    // [steps.*] multi-step expansion macros (validated via StepMacroPlanner boundary).
    let mut step_macros: HashMap<String, StepMacroDef> = HashMap::new();
    let steps_tbl = require_table(root, "steps", &ctx_path)?;
    if !steps_tbl.is_empty() {
        let mut step_defs: Vec<StepMacroDef> = Vec::with_capacity(steps_tbl.len());
        for (smname, smval) in steps_tbl {
            let Some(smtbl) = smval.as_table() else {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: `[steps.{smname}]` must be a table"
                )));
            };
            for (sk, _) in smtbl {
                if !matches!(sk.as_str(), "params" | "distinct_params" | "steps") {
                    return Err(DeclError::schema(format!(
                        "{ctx_path}: `[steps.{smname}]` unknown key(s): [{sk:?}]"
                    )));
                }
            }
            let (params, distinct_params) =
                parse_macro_params_and_distinct(smtbl, &format!("[steps.{smname}]"), false)?;
            let raw_steps = match tbl_get(smtbl, "steps") {
                Some(TomlVal::Array(a)) => a,
                _ => {
                    return Err(DeclError::schema(format!(
                        "{ctx_path}: `[steps.{smname}].steps` must be a non-empty list of step tables"
                    )));
                }
            };
            let mut parsed_steps: Vec<StepMacroStepTemplate> = Vec::with_capacity(raw_steps.len());
            for (si, sv) in raw_steps.iter().enumerate() {
                let Some(stbl) = sv.as_table() else {
                    return Err(DeclError::schema(format!(
                        "{ctx_path}: `[steps.{smname}].steps[{si}]` must be a table"
                    )));
                };
                for (k, _) in stbl {
                    if !matches!(k.as_str(), "suffix" | "clauses" | "call" | "role") {
                        return Err(DeclError::schema(format!(
                            "{ctx_path}: `[steps.{smname}].steps[{si}]` unknown key(s): [{k:?}]"
                        )));
                    }
                }
                let suffix = tbl_get(stbl, "suffix")
                    .and_then(TomlVal::as_str)
                    .ok_or_else(|| {
                        DeclError::schema(format!(
                            "{ctx_path}: `[steps.{smname}].steps[{si}].suffix` must be a string"
                        ))
                    })?
                    .to_string();
                let role = match tbl_get(stbl, "role") {
                    None => StepMacroRole::User,
                    Some(TomlVal::Str(r)) if r == "user" => StepMacroRole::User,
                    Some(TomlVal::Str(r)) if r == "synthetic" => StepMacroRole::Synthetic,
                    Some(other) => {
                        return Err(DeclError::schema(format!(
                            "{ctx_path}: `[steps.{smname}].steps[{si}].role` must be 'user' or 'synthetic', got {}",
                            other.type_name()
                        )));
                    }
                };
                let clauses_opt = tbl_get(stbl, "clauses");
                let call_opt = tbl_get(stbl, "call");
                let body = match (clauses_opt, call_opt) {
                    (Some(TomlVal::Str(c)), None) => StepMacroStepBody::Leaf {
                        clauses: c.clone(),
                    },
                    (None, Some(TomlVal::Str(call_str))) => {
                        let Some((target, args)) = split_balanced_call(call_str) else {
                            return Err(DeclError::schema(format!(
                                "{ctx_path}: `[steps.{smname}].steps[{si}].call` invalid call syntax {call_str:?}"
                            )));
                        };
                        StepMacroStepBody::MacroCall { target, args }
                    }
                    (Some(_), Some(_)) => {
                        return Err(DeclError::schema(format!(
                            "{ctx_path}: `[steps.{smname}].steps[{si}]` cannot specify both `clauses` and `call`"
                        )));
                    }
                    _ => {
                        return Err(DeclError::schema(format!(
                            "{ctx_path}: `[steps.{smname}].steps[{si}]` must specify exactly one of `clauses` or `call` string"
                        )));
                    }
                };
                parsed_steps.push(StepMacroStepTemplate {
                    suffix,
                    body,
                    role,
                });
            }
            step_defs.push(StepMacroDef {
                name: smname.clone(),
                params,
                distinct_params,
                steps: parsed_steps,
            });
        }

        let mut forbidden_names = macro_forbidden.clone();
        for k in properties.keys() {
            forbidden_names.insert(k.clone());
        }
        for k in expr_macros.keys() {
            forbidden_names.insert(k.clone());
        }
        for k in effect_macros.keys() {
            forbidden_names.insert(k.clone());
        }
        let step_limits = StepMacroLimits {
            max_step_macros: limits.max_step_macros,
            max_steps_per_macro: limits.max_steps_per_macro,
            max_step_macro_depth: limits.max_step_macro_depth,
            max_expanded_steps_per_sequence: limits.max_sequence_steps,
        };
        let planner = DefaultStepMacroPlanner;
        planner
            .validate_definitions(&StepMacroDefValidationInput {
                definitions: step_defs.clone(),
                forbidden_names,
                limits: step_limits,
            })
            .map_err(|e| DeclError {
                kind: e.kind,
                message: format!("{ctx_path}: {}", e.message),
            })?;
        for def in step_defs {
            step_macros.insert(def.name.clone(), def);
        }
    }

    // [defaults]
    let def_tbl = require_table(root, "defaults", &ctx_path)?;
    for (dk, _) in def_tbl {
        if !matches!(dk.as_str(), "assumes" | "forbids" | "fair") {
            return Err(DeclError::schema(format!("{ctx_path}: unknown `[defaults]` key {dk:?}")));
        }
    }
    let read_str_list = |k: &str| -> Result<Vec<String>, DeclError> {
        match tbl_get(def_tbl, k) {
            None => Ok(Vec::new()),
            Some(TomlVal::Array(arr)) => {
                let mut out = Vec::with_capacity(arr.len());
                for item in arr {
                    let Some(s) = item.as_str() else {
                        return Err(DeclError::schema(format!(
                            "{ctx_path}: `[defaults].{k}` items must be strings"
                        )));
                    };
                    out.push(s.to_string());
                }
                Ok(out)
            }
            Some(other) => Err(DeclError::schema(format!(
                "{ctx_path}: `[defaults].{k}` must be a list of strings, got {}",
                other.type_name()
            ))),
        }
    };
    let defaults_assumes = read_str_list("assumes")?;
    let defaults_forbids = read_str_list("forbids")?;
    let defaults_fair = read_str_list("fair")?;

    // [[examples]]
    let mut examples = Vec::new();
    let raw_ex = match root.iter().find(|(k, _)| k == "examples") {
        None => &[][..],
        Some((_, TomlVal::Array(arr))) => arr.as_slice(),
        Some((_, other)) => {
            return Err(DeclError::schema(format!(
                "{ctx_path}: `[[examples]]` must be a list of tables, got {}",
                other.type_name()
            )));
        }
    };
    let mut ex_names = HashSet::new();
    for (idx, exv) in raw_ex.iter().enumerate() {
        let Some(extbl) = exv.as_table() else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: examples[{idx}] must be a table"
            )));
        };
        let Some(en) = tbl_get(extbl, "name").and_then(TomlVal::as_str).filter(|s| !s.is_empty()) else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: examples[{idx}].name must be a non-empty string"
            )));
        };
        if !ex_names.insert(en.to_string()) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: duplicate example name {en:?}"
            )));
        }
        let Some(exp) = tbl_get(extbl, "expect").and_then(TomlVal::as_str) else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: examples[{en}].expect invalid"
            )));
        };
        if !VALID_EXPECTS.contains(&exp) {
            return Err(DeclError::schema(format!(
                "{ctx_path}: examples[{en}].expect={exp:?} invalid"
            )));
        }
        let Some(sp) = tbl_get(extbl, "spec").and_then(TomlVal::as_str) else {
            return Err(DeclError::schema(format!(
                "{ctx_path}: examples[{en}].spec must be a string"
            )));
        };
        let auto_steps = match tbl_get(extbl, "auto_steps") {
            None => None,
            Some(TomlVal::Int(n)) if *n >= 0 => Some(*n as usize),
            _ => {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: examples[{en}].auto_steps must be non-negative int"
                )));
            }
        };
        let expect_error = match tbl_get(extbl, "expect_error") {
            None => None,
            Some(TomlVal::Str(s)) if !s.trim().is_empty() => Some(s.clone()),
            _ => {
                return Err(DeclError::schema(format!(
                    "{ctx_path}: examples[{en}].expect_error must be a non-empty string"
                )));
            }
        };
        if expect_error.is_some() && exp != "SPEC ERROR" {
            return Err(DeclError::schema(format!(
                "{ctx_path}: examples[{en}].expect_error is only valid when expect = 'SPEC ERROR'"
            )));
        }
        examples.push(SchemaExample {
            name: en.to_string(),
            expect: exp.to_string(),
            spec: sp.to_string(),
            auto_steps,
            expect_error,
        });
    }

    let schema_path = match resolved_src {
        LoadedTomlSource::Disk(p) => {
            crate::expr::strip_verbatim_prefix(p.canonicalize().unwrap_or(p))
        }
        LoadedTomlSource::Embedded { name: nm, .. } => PathBuf::from(format!("<builtin:{nm}.toml>")),
    };

    Ok(DeclarativeSchema {
        path: schema_path,
        name,
        description,
        default_mode,
        allowed_modes,
        default_steps,
        limits,
        features,
        keywords,
        surface_to_canonical,
        properties,
        own_properties: merged.own_properties,
        defaults_assumes,
        defaults_forbids,
        defaults_fair,
        examples,
        expr_macros,
        own_expr_macros: merged.own_expr_macros,
        effect_macros,
        own_effect_macros: merged.own_effect_macros,
        step_macros,
        own_step_macros: merged.own_step_macros,
    })
}

fn resolve_schema_source(
    target: &str,
    domains_dir: Option<&Path>,
    templates_dir: Option<&Path>,
) -> Result<LoadedTomlSource, DeclError> {
    let looks_like_path =
        target.ends_with(".toml") || target.contains('/') || target.contains('\\');
    if !looks_like_path && is_domain_name(target) {
        if let Some(tdir) = templates_dir {
            let tpath = tdir.join(format!("{target}.toml"));
            if tpath.is_file() {
                return Ok(LoadedTomlSource::Disk(tpath));
            }
        }
        if let Some(ddir) = domains_dir {
            let ddom = ddir.join(target).join("domain.toml");
            if ddom.is_file() {
                return Ok(LoadedTomlSource::Disk(ddom));
            }
            if ddir.join(target).is_dir() {
                return Err(DeclError::schema(format!(
                    "domain {target:?} is not a declarative domain (missing domain.toml)"
                )));
            }
        }
        if let Some(raw) = builtin_template(target) {
            return Ok(LoadedTomlSource::Embedded {
                name: target.to_string(),
                text: raw,
            });
        }
    }
    let cand = Path::new(target);
    if looks_like_path && cand.is_file() {
        return Ok(LoadedTomlSource::Disk(cand.to_path_buf()));
    }
    if cand.is_dir() {
        let dom = cand.join("domain.toml");
        if dom.is_file() {
            return Ok(LoadedTomlSource::Disk(dom));
        }
        return Err(DeclError::schema(format!(
            "`--domain` directory {} is not a declarative domain (missing domain.toml); declarative `.toml` DSFLs only",
            target
        )));
    }
    Err(DeclError::schema(format!(
        "unknown domain {target:?} (not a `.toml` file or declarative template; declarative `.toml` DSFLs only)"
    )))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::templates::BUILTIN_TEMPLATES;

    #[test]
    fn loads_all_builtin_templates_and_examples() {
        for (name, _) in BUILTIN_TEMPLATES {
            let s = load_declarative_schema_from_source(name, None, None)
                .unwrap_or_else(|e| panic!("failed to load builtin schema {name}: {e}"));
            assert_eq!(s.name, *name);
            assert!(!s.examples.is_empty());
        }
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let tdir = repo_root.join("xiryu-forge/declarative_templates");
        for rel in [
            "examples/declarative/approval_declarative.toml",
            "examples/declarative/order_flow.toml",
            "examples/declarative/peterson_dsl.toml",
        ] {
            let p = repo_root.join(rel);
            let s = load_declarative_schema_from_source(p.to_str().unwrap(), None, Some(&tdir))
                .unwrap_or_else(|e| panic!("failed to load {rel}: {e}"));
            assert!(!s.examples.is_empty(), "{rel} examples empty");
        }
    }

    #[test]
    fn schema_validation_error_contracts() {
        let dir = std::env::temp_dir().join(format!("xiryu_decl_schema_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        let a = dir.join("a.toml");
        let b = dir.join("b.toml");
        std::fs::write(&a, "[domain]\nname = \"a\"\nextends = \"b.toml\"\n").unwrap();
        std::fs::write(&b, "[domain]\nname = \"b\"\nextends = \"a.toml\"\n").unwrap();
        let err = load_declarative_schema_from_source(a.to_str().unwrap(), None, None).unwrap_err();
        assert!(err.message.contains("circular `extends`"), "{err}");

        let kw_bad = dir.join("kw_bad.toml");
        std::fs::write(&kw_bad, "[domain]\nname = \"kw\"\n[keywords]\nmode = \"m\"\n").unwrap();
        let err = load_declarative_schema_from_source(kw_bad.to_str().unwrap(), None, None).unwrap_err();
        assert!(err.message.contains("steps, states, initial, transition, assume, forbid"), "{err}");

        let cyc = dir.join("cyc.toml");
        std::fs::write(
            &cyc,
            "[domain]\nname = \"cyc\"\n[exprs.e1]\nexpr = \"e2\"\n[exprs.e2]\nexpr = \"e1\"\n",
        )
        .unwrap();
        let err = load_declarative_schema_from_source(cyc.to_str().unwrap(), None, None).unwrap_err();
        assert!(err.message.contains("cyclic expression macro"), "{err}");

        let mut ctr = 0usize;
        let out = alpha_rename_template(
            "forall(x in p: x.busy and (x == {target}))",
            &mut || {
                ctr += 1;
                format!("_mbv{ctr}")
            },
        )
        .unwrap();
        assert_eq!(out, "forall(_mbv1 in p: _mbv1.busy and (_mbv1 == {target}))");

        let _ = std::fs::remove_dir_all(&dir);
    }
}
