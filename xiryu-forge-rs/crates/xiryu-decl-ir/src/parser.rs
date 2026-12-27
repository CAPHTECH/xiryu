//! Full `.dsl` declarative specification parser & lowering to `DeclarativeSpec`.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::Path;

use crate::ast::{
    ActionDef, BagDef, BoolExpr, BoundSource, BoundVar, DeclError, DeclarativeSchema,
    DeclarativeSpec, FairImpItem, FairItem, IntExpr, MapDef, MapKey, MapValueKind, PoolDef,
    PoolFieldDef, PoolFieldDefault, PoolFieldKind, PropertyParam, QueueDef, StructDef,
    SymWriteTarget, TransitionMeta, TypeDef, VarDecl, VarKind, VarValues,
};
use crate::expr::{
    did_you_mean, expand_alpha_template, parse_expr, rename_caller_bound_vars_in_arg,
    resolve_includes, resolve_key_token_str, resolve_sym_set_key, resolve_sym_target_ref,
    split_top_level_arrow, strip_line_comment, strip_optional_when, substitute_placeholders,
    validate_macro_args, ExprResult, ParseExprEnv, ResolvedTargetRef,
};
use crate::sym_write_impl::DefaultSymWritePlanner;
use crate::sym_write_spec::{
    SymWriteClauseKind, SymWriteOrigin, SymWritePlanner, SymWriteRecord, SymWriteValidationInput,
};
use crate::sequence_impl::DefaultSequencePlanner;
use crate::sequence_spec::{
    SequenceDef, SequenceFeatures, SequenceForbiddenConstruct, SequenceLimits, SequenceOriginMeta,
    SequencePcRef, SequencePcRefSite, SequencePlanner, SequenceStepDef, SequenceValidationInput,
};
use crate::step_macro_impl::DefaultStepMacroPlanner;
use crate::step_macro_spec::{
    StepMacroCallRequest, StepMacroDef, StepMacroLimits, StepMacroPlanner, StepMacroStepBody,
};
use crate::schema::{
    is_enum_val_ident, is_ident, parse_transition_clauses, spec_err, split_balanced_call,
    BAG_CLAUSE_KEYWORDS, CLAUSE_KEYWORDS, MAP_CLAUSE_KEYWORDS, MAX_DOMAIN_VALUES, MODES,
    QUEUE_CLAUSE_KEYWORDS, RESERVED_BASE,
};

#[derive(Debug, Clone, Default)]
pub struct ParseOptions<'a> {
    pub base_dir: Option<&'a Path>,
    pub source_name: Option<&'a str>,
    pub disabled_macros: HashSet<String>,
    pub expr_macro_overrides: HashMap<String, bool>,
    pub disabled_effect_macros: HashSet<String>,
    /// Step macros to drop during `domain check` observability `Drop` probes.
    pub disabled_step_macros: HashSet<String>,
    /// Step macros whose leaf steps are neutralized to `true => true` during `Mutate` probes.
    pub neutralized_step_macros: HashSet<String>,
    /// The caller uses the steps of the spec even with `steps 0`.
    pub needs_steps: bool,
}

/// `trans` constrains the steps of the actions. Without an action it is an error, unless no step is taken.
fn trans_without_action(ln: usize, decls: &[VarDecl], can_havoc: bool, havoc: &str, source: Option<&str>) -> DeclError {
    let names: Vec<&str> = decls.iter().map(|d| d.domain_name.as_str()).collect();
    // `havoc` does not take the workflow state, and the cells of a container have no name of their own.
    let plain = can_havoc && decls.iter().all(|d| !d.is_internal && !d.is_container_internal && d.display_name.is_none());
    let fix = if plain {
        format!("add `action any: {havoc} {}` to allow every step that satisfies `trans`", names.join(", "))
    } else {
        "declare the actions or transitions it applies to".to_owned()
    };
    spec_err(&format!("`trans` limits the steps of actions, and this spec has none; {fix}"), Some(ln), source)
}

fn parse_ident_list(
    text: &str,
    what: &str,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<Vec<String>, DeclError> {
    let normalized = text.replace(',', " ");
    let items: Vec<&str> = normalized
        .split_whitespace()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    if items.is_empty() {
        return Err(spec_err(&format!("`{what}` requires at least one identifier"), ln, file));
    }
    for it in &items {
        if !is_ident(it) {
            return Err(spec_err(&format!("invalid identifier {it:?} in `{what}`"), ln, file));
        }
    }
    Ok(items.into_iter().map(str::to_string).collect())
}

fn split_target_refs(text: &str) -> Result<Vec<String>, DeclError> {
    let mut parts = Vec::new();
    let mut cur = String::new();
    let mut bdepth = 0usize;
    let mut pdepth = 0usize;
    for ch in text.chars() {
        match ch {
            '[' => {
                bdepth += 1;
                cur.push(ch);
            }
            ']' => {
                if bdepth == 0 {
                    return Err(DeclError::spec(format!("unexpected ']' in target list {text:?}")));
                }
                bdepth -= 1;
                cur.push(ch);
            }
            '(' => {
                pdepth += 1;
                cur.push(ch);
            }
            ')' => {
                if pdepth == 0 {
                    return Err(DeclError::spec(format!("unexpected ')' in target list {text:?}")));
                }
                pdepth -= 1;
                cur.push(ch);
            }
            _ if bdepth == 0 && pdepth == 0 && (ch == ',' || ch.is_whitespace()) => {
                if !cur.is_empty() {
                    parts.push(std::mem::take(&mut cur));
                }
            }
            _ => cur.push(ch),
        }
    }
    if bdepth != 0 || pdepth != 0 {
        return Err(DeclError::spec(format!("unclosed bracket or parenthesis in target list {text:?}")));
    }
    if !cur.is_empty() {
        parts.push(cur);
    }
    Ok(parts)
}

fn substitute_actor_in_expr(expr: &BoolExpr, user: &str) -> BoolExpr {
    match expr {
        BoolExpr::ActorEqSlot { slot, positive } => BoolExpr::RecEqUser {
            slot: slot.clone(),
            user: user.to_string(),
            positive: *positive,
            is_next: false,
        },
        BoolExpr::Not(sub) => BoolExpr::Not(Box::new(substitute_actor_in_expr(sub, user))),
        BoolExpr::And(items) => {
            BoolExpr::And(items.iter().map(|i| substitute_actor_in_expr(i, user)).collect())
        }
        BoolExpr::Or(items) => {
            BoolExpr::Or(items.iter().map(|i| substitute_actor_in_expr(i, user)).collect())
        }
        BoolExpr::Imp(l, r) => BoolExpr::Imp(
            Box::new(substitute_actor_in_expr(l, user)),
            Box::new(substitute_actor_in_expr(r, user)),
        ),
        BoolExpr::Iff(l, r) => BoolExpr::Iff(
            Box::new(substitute_actor_in_expr(l, user)),
            Box::new(substitute_actor_in_expr(r, user)),
        ),
        other => other.clone(),
    }
}

fn b_and(items: Vec<BoolExpr>) -> BoolExpr {
    if items.is_empty() {
        BoolExpr::Const(true)
    } else {
        BoolExpr::And(items)
    }
}

fn brace_balance_step(mut bal: i32, s: &str) -> Result<i32, &'static str> {
    for ch in s.chars() {
        if ch == '{' {
            bal += 1;
            if bal > 1 {
                return Err("nested '{' is not allowed");
            }
        } else if ch == '}' {
            bal -= 1;
            if bal < 0 {
                return Err("unmatched '}'");
            }
        }
    }
    Ok(bal)
}

fn brace_balance(s: &str) -> Result<i32, &'static str> {
    brace_balance_step(0, s)
}

fn is_seq_step_or_apply_entry(s: &str) -> bool {
    matches!(s.trim().split_whitespace().next(), Some("step") | Some("apply"))
}

fn is_seq_forbidden_keyword(w: &str) -> bool {
    matches!(w, "while" | "for" | "loop" | "repeat" | "goto")
}

/// First token at statement head of a non-arrow `step` body.
/// Returns `None` if the body contains a top-level `=>` guard/effect arrow.
fn first_non_arrow_step_keyword(body: &str) -> Option<&str> {
    let mut pdepth = 0usize;
    let bytes = body.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        match bytes[i] {
            b'(' | b'{' => {
                pdepth += 1;
                i += 1;
            }
            b')' | b'}' => {
                pdepth = pdepth.saturating_sub(1);
                i += 1;
            }
            b'=' if pdepth == 0 && bytes.get(i + 1) == Some(&b'>') => {
                return None;
            }
            _ => i += 1,
        }
    }
    body.split(|c: char| {
        c.is_whitespace() || c == '(' || c == ')' || c == '{' || c == '}' || c == ','
    })
    .find(|t| !t.is_empty())
}

fn is_seq_forbidden_entry(entry: &str) -> bool {
    let entry = entry.trim();
    if entry.is_empty() {
        return false;
    }
    let (eword, erest) = match entry.split_once(char::is_whitespace) {
        Some((w, r)) => (w, r.trim()),
        None => (entry, ""),
    };
    if eword == "sequence" || entry.starts_with("sequence{") {
        return true;
    }
    if is_seq_forbidden_keyword(eword)
        || eword
            .split(|c| c == '(' || c == '{')
            .next()
            .map_or(false, is_seq_forbidden_keyword)
    {
        return true;
    }
    if eword == "step" {
        if let Some((_, body_raw)) = erest.split_once(':') {
            let body = body_raw.trim();
            if let Some(first_tok) = first_non_arrow_step_keyword(body) {
                return first_tok == "sequence" || is_seq_forbidden_keyword(first_tok);
            }
        }
    }
    false
}

fn seq_step_limit_err(header_line: Option<&str>, count: usize, max: usize) -> DeclError {
    let sname = header_line
        .and_then(|t| t.split_once('{'))
        .map(|(h, _)| h.trim())
        .filter(|n| is_ident(n));
    match sname {
        Some(name) => DeclError::limit(format!(
            "sequence `{name}` has {count} steps, exceeding limit ({max})"
        )),
        None => DeclError::limit(format!(
            "sequence exceeds `max_sequence_steps` limit ({max})"
        )),
    }
}

/// Split `<header> { <body> }` where `<header>` itself may contain a `{a, b}` key set before the
/// final `{ <body> }` block, rejecting nested `{` inside any block.
fn split_last_brace_block<'a>(
    block_text: &'a str,
    what: &str,
    ln: usize,
    fn_opt: Option<&str>,
) -> Result<(&'a str, &'a str), DeclError> {
    let mut depth = 0i32;
    let mut last_pair: Option<(usize, usize)> = None;
    let mut cur_open: Option<usize> = None;
    for (idx, ch) in block_text.char_indices() {
        if ch == '{' {
            depth += 1;
            if depth > 1 {
                return Err(spec_err(
                    &format!("nested '{{' is not allowed inside `{what}` body"),
                    Some(ln),
                    fn_opt,
                ));
            }
            cur_open = Some(idx);
        } else if ch == '}' {
            if depth == 0 {
                return Err(spec_err(&format!("unmatched '}}' in `{what}`"), Some(ln), fn_opt));
            }
            depth -= 1;
            if let Some(op) = cur_open.take() {
                last_pair = Some((op, idx));
            }
        }
    }
    if depth != 0 {
        return Err(spec_err(&format!("unclosed '{{' in `{what}`"), Some(ln), fn_opt));
    }
    let Some((lb, rb)) = last_pair else {
        return Err(spec_err(&format!("`{what}` requires `{{ <fields> }}`"), Some(ln), fn_opt));
    };
    let trail = block_text[rb + 1..].trim();
    if !trail.is_empty() {
        return Err(spec_err(
            &format!("unexpected trailing text {trail:?} after `{what}` '}}'"),
            Some(ln),
            fn_opt,
        ));
    }
    Ok((block_text[..lb].trim(), block_text[lb + 1..rb].trim()))
}

fn split_top_level_commas(raw: &str) -> Result<Vec<String>, DeclError> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut pdepth = 0usize;
    let mut bdepth = 0usize;
    for ch in raw.chars() {
        match ch {
            '(' => {
                pdepth += 1;
                cur.push(ch);
            }
            ')' => {
                if pdepth == 0 {
                    return Err(DeclError::spec(format!("unmatched ')' in {raw:?}")));
                }
                pdepth -= 1;
                cur.push(ch);
            }
            '{' => {
                bdepth += 1;
                cur.push(ch);
            }
            '}' => {
                if bdepth == 0 {
                    return Err(DeclError::spec(format!("unmatched '}}' in {raw:?}")));
                }
                bdepth -= 1;
                cur.push(ch);
            }
            ',' if pdepth == 0 && bdepth == 0 => {
                out.push(cur.trim().to_string());
                cur.clear();
            }
            _ => cur.push(ch),
        }
    }
    if pdepth != 0 || bdepth != 0 {
        return Err(DeclError::spec(format!("unclosed delimiter in {raw:?}")));
    }
    let tail = cur.trim();
    if !tail.is_empty() || !out.is_empty() {
        out.push(tail.to_string());
    }
    Ok(out)
}

fn parse_key_domain(
    raw: &str,
    types: &HashMap<String, TypeDef>,
    ctx: &str,
    ln: usize,
    fn_opt: Option<&str>,
) -> Result<Vec<MapKey>, DeclError> {
    let s = raw.trim();
    if s.is_empty() {
        return Err(spec_err(&format!("empty key domain in {ctx}"), Some(ln), fn_opt));
    }
    if is_ident(s) {
        if let Some(td) = types.get(s) {
            return match td {
                TypeDef::KeyDomain(ks) => Ok(ks.clone()),
                TypeDef::Enum(vs) => Ok(vs.iter().map(|v| MapKey::Label(v.clone())).collect()),
                TypeDef::Int(lo, hi) => Ok((*lo..=*hi).map(MapKey::Int).collect()),
                TypeDef::Bool | TypeDef::Struct(_) => Err(spec_err(
                    &format!("type {s:?} cannot be used as a key domain in {ctx}"),
                    Some(ln),
                    fn_opt,
                )),
            };
        }
    }
    // Signed integer range `lo..hi`
    if let Some((lo_s, hi_s)) = s.split_once("..") {
        let (Ok(lo), Ok(hi)) = (lo_s.trim().parse::<i64>(), hi_s.trim().parse::<i64>()) else {
            return Err(spec_err(&format!("invalid integer key range {s:?} in {ctx}"), Some(ln), fn_opt));
        };
        if lo > hi {
            return Err(spec_err(&format!("key range has lo > hi ({lo}..{hi}) in {ctx}"), Some(ln), fn_opt));
        }
        let width = hi as i128 - lo as i128 + 1;
        if width > MAX_DOMAIN_VALUES as i128 {
            return Err(DeclError::limit(format!(
                "key domain {s:?} width {width} exceeds {MAX_DOMAIN_VALUES} in {ctx}"
            )));
        }
        return Ok((lo..=hi).map(MapKey::Int).collect());
    }
    // Label list: `(a, b)`, `{a, b}`, or `a | b`
    let inner = if let Some(x) = s.strip_prefix('{').and_then(|x| x.strip_suffix('}')) {
        x.trim()
    } else if let Some(x) = s.strip_prefix('(').and_then(|x| x.strip_suffix(')')) {
        x.trim()
    } else {
        s
    };
    let norm_inner = inner.replace('|', " ").replace(',', " ");
    let parts: Vec<&str> = norm_inner.split_whitespace().collect();
    if parts.is_empty() {
        return Err(spec_err(&format!("empty key domain in {ctx}"), Some(ln), fn_opt));
    }
    if parts.len() > MAX_DOMAIN_VALUES {
        return Err(DeclError::limit(format!(
            "key domain size {} exceeds {MAX_DOMAIN_VALUES} in {ctx}",
            parts.len()
        )));
    }
    let mut keys = Vec::with_capacity(parts.len());
    let mut seen = HashSet::new();
    for p in parts {
        if !is_ident(p) || p.contains("__") {
            return Err(spec_err(&format!("invalid key label {p:?} in {ctx}"), Some(ln), fn_opt));
        }
        if RESERVED_BASE.contains(&p) {
            return Err(spec_err(&format!("key label {p:?} in {ctx} is reserved"), Some(ln), fn_opt));
        }
        if !seen.insert(p) {
            return Err(spec_err(&format!("duplicate key {p:?} in {ctx}"), Some(ln), fn_opt));
        }
        keys.push(MapKey::Label(p.to_string()));
    }
    Ok(keys)
}

fn parse_scalar_type_and_default(
    tpart: &str,
    def_part: Option<&str>,
    types: &HashMap<String, TypeDef>,
    schema: &DeclarativeSchema,
    ctx: &str,
    ln: usize,
    fn_opt: Option<&str>,
) -> Result<(PoolFieldKind, PoolFieldDefault), DeclError> {
    let kind = if tpart == "bool" {
        PoolFieldKind::Bool
    } else if tpart.starts_with("enum(") && tpart.ends_with(')') {
        let raw_vals = tpart[5..tpart.len() - 1].trim();
        let mut evals = Vec::new();
        for v in raw_vals.replace('|', " ").replace(',', " ").split_whitespace() {
            evals.push(v.to_string());
        }
        if evals.is_empty() {
            return Err(spec_err(&format!("enum type in {ctx} needs >= 1 value"), Some(ln), fn_opt));
        }
        let ev_limit = schema.limits.max_enum_values.min(MAX_DOMAIN_VALUES);
        if evals.len() > ev_limit {
            return Err(DeclError::limit(format!("enum in {ctx} exceeds {ev_limit} values")));
        }
        let mut seen_ev = HashSet::new();
        for v in &evals {
            if !is_enum_val_ident(v) {
                return Err(spec_err(&format!("invalid enum value {v:?} in {ctx}"), Some(ln), fn_opt));
            }
            if v.contains("__") {
                return Err(spec_err(&format!("enum value {v:?} in {ctx} must not contain '__'"), Some(ln), fn_opt));
            }
            if RESERVED_BASE.contains(&v.as_str()) {
                return Err(spec_err(&format!("enum value {v:?} in {ctx} is reserved"), Some(ln), fn_opt));
            }
            if !seen_ev.insert(v.as_str()) {
                return Err(spec_err(&format!("duplicate enum value {v:?} in {ctx}"), Some(ln), fn_opt));
            }
        }
        PoolFieldKind::Enum(evals)
    } else if tpart.starts_with("int")
        && tpart[3..].chars().next().map_or(false, char::is_whitespace)
        && tpart.contains("..")
    {
        let rng = tpart[3..].trim();
        let Some((lo_s, hi_s)) = rng.split_once("..") else {
            return Err(spec_err(&format!("invalid int range in {ctx}"), Some(ln), fn_opt));
        };
        let (Ok(lo), Ok(hi)) = (lo_s.trim().parse::<i64>(), hi_s.trim().parse::<i64>()) else {
            return Err(spec_err(&format!("invalid int range in {ctx}"), Some(ln), fn_opt));
        };
        if lo > hi {
            return Err(spec_err(&format!("{ctx} has lo > hi ({lo}..{hi})"), Some(ln), fn_opt));
        }
        let max_iw = schema.limits.max_int_width.min(MAX_DOMAIN_VALUES) as i128;
        if (hi as i128 - lo as i128 + 1) > max_iw {
            return Err(DeclError::limit(format!("{ctx} width exceeds max_int_width ({max_iw})")));
        }
        PoolFieldKind::Int(lo, hi)
    } else if is_ident(tpart) {
        let Some(td) = types.get(tpart) else {
            return Err(spec_err(
                &format!("invalid field/value type {tpart:?} in {ctx}; use `bool`, `enum(...)`, `int <lo>..<hi>`, or a declared `type`"),
                Some(ln),
                fn_opt,
            ));
        };
        match td {
            TypeDef::Bool => PoolFieldKind::Bool,
            TypeDef::Enum(vs) => PoolFieldKind::Enum(vs.clone()),
            TypeDef::Int(lo, hi) => PoolFieldKind::Int(*lo, *hi),
            TypeDef::KeyDomain(ks) if ks.iter().all(|k| matches!(k, MapKey::Label(_))) => {
                let evals: Vec<String> = ks.iter().map(MapKey::display).collect();
                let ev_limit = schema.limits.max_enum_values.min(MAX_DOMAIN_VALUES);
                if evals.len() > ev_limit {
                    return Err(DeclError::limit(format!("enum in {ctx} exceeds {ev_limit} values")));
                }
                PoolFieldKind::Enum(evals)
            }
            TypeDef::KeyDomain(_) | TypeDef::Struct(_) => {
                return Err(spec_err(
                    &format!("type {tpart:?} cannot be used as a scalar value type in {ctx}"),
                    Some(ln),
                    fn_opt,
                ));
            }
        }
    } else {
        return Err(spec_err(
            &format!("invalid field/value type {tpart:?} in {ctx}; use `bool`, `enum(...)`, or `int <lo>..<hi>`"),
            Some(ln),
            fn_opt,
        ));
    };

    let def_val = match (&kind, def_part) {
        (_, None) => PoolFieldDefault::None,
        (PoolFieldKind::Bool, Some("true")) => PoolFieldDefault::Bool(true),
        (PoolFieldKind::Bool, Some("false")) => PoolFieldDefault::Bool(false),
        (PoolFieldKind::Bool, Some(other)) => {
            return Err(spec_err(
                &format!("bool {ctx} default must be 'true' or 'false', got {other:?}"),
                Some(ln),
                fn_opt,
            ));
        }
        (PoolFieldKind::Enum(evals), Some(dv)) => {
            if !evals.iter().any(|x| x == dv) {
                return Err(spec_err(
                    &format!("unknown enum default {dv:?} for {ctx}"),
                    Some(ln),
                    fn_opt,
                ));
            }
            PoolFieldDefault::Str(dv.to_string())
        }
        (PoolFieldKind::Int(lo, hi), Some(ds)) => {
            let Ok(dv) = ds.parse::<i64>() else {
                return Err(spec_err(
                    &format!("int {ctx} default must be an integer, got {ds:?}"),
                    Some(ln),
                    fn_opt,
                ));
            };
            if dv < *lo || dv > *hi {
                return Err(spec_err(
                    &format!("default {dv} outside bounds {lo}..{hi} for {ctx}"),
                    Some(ln),
                    fn_opt,
                ));
            }
            PoolFieldDefault::Int(dv)
        }
    };
    Ok((kind, def_val))
}

fn parse_record_fields(
    body: &str,
    types: &HashMap<String, TypeDef>,
    schema: &DeclarativeSchema,
    owner_kind: &str,
    owner_name: &str,
    max_fields: usize,
    ln: usize,
    fn_opt: Option<&str>,
) -> Result<Vec<PoolFieldDef>, DeclError> {
    let mut field_specs = Vec::new();
    let mut cur_f = String::new();
    let mut pdepth = 0usize;
    for ch in body.chars() {
        if ch == '(' {
            pdepth += 1;
            cur_f.push(ch);
        } else if ch == ')' {
            if pdepth == 0 {
                return Err(spec_err(&format!("unmatched ')' in {owner_kind} {owner_name:?}"), Some(ln), fn_opt));
            }
            pdepth -= 1;
            cur_f.push(ch);
        } else if (ch == ',' || ch == ';' || ch == '\n') && pdepth == 0 {
            let s = cur_f.trim();
            if !s.is_empty() {
                field_specs.push(s.to_string());
            }
            cur_f.clear();
        } else {
            cur_f.push(ch);
        }
    }
    if pdepth != 0 {
        return Err(spec_err(&format!("unclosed '(' in {owner_kind} {owner_name:?}"), Some(ln), fn_opt));
    }
    let tail_s = cur_f.trim();
    if !tail_s.is_empty() {
        field_specs.push(tail_s.to_string());
    }
    if field_specs.is_empty() {
        return Err(spec_err(
            &format!("{owner_kind} {owner_name:?} must declare at least one field"),
            Some(ln),
            fn_opt,
        ));
    }
    if field_specs.len() > max_fields {
        return Err(DeclError::limit(format!(
            "{owner_kind} {owner_name:?} has {} fields (> `max_pool_fields`={max_fields})",
            field_specs.len()
        )));
    }
    let mut fields = Vec::with_capacity(field_specs.len());
    let mut seen_fn = HashSet::new();
    for fspec in field_specs {
        let Some((fleft, fright)) = fspec.split_once(':') else {
            return Err(spec_err(
                &format!("invalid field {fspec:?} in {owner_kind} {owner_name:?}; expected `<field>: <type>[=<default>]`"),
                Some(ln),
                fn_opt,
            ));
        };
        let fname = fleft.trim();
        if !is_ident(fname) {
            return Err(spec_err(
                &format!("invalid field name {fname:?} in {owner_kind} {owner_name:?}"),
                Some(ln),
                fn_opt,
            ));
        }
        if fname.contains("__") {
            return Err(spec_err(
                &format!("field {fname:?} in {owner_kind} {owner_name:?} must not contain '__'"),
                Some(ln),
                fn_opt,
            ));
        }
        if !seen_fn.insert(fname.to_string()) {
            return Err(spec_err(
                &format!("duplicate field {fname:?} in {owner_kind} {owner_name:?}"),
                Some(ln),
                fn_opt,
            ));
        }
        let (tpart, def_part): (&str, Option<&str>) = if let Some((tl, dl)) = fright.split_once('=') {
            (tl.trim(), Some(dl.trim()))
        } else {
            (fright.trim(), None)
        };
        let (kind, default) = parse_scalar_type_and_default(
            tpart,
            def_part,
            types,
            schema,
            &format!("`{owner_name}.{fname}`"),
            ln,
            fn_opt,
        )?;
        fields.push(PoolFieldDef {
            name: fname.to_string(),
            kind,
            default,
        });
    }
    Ok(fields)
}

fn push_field_default_init(dname: String, def: &PoolFieldDefault, inits: &mut Vec<BoolExpr>) {
    match def {
        PoolFieldDefault::Bool(b) => {
            inits.push(BoolExpr::BoolRef {
                name: dname,
                positive: *b,
                is_next: false,
            });
        }
        PoolFieldDefault::Str(s) => {
            inits.push(BoolExpr::EnumEq {
                var: dname,
                value: s.clone(),
                positive: true,
                is_next: false,
            });
        }
        PoolFieldDefault::Int(n) => {
            inits.push(BoolExpr::IntCmp {
                op: "==".to_string(),
                lhs: IntExpr::Var { name: dname, is_next: false },
                rhs: IntExpr::Const(*n),
            });
        }
        PoolFieldDefault::None => {}
    }
}

fn field_kind_to_var_decl_parts(kind: &PoolFieldKind) -> (VarKind, VarValues, VarValues) {
    match kind {
        PoolFieldKind::Bool => (VarKind::Var, VarValues::Empty, VarValues::Empty),
        PoolFieldKind::Enum(evs) => (
            VarKind::Enum,
            VarValues::Strings(evs.clone()),
            VarValues::Strings(evs.iter().map(|v| format!("ev_{v}")).collect()),
        ),
        PoolFieldKind::Int(lo, hi) => {
            let iv: Vec<i64> = (*lo..=*hi).collect();
            (VarKind::Int, VarValues::Ints(iv.clone()), VarValues::Ints(iv))
        }
    }
}

#[derive(Clone)]
struct RawKv {
    ln: usize,
    fn_opt: Option<String>,
    head: String,
    rest: String,
}

fn is_first_match_header(rest: &str) -> bool {
    rest.strip_prefix("first_match")
        .is_some_and(|r| r.starts_with(char::is_whitespace) || r.starts_with('{'))
}

fn expand_first_match_block(
    block_text: &str,
    ln: usize,
    fn_opt: Option<&str>,
    head: &str,
    max_transitions: usize,
    act_raw: &mut Vec<RawKv>,
) -> Result<(), DeclError> {
    let after = block_text
        .strip_prefix("first_match")
        .unwrap_or(block_text)
        .trim();
    let (hdr, body) = split_last_brace_block(after, "action first_match", ln, fn_opt)?;
    let header_guard = hdr.trim();
    let mut prior_guards: Vec<String> = Vec::new();
    let mut branch_count = 0usize;
    for raw_line in body.lines() {
        let line = strip_line_comment(raw_line).trim();
        if line.is_empty() {
            continue;
        }
        let Some((name_raw, rest)) = line.split_once(':') else {
            return Err(spec_err(
                "`action first_match` branch requires `<name>: <guard> => <effect>`",
                Some(ln),
                fn_opt,
            ));
        };
        let name = name_raw.trim();
        if name.contains(',') || name.contains('(') || name.contains(')') {
            return Err(spec_err(
                &format!("`action first_match` branch name {name:?} must be a single plain identifier"),
                Some(ln),
                fn_opt,
            ));
        }
        if !is_ident(name) {
            return Err(spec_err(
                &format!("invalid action name {name:?} in `action first_match`"),
                Some(ln),
                fn_opt,
            ));
        }
        let Some((guard_raw, eff_raw)) = rest.split_once("=>") else {
            return Err(spec_err(
                &format!("`action first_match` branch {name:?} requires `<guard> => <effect>`"),
                Some(ln),
                fn_opt,
            ));
        };
        let guard = guard_raw.trim();
        let eff = eff_raw.trim();
        if guard.is_empty() || eff.is_empty() {
            return Err(spec_err(
                &format!("`action first_match` branch {name:?} requires non-empty guard and effect"),
                Some(ln),
                fn_opt,
            ));
        }
        if act_raw.len() >= max_transitions {
            return Err(DeclError::limit(format!(
                "expanded `action first_match` exceeds `max_transitions`={max_transitions}"
            )));
        }
        let mut parts: Vec<String> = Vec::new();
        if !header_guard.is_empty() {
            parts.push(format!("({header_guard})"));
        }
        for prev in &prior_guards {
            parts.push(format!("not ({prev})"));
        }
        parts.push(format!("({guard})"));
        act_raw.push(RawKv {
            ln,
            fn_opt: fn_opt.map(str::to_owned),
            head: head.to_owned(),
            rest: format!("{name}: {} => {eff}", parts.join(" and ")),
        });
        prior_guards.push(guard.to_owned());
        branch_count += 1;
    }
    if branch_count == 0 {
        return Err(spec_err(
            "`action first_match` requires at least one branch",
            Some(ln),
            fn_opt,
        ));
    }
    Ok(())
}

fn expand_grouped_actions(act: &RawKv, max_transitions: usize) -> Result<Vec<RawKv>, DeclError> {
    let Some((hdr_r, rest_r)) = act.rest.split_once(':') else {
        return Ok(vec![act.clone()]);
    };
    let hdr = hdr_r.trim();
    let mut depth = 0usize;
    let mut has_top_comma = false;
    for ch in hdr.chars() {
        match ch {
            '(' => depth += 1,
            ')' => depth = depth.saturating_sub(1),
            ',' if depth == 0 => {
                has_top_comma = true;
                break;
            }
            _ => {}
        }
    }
    if !has_top_comma {
        return Ok(vec![act.clone()]);
    }
    if hdr.contains('(') || hdr.contains(')') {
        return Err(spec_err(
            "cannot combine comma-separated action names with parameterized action syntax",
            Some(act.ln),
            act.fn_opt.as_deref(),
        ));
    }
    let mut seen: HashSet<&str> = HashSet::new();
    let mut names: Vec<&str> = Vec::new();
    for part in hdr.split(',') {
        let name = part.trim();
        if name.is_empty() || !is_ident(name) {
            return Err(spec_err(
                &format!("invalid action name {name:?} in grouped `action` declaration"),
                Some(act.ln),
                act.fn_opt.as_deref(),
            ));
        }
        if !seen.insert(name) {
            return Err(spec_err(
                &format!("duplicate action name {name:?} in grouped `action` declaration"),
                Some(act.ln),
                act.fn_opt.as_deref(),
            ));
        }
        names.push(name);
    }
    if names.len() > max_transitions {
        return Err(DeclError::limit(format!(
            "{} expanded actions exceeds `max_transitions`={max_transitions}",
            names.len()
        )));
    }
    Ok(names
        .into_iter()
        .map(|name| RawKv {
            ln: act.ln,
            fn_opt: act.fn_opt.clone(),
            head: act.head.clone(),
            rest: format!("{name}: {rest_r}"),
        })
        .collect())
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

pub fn parse_declarative_spec(
    schema: &DeclarativeSchema,
    text: &str,
    opts: &ParseOptions<'_>,
) -> Result<DeclarativeSpec, DeclError> {
    let resolved_lines = resolve_includes(
        text,
        &schema.keywords["include"],
        schema.features.includes,
        opts.base_dir,
        opts.source_name,
    )?;

    let mut mode: Option<String> = None;
    let mut steps: Option<usize> = None;
    let mut states: Option<Vec<String>> = None;
    let mut initial_state: Option<String> = None;
    let mut roles: Option<Vec<String>> = None;
    let mut users: Vec<(String, Vec<String>)> = Vec::new();
    let mut user_map: HashMap<String, Vec<String>> = HashMap::new();
    let mut records: Option<Vec<String>> = None;

    let mut flags: Vec<String> = Vec::new();
    let mut flag_set: HashSet<String> = HashSet::new();
    let mut vars_bool: Vec<String> = Vec::new();
    let mut counters: Vec<(String, i64, i64)> = Vec::new();
    let mut ints: Vec<(String, i64, i64)> = Vec::new();
    let mut enums: Vec<(String, Vec<String>)> = Vec::new();
    let mut pools: Vec<PoolDef> = Vec::new();
    let mut pool_map: HashMap<String, usize> = HashMap::new();
    let mut queues: Vec<QueueDef> = Vec::new();
    let mut queue_map: HashMap<String, usize> = HashMap::new();
    let mut bags: Vec<BagDef> = Vec::new();
    let mut bag_map: HashMap<String, usize> = HashMap::new();
    let mut types: HashMap<String, TypeDef> = HashMap::new();
    let mut maps: Vec<MapDef> = Vec::new();
    let mut map_map: HashMap<String, usize> = HashMap::new();
    let mut structs: Vec<StructDef> = Vec::new();
    let mut struct_map: HashMap<String, usize> = HashMap::new();

    struct RawLine {
        ln: usize,
        fn_opt: Option<String>,
        rest: String,
    }
    struct RawMacroCall {
        ln: usize,
        fn_opt: Option<String>,
        head: String,
        rest: String,
    }
    let mut init_raw: Vec<RawLine> = Vec::new();
    let mut assume_raw: Vec<RawLine> = Vec::new();
    let mut tr_raw: Vec<RawKv> = Vec::new();
    let mut act_raw: Vec<RawKv> = Vec::new();
    let mut raw_trans_raw: Vec<RawLine> = Vec::new();
    let mut deny_raw: Vec<RawKv> = Vec::new();
    let mut forbid_raw: Vec<RawLine> = Vec::new();
    let mut ev_raw: Vec<RawLine> = Vec::new();
    let mut ae_raw: Vec<RawLine> = Vec::new();
    let mut macro_calls: Vec<RawMacroCall> = Vec::new();
    let mut fair_raw: Vec<(String, usize, Option<String>, String)> = Vec::new();

    enum RawSeqEntry {
        Step {
            ln: usize,
            fn_opt: Option<String>,
            label: String,
            body: String,
        },
        MacroCall {
            ln: usize,
            fn_opt: Option<String>,
            call_label: String,
            macro_name: String,
            args: Vec<String>,
        },
    }
    #[derive(Clone)]
    struct RawSeqStep {
        ln: usize,
        fn_opt: Option<String>,
        label: String,
        body: String,
        origin: Option<SequenceOriginMeta>,
    }
    struct RawSequence {
        ln: usize,
        fn_opt: Option<String>,
        name: String,
        entries: Vec<RawSeqEntry>,
        explicit_labels: HashSet<String>,
        steps: Vec<RawSeqStep>,
    }
    let mut raw_sequences: Vec<RawSequence> = Vec::new();
    let mut seq_forbidden: Vec<SequenceForbiddenConstruct> = Vec::new();
    let mut first_seq_forbidden_loc: Option<(usize, Option<String>)> = None;
    let mut seq_buf_lines: Vec<(usize, Option<String>, String)> = Vec::new();
    let mut seq_explicit_entries: usize = 0;
    let mut seq_saw_forbidden: Option<(usize, Option<String>)> = None;
    let mut used_step_macros: Vec<String> = Vec::new();
    let mut fresh_bv_counter = 0usize;
    let mut step_macro_defs: Vec<StepMacroDef> = schema.step_macros.values().cloned().collect();
    step_macro_defs.sort_by(|a, b| a.name.cmp(&b.name));
    let mut step_macro_used_idents: HashSet<String> = HashSet::new();
    if !step_macro_defs.is_empty() {
        for sl in &resolved_lines {
            collect_ascii_idents(&sl.text, &mut step_macro_used_idents);
        }
        for k in schema.expr_macros.keys() {
            step_macro_used_idents.insert(k.clone());
        }
        for kw in schema.keywords.values() {
            step_macro_used_idents.insert(kw.clone());
        }
        for def in &step_macro_defs {
            for st in &def.steps {
                if let StepMacroStepBody::Leaf { ref clauses } = st.body {
                    collect_ascii_idents(clauses, &mut step_macro_used_idents);
                }
            }
        }
    }
    let step_macro_limits = StepMacroLimits {
        max_step_macros: schema.limits.max_step_macros,
        max_steps_per_macro: schema.limits.max_steps_per_macro,
        max_step_macro_depth: schema.limits.max_step_macro_depth,
        max_expanded_steps_per_sequence: schema.limits.max_sequence_steps,
    };

    // Multi-line `{ ... }` block accumulator (pool / struct / map / type / sequence)
    let mut block_acc: Option<(&'static str, usize, Option<String>, String, i32)> = None;

    let parse_sequence_block = |lines: &[(usize, Option<String>, String)],
                                b_ln: usize,
                                b_fn: Option<&str>,
                                raw_sequences: &mut Vec<RawSequence>,
                                seq_forbidden: &mut Vec<SequenceForbiddenConstruct>,
                                first_seq_forbidden_loc: &mut Option<(usize, Option<String>)>|
     -> Result<(), DeclError> {
        let joined: String = lines
            .iter()
            .map(|(_, _, t)| t.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        let Some(lb) = joined.find('{') else {
            return Err(spec_err("`sequence` requires `{ step <label>: ... }`", Some(b_ln), b_fn));
        };
        let Some(rb) = joined.rfind('}') else {
            return Err(spec_err("unclosed '{' in `sequence`", Some(b_ln), b_fn));
        };
        if rb < lb {
            return Err(spec_err("unmatched '}' in `sequence`", Some(b_ln), b_fn));
        }
        let trail = joined[rb + 1..].trim();
        if !trail.is_empty() {
            return Err(spec_err(
                &format!("unexpected trailing text {trail:?} after `sequence` '}}'"),
                Some(b_ln),
                b_fn,
            ));
        }
        let sname = joined[..lb].trim();
        if !is_ident(sname) {
            return Err(spec_err(
                &format!("invalid `sequence` name {sname:?}"),
                Some(b_ln),
                b_fn,
            ));
        }
        if sname.contains("__") {
            return Err(spec_err(
                &format!("`sequence` name {sname:?} must not contain '__'"),
                Some(b_ln),
                b_fn,
            ));
        }
        if RESERVED_BASE.contains(&sname) {
            return Err(spec_err(
                &format!("`sequence` name {sname:?} is reserved"),
                Some(b_ln),
                b_fn,
            ));
        }
        // Extract inner body lines while tracking source line numbers.
        let mut inner_entries: Vec<(usize, Option<String>, String)> = Vec::new();
        let mut inner_depth: i32 = 0;
        let mut started = false;
        let mut finished = false;
        for (sln, sfn, stext) in lines {
            if finished {
                break;
            }
            let mut slice = stext.as_str();
            if !started {
                if let Some(pos) = slice.find('{') {
                    started = true;
                    slice = &slice[pos + 1..];
                } else {
                    continue;
                }
            }
            // Check if this is the final closing line containing the matching '}'
            if let Some(rpos) = slice.rfind('}') {
                let before_close = slice[..rpos].trim();
                let depth_after = inner_depth + brace_balance(before_close).unwrap_or(0);
                if depth_after == 0 {
                    if !before_close.is_empty() {
                        inner_depth += brace_balance(before_close).unwrap_or(0);
                        inner_entries.push((*sln, sfn.clone(), before_close.to_string()));
                    }
                    finished = true;
                    continue;
                }
            }
            let tr = slice.trim();
            if !tr.is_empty() {
                inner_depth += brace_balance(tr).unwrap_or(0);
                inner_entries.push((*sln, sfn.clone(), tr.to_string()));
            }
        }

        let mut entries: Vec<RawSeqEntry> = Vec::new();
        let mut explicit_labels: HashSet<String> = HashSet::new();
        for (sln, sfn, entry) in inner_entries {
            let (eword, erest) = match entry.split_once(char::is_whitespace) {
                Some((w, r)) => (w, r.trim()),
                None => (entry.as_str(), ""),
            };
            if eword == "sequence" || entry.starts_with("sequence{") {
                first_seq_forbidden_loc.get_or_insert((sln, sfn.clone()));
                seq_forbidden.push(SequenceForbiddenConstruct::NestedSequence {
                    parent: sname.to_string(),
                    detail: format!("line {sln}: nested `sequence` inside `{sname}`"),
                });
                continue;
            }
            if is_seq_forbidden_keyword(eword)
                || eword
                    .split(|c| c == '(' || c == '{')
                    .next()
                    .map_or(false, is_seq_forbidden_keyword)
            {
                let kw = eword
                    .split(|c| c == '(' || c == '{')
                    .next()
                    .unwrap_or(eword);
                first_seq_forbidden_loc.get_or_insert((sln, sfn.clone()));
                seq_forbidden.push(SequenceForbiddenConstruct::DynamicLoop {
                    sequence: sname.to_string(),
                    step: None,
                    keyword: kw.to_string(),
                });
                continue;
            }
            if eword == "{" || eword == "}" || entry.contains('{') || entry.contains('}') {
                return Err(spec_err(
                    &format!("nested '{{'/'}}' is not allowed inside `sequence {sname}`"),
                    Some(sln),
                    sfn.as_deref(),
                ));
            }
            if eword == "apply" {
                let Some((lbl_raw, call_raw)) = erest.split_once(':') else {
                    return Err(spec_err(
                        &format!("`apply` inside `sequence {sname}` requires `apply <label>: <macro>(<args>)`"),
                        Some(sln),
                        sfn.as_deref(),
                    ));
                };
                let call_label = lbl_raw.trim();
                let call_expr = call_raw.trim();
                let Some((macro_name, args)) = split_balanced_call(call_expr) else {
                    return Err(spec_err(
                        &format!("invalid step macro call {call_expr:?} in `sequence {sname}`"),
                        Some(sln),
                        sfn.as_deref(),
                    ));
                };
                entries.push(RawSeqEntry::MacroCall {
                    ln: sln,
                    fn_opt: sfn,
                    call_label: call_label.to_string(),
                    macro_name,
                    args,
                });
                continue;
            }
            if eword != "step" {
                return Err(spec_err(
                    &format!("expected `step <label>: <body>` or `apply <label>: <macro>(<args>)` inside `sequence {sname}`, got {eword:?}"),
                    Some(sln),
                    sfn.as_deref(),
                ));
            }
            let Some((lbl_raw, body_raw)) = erest.split_once(':') else {
                return Err(spec_err(
                    &format!("`step` inside `sequence {sname}` requires `step <label>: <body>`"),
                    Some(sln),
                    sfn.as_deref(),
                ));
            };
            let lbl = lbl_raw.trim();
            let body = body_raw.trim();
            if !is_ident(lbl) {
                return Err(spec_err(
                    &format!("invalid step label {lbl:?} in `sequence {sname}`"),
                    Some(sln),
                    sfn.as_deref(),
                ));
            }
            if lbl.contains("__") {
                return Err(spec_err(
                    &format!("step label {lbl:?} in `sequence {sname}` must not contain '__'"),
                    Some(sln),
                    sfn.as_deref(),
                ));
            }
            if body.is_empty() {
                return Err(spec_err(
                    &format!("`step {lbl}` in `sequence {sname}` cannot be empty"),
                    Some(sln),
                    sfn.as_deref(),
                ));
            }
            // Detect forbidden control-flow keywords at statement head of non-arrow step bodies
            // while allowing declared identifiers with those names inside `<guard> => <effect>`
            // expressions or clause arguments.
            if let Some(first_tok) = first_non_arrow_step_keyword(body) {
                if first_tok == "sequence" {
                    first_seq_forbidden_loc.get_or_insert((sln, sfn.clone()));
                    seq_forbidden.push(SequenceForbiddenConstruct::NestedSequence {
                        parent: sname.to_string(),
                        detail: format!("line {sln}: nested `sequence` inside step `{lbl}`"),
                    });
                    continue;
                } else if is_seq_forbidden_keyword(first_tok) {
                    first_seq_forbidden_loc.get_or_insert((sln, sfn.clone()));
                    seq_forbidden.push(SequenceForbiddenConstruct::DynamicLoop {
                        sequence: sname.to_string(),
                        step: Some(lbl.to_string()),
                        keyword: first_tok.to_string(),
                    });
                    continue;
                }
            }
            explicit_labels.insert(lbl.to_string());
            entries.push(RawSeqEntry::Step {
                ln: sln,
                fn_opt: sfn,
                label: lbl.to_string(),
                body: body.to_string(),
            });
        }

        // Defer step macro argument validation & expansion until after `parse_env` is built.
        raw_sequences.push(RawSequence {
            ln: b_ln,
            fn_opt: b_fn.map(str::to_string),
            name: sname.to_string(),
            entries,
            explicit_labels,
            steps: Vec::new(),
        });
        Ok(())
    };

    let parse_pool_block = |block_text: &str,
                            ln: usize,
                            fn_opt: Option<&str>,
                            types: &HashMap<String, TypeDef>,
                            pools: &mut Vec<PoolDef>,
                            pool_map: &mut HashMap<String, usize>|
     -> Result<(), DeclError> {
        let (hdr, body) = split_last_brace_block(block_text, "pool", ln, fn_opt)?;
        let Some((pname, key_spec_raw)) = hdr.split_once(char::is_whitespace) else {
            return Err(spec_err(
                "invalid `pool` header; use `pool <name> <size> { <field>: <type>[=<def>], ... }`",
                Some(ln),
                fn_opt,
            ));
        };
        let key_spec = key_spec_raw.trim();
        if !is_ident(pname) || key_spec.is_empty() {
            return Err(spec_err(
                "invalid `pool` header; use `pool <name> <size> { <field>: <type>[=<def>], ... }`",
                Some(ln),
                fn_opt,
            ));
        }
        if pname.contains("__") {
            return Err(spec_err(&format!("pool name {pname:?} must not contain '__'"), Some(ln), fn_opt));
        }
        if pool_map.contains_key(pname) {
            return Err(spec_err(&format!("duplicate pool {pname:?}"), Some(ln), fn_opt));
        }
        if pools.len() >= schema.limits.max_pools {
            return Err(DeclError::limit(format!(
                "pool count exceeds `max_pools`={}",
                schema.limits.max_pools
            )));
        }
        let (keys, is_legacy_numeric): (Vec<MapKey>, bool) =
            if key_spec.bytes().all(|b| b.is_ascii_digit()) {
                let psize: usize = key_spec
                    .parse()
                    .map_err(|_| spec_err("pool size overflow", Some(ln), fn_opt))?;
                if psize < 1 || psize > schema.limits.max_pool_size {
                    return Err(spec_err(
                        &format!(
                            "pool {pname:?} size {psize} must be in 1..{}",
                            schema.limits.max_pool_size
                        ),
                        Some(ln),
                        fn_opt,
                    ));
                }
                ((0..psize as i64).map(MapKey::Int).collect(), true)
            } else if schema.features.maps {
                let ks = parse_key_domain(key_spec, types, &format!("pool {pname:?}"), ln, fn_opt)?;
                if ks.len() > schema.limits.max_pool_size {
                    return Err(spec_err(
                        &format!(
                            "pool {pname:?} size {} must be in 1..{}",
                            ks.len(),
                            schema.limits.max_pool_size
                        ),
                        Some(ln),
                        fn_opt,
                    ));
                }
                (ks, false)
            } else {
                return Err(spec_err(
                    "invalid `pool` header; use `pool <name> <size> { <field>: <type>[=<def>], ... }` (generalized key domains require `features.maps = true`)",
                    Some(ln),
                    fn_opt,
                ));
            };

        let pfields = parse_record_fields(
            body,
            types,
            schema,
            "pool",
            pname,
            schema.limits.max_pool_fields,
            ln,
            fn_opt,
        )?;
        let pidx = pools.len();
        pool_map.insert(pname.to_string(), pidx);
        pools.push(PoolDef {
            name: pname.to_string(),
            size: keys.len(),
            fields: pfields,
            keys,
            decl_idx: pidx,
            is_legacy_numeric,
        });
        Ok(())
    };

    let parse_type_decl = |raw: &str,
                           ln: usize,
                           fn_opt: Option<&str>,
                           types: &mut HashMap<String, TypeDef>|
     -> Result<(), DeclError> {
        let Some((lhs, rhs)) = raw.split_once('=') else {
            return Err(spec_err(
                "`type` syntax: `type <Name> = <keys | bool | enum(...) | int lo..hi | struct { ... }>`",
                Some(ln),
                fn_opt,
            ));
        };
        let tname = lhs.trim();
        let rhs = rhs.trim();
        if !is_ident(tname) || tname.contains("__") {
            return Err(spec_err(&format!("invalid type name {tname:?}"), Some(ln), fn_opt));
        }
        const RESERVED_TYPE_NAMES: &[&str] = &[
            "bool", "int", "enum", "struct", "map", "set", "rel", "pool", "type",
            "queue", "bag", "var", "flag", "flags", "counter", "record", "records",
            "state", "states", "user", "role", "roles", "action", "transition",
            "init", "forbid", "eventually", "always_eventually", "fair", "weak_fair",
            "strong_fair", "assume", "deny", "mode", "steps", "trans",
            "forall", "exists", "count", "in", "none", "actor", "has_role",
        ];
        if RESERVED_BASE.contains(&tname)
            || RESERVED_TYPE_NAMES.contains(&tname)
            || schema.surface_to_canonical.contains_key(tname)
        {
            return Err(spec_err(&format!("type name {tname:?} is reserved"), Some(ln), fn_opt));
        }
        if types.contains_key(tname) {
            return Err(spec_err(&format!("duplicate type {tname:?}"), Some(ln), fn_opt));
        }
        if types.len() >= schema.limits.max_types {
            return Err(DeclError::limit(format!(
                "type count exceeds `max_types`={}",
                schema.limits.max_types
            )));
        }
        let td = if let Some(rest_st) = rhs.strip_prefix("struct").filter(|r| {
            r.trim_start().starts_with('{')
        }) {
            let (_, body) = split_last_brace_block(rest_st.trim(), "type struct", ln, fn_opt)?;
            let fields = parse_record_fields(
                body,
                types,
                schema,
                "struct type",
                tname,
                schema.limits.max_pool_fields,
                ln,
                fn_opt,
            )?;
            TypeDef::Struct(fields)
        } else if rhs.starts_with('{') && rhs.ends_with('}') && rhs.contains(':') {
            let (_, body) = split_last_brace_block(rhs, "type struct", ln, fn_opt)?;
            let fields = parse_record_fields(
                body,
                types,
                schema,
                "struct type",
                tname,
                schema.limits.max_pool_fields,
                ln,
                fn_opt,
            )?;
            TypeDef::Struct(fields)
        } else if rhs == "bool" {
            TypeDef::Bool
        } else if (rhs.starts_with("enum(") && rhs.ends_with(')'))
            || (rhs.starts_with("int")
                && rhs[3..].chars().next().map_or(false, char::is_whitespace)
                && rhs.contains(".."))
        {
            let (kind, _) =
                parse_scalar_type_and_default(rhs, None, types, schema, &format!("type {tname:?}"), ln, fn_opt)?;
            match kind {
                PoolFieldKind::Bool => TypeDef::Bool,
                PoolFieldKind::Enum(vs) => TypeDef::Enum(vs),
                PoolFieldKind::Int(lo, hi) => TypeDef::Int(lo, hi),
            }
        } else if is_ident(rhs) {
            if rhs == tname {
                return Err(spec_err(
                    &format!("type {tname:?} cannot reference itself"),
                    Some(ln),
                    fn_opt,
                ));
            }
            if let Some(existing) = types.get(rhs) {
                existing.clone()
            } else {
                return Err(spec_err(
                    &format!(
                        "unknown type {rhs:?} in `type {tname} = {rhs}` (for a 1-element key domain, wrap in `{{{rhs}}}`)"
                    ),
                    Some(ln),
                    fn_opt,
                ));
            }
        } else {
            let ks = parse_key_domain(rhs, types, &format!("type {tname:?}"), ln, fn_opt)?;
            TypeDef::KeyDomain(ks)
        };
        types.insert(tname.to_string(), td);
        Ok(())
    };

    let parse_struct_decl = |raw: &str,
                             ln: usize,
                             fn_opt: Option<&str>,
                             types: &HashMap<String, TypeDef>,
                             structs: &mut Vec<StructDef>,
                             struct_map: &mut HashMap<String, usize>|
     -> Result<(), DeclError> {
        let (sname, fields) = if raw.contains('{') {
            let (hdr, body) = split_last_brace_block(raw, "struct", ln, fn_opt)?;
            let sname = hdr.trim();
            if !is_ident(sname) || sname.contains("__") {
                return Err(spec_err(&format!("invalid struct name {sname:?}"), Some(ln), fn_opt));
            }
            let fields = parse_record_fields(
                body,
                types,
                schema,
                "struct",
                sname,
                schema.limits.max_pool_fields,
                ln,
                fn_opt,
            )?;
            (sname.to_string(), fields)
        } else if let Some((lhs, rhs)) = raw.split_once(':') {
            let sname = lhs.trim();
            let tname = rhs.trim();
            if !is_ident(sname) || sname.contains("__") {
                return Err(spec_err(&format!("invalid struct name {sname:?}"), Some(ln), fn_opt));
            }
            let Some(TypeDef::Struct(fields)) = types.get(tname) else {
                return Err(spec_err(
                    &format!("struct {sname:?}: unknown struct type {tname:?}"),
                    Some(ln),
                    fn_opt,
                ));
            };
            (sname.to_string(), fields.clone())
        } else {
            return Err(spec_err(
                "`struct` syntax: `struct <name> { <field>: <type>[=<default>], ... }` or `struct <name> : <StructType>`",
                Some(ln),
                fn_opt,
            ));
        };
        if struct_map.contains_key(&sname) {
            return Err(spec_err(&format!("duplicate struct {sname:?}"), Some(ln), fn_opt));
        }
        if structs.len() >= schema.limits.max_structs {
            return Err(DeclError::limit(format!(
                "struct count exceeds `max_structs`={}",
                schema.limits.max_structs
            )));
        }
        let sidx = structs.len();
        struct_map.insert(sname.clone(), sidx);
        structs.push(StructDef {
            name: sname,
            decl_idx: sidx,
            fields,
        });
        Ok(())
    };

    let parse_map_decl = |raw: &str,
                          ln: usize,
                          fn_opt: Option<&str>,
                          types: &HashMap<String, TypeDef>,
                          maps: &mut Vec<MapDef>,
                          map_map: &mut HashMap<String, usize>|
     -> Result<(), DeclError> {
        let Some((lhs_name, after_colon)) = raw.split_once(':') else {
            return Err(spec_err(
                "`map` syntax: `map <name> : <key_domain>[, ...] -> <val_type | { fields }>[ = <default>]`",
                Some(ln),
                fn_opt,
            ));
        };
        let mname = lhs_name.trim();
        if !is_ident(mname) || mname.contains("__") {
            return Err(spec_err(&format!("invalid map name {mname:?}"), Some(ln), fn_opt));
        }
        if map_map.contains_key(mname) {
            return Err(spec_err(&format!("duplicate map/set/rel {mname:?}"), Some(ln), fn_opt));
        }
        if maps.len() >= schema.limits.max_maps {
            return Err(DeclError::limit(format!(
                "map/set/rel count exceeds `max_maps`={}",
                schema.limits.max_maps
            )));
        }
        let Some((keys_raw, val_raw)) = split_top_level_arrow(after_colon) else {
            return Err(spec_err(
                "`map` syntax: `map <name> : <key_domain>[, ...] -> <val_type | { fields }>[ = <default>]`",
                Some(ln),
                fn_opt,
            ));
        };
        let key_parts = split_top_level_commas(&keys_raw).map_err(|e| spec_err(&e.message, Some(ln), fn_opt))?;
        if key_parts.is_empty() {
            return Err(spec_err(&format!("map {mname:?} requires at least one key domain"), Some(ln), fn_opt));
        }
        let mut key_domains = Vec::with_capacity(key_parts.len());
        for (ki, kp) in key_parts.iter().enumerate() {
            key_domains.push(parse_key_domain(
                kp,
                types,
                &format!("map {mname:?} key {}", ki + 1),
                ln,
                fn_opt,
            )?);
        }
        let val_trim = val_raw.trim();
        let value = if val_trim.contains('{') {
            let (vhdr, vbody) = split_last_brace_block(val_trim, "map record value", ln, fn_opt)?;
            if !vhdr.is_empty() && vhdr != "struct" {
                return Err(spec_err(
                    &format!("unexpected header {vhdr:?} before record body in map {mname:?}"),
                    Some(ln),
                    fn_opt,
                ));
            }
            let fields = parse_record_fields(
                vbody,
                types,
                schema,
                "map",
                mname,
                schema.limits.max_pool_fields,
                ln,
                fn_opt,
            )?;
            MapValueKind::Record(fields)
        } else if is_ident(val_trim) && matches!(types.get(val_trim), Some(TypeDef::Struct(_))) {
            let Some(TypeDef::Struct(fields)) = types.get(val_trim) else { unreachable!() };
            MapValueKind::Record(fields.clone())
        } else {
            let (tpart, def_part): (&str, Option<&str>) = if let Some((tl, dl)) = val_trim.split_once('=') {
                (tl.trim(), Some(dl.trim()))
            } else {
                (val_trim, None)
            };
            let (kind, default) = parse_scalar_type_and_default(
                tpart,
                def_part,
                types,
                schema,
                &format!("map {mname:?}"),
                ln,
                fn_opt,
            )?;
            MapValueKind::Scalar(kind, default)
        };
        let midx = maps.len();
        map_map.insert(mname.to_string(), midx);
        maps.push(MapDef {
            name: mname.to_string(),
            decl_idx: midx,
            key_domains,
            value,
            is_set: false,
            is_rel: false,
            set_init: None,
        });
        Ok(())
    };

    let parse_rel_decl = |raw: &str,
                          ln: usize,
                          fn_opt: Option<&str>,
                          types: &HashMap<String, TypeDef>,
                          maps: &mut Vec<MapDef>,
                          map_map: &mut HashMap<String, usize>|
     -> Result<(), DeclError> {
        let Some((lhs_name, after_colon)) = raw.split_once(':') else {
            return Err(spec_err(
                "`rel` syntax: `rel <name> : <key_domain>, <key_domain>[, ...][ = true|false]`",
                Some(ln),
                fn_opt,
            ));
        };
        let rname = lhs_name.trim();
        if !is_ident(rname) || rname.contains("__") {
            return Err(spec_err(&format!("invalid rel name {rname:?}"), Some(ln), fn_opt));
        }
        if map_map.contains_key(rname) {
            return Err(spec_err(&format!("duplicate map/set/rel {rname:?}"), Some(ln), fn_opt));
        }
        if maps.len() >= schema.limits.max_maps {
            return Err(DeclError::limit(format!(
                "map/set/rel count exceeds `max_maps`={}",
                schema.limits.max_maps
            )));
        }
        let (keys_raw, def_part): (&str, Option<&str>) = if let Some((kl, dl)) = after_colon.split_once('=') {
            (kl.trim(), Some(dl.trim()))
        } else {
            (after_colon.trim(), None)
        };
        let key_parts = split_top_level_commas(keys_raw).map_err(|e| spec_err(&e.message, Some(ln), fn_opt))?;
        if key_parts.is_empty() {
            return Err(spec_err(&format!("rel {rname:?} requires at least one key domain"), Some(ln), fn_opt));
        }
        let mut key_domains = Vec::with_capacity(key_parts.len());
        for (ki, kp) in key_parts.iter().enumerate() {
            key_domains.push(parse_key_domain(
                kp,
                types,
                &format!("rel {rname:?} key {}", ki + 1),
                ln,
                fn_opt,
            )?);
        }
        let def_val = match def_part {
            None => PoolFieldDefault::None,
            Some("true") => PoolFieldDefault::Bool(true),
            Some("false") => PoolFieldDefault::Bool(false),
            Some(other) => {
                return Err(spec_err(
                    &format!("rel {rname:?} default must be 'true' or 'false', got {other:?}"),
                    Some(ln),
                    fn_opt,
                ));
            }
        };
        let midx = maps.len();
        map_map.insert(rname.to_string(), midx);
        maps.push(MapDef {
            name: rname.to_string(),
            decl_idx: midx,
            key_domains,
            value: MapValueKind::Scalar(PoolFieldKind::Bool, def_val),
            is_set: false,
            is_rel: true,
            set_init: None,
        });
        Ok(())
    };

    let parse_set_decl = |raw: &str,
                          ln: usize,
                          fn_opt: Option<&str>,
                          types: &HashMap<String, TypeDef>,
                          maps: &mut Vec<MapDef>,
                          map_map: &mut HashMap<String, usize>|
     -> Result<(), DeclError> {
        // Supports:
        //   `set <name> of (<k1>, <k2>, ...)[ = {<k>...}]`
        //   `set <name> of <lo>..<hi>[ = {<k>...}]`
        //   `set <name> of <Type>[ = {<k>...}]`
        //   `set <name> : <key_domain>[ = {<k>...} | true | false]`
        let (sname, domain_and_def): (&str, &str) = if let Some((l, r)) = raw.split_once(':') {
            (l.trim(), r.trim())
        } else {
            let mut it = raw.split_whitespace();
            let Some(sn) = it.next() else {
                return Err(spec_err(
                    "`set` syntax: `set <name> of (<item1>, ...)` or `set <name> : <key_domain>`",
                    Some(ln),
                    fn_opt,
                ));
            };
            let Some(kw) = it.next() else {
                return Err(spec_err(
                    "`set` syntax: `set <name> of (<item1>, ...)` or `set <name> : <key_domain>`",
                    Some(ln),
                    fn_opt,
                ));
            };
            if kw != "of" {
                return Err(spec_err(
                    "`set` syntax: `set <name> of (<item1>, ...)` or `set <name> : <key_domain>`",
                    Some(ln),
                    fn_opt,
                ));
            }
            let after_sn = raw[sn.len()..].trim_start();
            let after_of = after_sn["of".len()..].trim();
            (sn, after_of)
        };
        if !is_ident(sname) || sname.contains("__") {
            return Err(spec_err(&format!("invalid set name {sname:?}"), Some(ln), fn_opt));
        }
        if map_map.contains_key(sname) {
            return Err(spec_err(&format!("duplicate map/set/rel {sname:?}"), Some(ln), fn_opt));
        }
        if maps.len() >= schema.limits.max_maps {
            return Err(DeclError::limit(format!(
                "map/set/rel count exceeds `max_maps`={}",
                schema.limits.max_maps
            )));
        }
        let (dom_raw, init_raw_opt): (&str, Option<&str>) =
            if let Some((dl, ir)) = domain_and_def.split_once('=') {
                (dl.trim(), Some(ir.trim()))
            } else {
                (domain_and_def.trim(), None)
            };
        let keys = parse_key_domain(dom_raw, types, &format!("set {sname:?}"), ln, fn_opt)?;
        let (def_val, set_init) = match init_raw_opt {
            None => (PoolFieldDefault::Bool(false), None),
            Some("false") => (PoolFieldDefault::Bool(false), None),
            Some("true") => (PoolFieldDefault::Bool(true), None),
            Some(ir) if ir.starts_with('{') && ir.ends_with('}') => {
                let inner = ir[1..ir.len() - 1].trim();
                let mut chosen = Vec::new();
                if !inner.is_empty() {
                    let empty_bv = HashMap::new();
                    for piece in inner.split(',') {
                        let k = resolve_key_token_str(piece, &empty_bv, Some(ln), fn_opt)?;
                        if !keys.contains(&k) {
                            return Err(spec_err(
                                &format!("initial element {} is outside domain of set {sname:?}", k.display()),
                                Some(ln),
                                fn_opt,
                            ));
                        }
                        if !chosen.contains(&k) {
                            chosen.push(k);
                        }
                    }
                }
                (PoolFieldDefault::None, Some(chosen))
            }
            Some(other) => {
                return Err(spec_err(
                    &format!("set {sname:?} initial value must be `{{...}}`, `true`, or `false`, got {other:?}"),
                    Some(ln),
                    fn_opt,
                ));
            }
        };
        let midx = maps.len();
        map_map.insert(sname.to_string(), midx);
        maps.push(MapDef {
            name: sname.to_string(),
            decl_idx: midx,
            key_domains: vec![keys],
            value: MapValueKind::Scalar(PoolFieldKind::Bool, def_val),
            is_set: true,
            is_rel: false,
            set_init,
        });
        Ok(())
    };

    for sl in &resolved_lines {
        let ln = sl.line_no;
        let fn_opt = sl.file.as_deref();
        let stripped = strip_line_comment(&sl.text).trim();

        if let Some((bkind, b_ln, ref b_fn, ref mut b_buf, ref mut b_bal)) = block_acc {
            if !stripped.is_empty() {
                *b_bal = brace_balance_step(*b_bal, stripped).map_err(|msg| {
                    spec_err(&format!("{msg} inside `{bkind}` body"), Some(ln), fn_opt)
                })?;
                if bkind == "sequence" {
                    if schema.features.sequences {
                        let entry_slice = if *b_bal == 0 {
                            match stripped.rfind('}') {
                                Some(rpos) => stripped[..rpos].trim(),
                                None => stripped,
                            }
                        } else {
                            stripped
                        };
                        if !entry_slice.is_empty() {
                            let is_forbidden = is_seq_forbidden_entry(entry_slice);
                            if is_forbidden {
                                seq_saw_forbidden.get_or_insert((ln, sl.file.clone()));
                            }
                            if is_forbidden || is_seq_step_or_apply_entry(entry_slice) {
                                seq_explicit_entries += 1;
                                if seq_explicit_entries > schema.limits.max_sequence_steps {
                                    if seq_saw_forbidden.is_some() || !seq_forbidden.is_empty() {
                                        let (err_ln, err_fn) = first_seq_forbidden_loc
                                            .as_ref()
                                            .or(seq_saw_forbidden.as_ref())
                                            .map(|(l, f)| (*l, f.as_deref()))
                                            .unwrap_or((ln, fn_opt));
                                        return Err(spec_err(
                                            "forbidden dynamic loop or nested `sequence` inside `sequence`",
                                            Some(err_ln),
                                            err_fn,
                                        ));
                                    }
                                    let header = seq_buf_lines.first().map(|(_, _, t)| t.as_str());
                                    return Err(seq_step_limit_err(
                                        header,
                                        seq_explicit_entries,
                                        schema.limits.max_sequence_steps,
                                    ));
                                }
                            }
                        }
                    }
                    seq_buf_lines.push((ln, sl.file.clone(), stripped.to_string()));
                } else {
                    b_buf.push('\n');
                    b_buf.push_str(stripped);
                }
            }
            if *b_bal == 0 {
                let taken = std::mem::take(b_buf);
                let saved_fn = b_fn.clone();
                block_acc = None;
                match bkind {
                    "pool" => parse_pool_block(&taken, b_ln, saved_fn.as_deref(), &types, &mut pools, &mut pool_map)?,
                    "type" => parse_type_decl(&taken, b_ln, saved_fn.as_deref(), &mut types)?,
                    "struct" => parse_struct_decl(&taken, b_ln, saved_fn.as_deref(), &types, &mut structs, &mut struct_map)?,
                    "map" => parse_map_decl(&taken, b_ln, saved_fn.as_deref(), &types, &mut maps, &mut map_map)?,
                    "sequence" => {
                        seq_explicit_entries = 0;
                        seq_saw_forbidden = None;
                        let taken_lines = std::mem::take(&mut seq_buf_lines);
                        parse_sequence_block(
                            &taken_lines,
                            b_ln,
                            saved_fn.as_deref(),
                            &mut raw_sequences,
                            &mut seq_forbidden,
                            &mut first_seq_forbidden_loc,
                        )?;
                    }
                    "action_first_match" => expand_first_match_block(
                        &taken,
                        b_ln,
                        saved_fn.as_deref(),
                        "action",
                        schema.limits.max_transitions,
                        &mut act_raw,
                    )?,
                    _ => unreachable!(),
                }
            }
            continue;
        }

        if stripped.is_empty() {
            continue;
        }
        let (head, rest) = match stripped.split_once(char::is_whitespace) {
            Some((h, r)) => (h, r.trim()),
            None => (stripped, ""),
        };
        let Some(canon) = schema.surface_to_canonical.get(head).map(String::as_str) else {
            if let Some(mdef) = schema.properties.get(head) {
                if rest.is_empty() && !mdef.params.is_empty() {
                    return Err(spec_err(&format!("`{head}` expects arguments"), Some(ln), fn_opt));
                }
                macro_calls.push(RawMacroCall {
                    ln,
                    fn_opt: sl.file.clone(),
                    head: head.to_string(),
                    rest: rest.to_string(),
                });
                continue;
            }
            if schema.expr_macros.contains_key(head) {
                return Err(spec_err(
                    &format!("expression macro `{head}` cannot be used as a top-level directive"),
                    Some(ln),
                    fn_opt,
                ));
            }
            if schema.effect_macros.contains_key(head) {
                let apply_surf = &schema.keywords["apply"];
                return Err(spec_err(
                    &format!("effect macro `{head}` cannot be used as a top-level directive; use `{apply_surf} {head}` inside a transition/action"),
                    Some(ln),
                    fn_opt,
                ));
            }
            if let Some((canon_key, _)) = schema.keywords.iter().find(|(_, surf)| surf.as_str() == head) {
                let _ = canon_key;
                return Err(spec_err(
                    &format!("`{head}` is not enabled in domain `{}`", schema.name),
                    Some(ln),
                    fn_opt,
                ));
            }
            let cands = schema
                .surface_to_canonical
                .keys()
                .chain(schema.properties.keys())
                .map(String::as_str);
            return Err(spec_err(
                &format!("unknown directive {head:?}{}", did_you_mean(head, cands)),
                Some(ln),
                fn_opt,
            ));
        };

        match canon {
            "mode" => {
                if mode.is_some() {
                    return Err(spec_err(&format!("duplicate `{head}` directive"), Some(ln), fn_opt));
                }
                if !MODES.contains(&rest) {
                    return Err(spec_err(
                        &format!("unknown mode {rest:?}; use {}", MODES.join(", ")),
                        Some(ln),
                        fn_opt,
                    ));
                }
                if !schema.allowed_modes.iter().any(|m| m == rest) {
                    return Err(spec_err(
                        &format!(
                            "mode {rest:?} is not allowed in domain `{}`; allowed: {}",
                            schema.name,
                            schema.allowed_modes.join(", ")
                        ),
                        Some(ln),
                        fn_opt,
                    ));
                }
                mode = Some(rest.to_string());
            }
            "steps" => {
                if steps.is_some() {
                    return Err(spec_err(&format!("duplicate `{head}` directive"), Some(ln), fn_opt));
                }
                if rest.is_empty() || !rest.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(spec_err(&format!("`{head}` expects a non-negative integer"), Some(ln), fn_opt));
                }
                let val: usize = rest
                    .parse()
                    .map_err(|_| DeclError::limit(format!("`{head}` value overflows")))?;
                if val > schema.limits.max_steps {
                    return Err(DeclError::limit(format!(
                        "`{head} {val}` exceeds domain `max_steps`={}",
                        schema.limits.max_steps
                    )));
                }
                steps = Some(val);
            }
            "states" => {
                if states.is_some() {
                    return Err(spec_err(&format!("duplicate `{head}` directive"), Some(ln), fn_opt));
                }
                let st_list = parse_ident_list(rest, head, Some(ln), fn_opt)?;
                let mut seen_s = HashSet::new();
                for s in &st_list {
                    if s.contains("__") {
                        return Err(spec_err(&format!("`{head}` name {s:?} must not contain '__'"), Some(ln), fn_opt));
                    }
                    if !seen_s.insert(s.as_str()) {
                        return Err(spec_err(&format!("duplicate state {s:?}"), Some(ln), fn_opt));
                    }
                }
                if st_list.len() < 2 {
                    return Err(spec_err(&format!("`{head}` requires at least 2 states"), Some(ln), fn_opt));
                }
                if st_list.len() > schema.limits.max_states {
                    return Err(DeclError::limit(format!(
                        "{} states exceeds `max_states`={}",
                        st_list.len(),
                        schema.limits.max_states
                    )));
                }
                states = Some(st_list);
            }
            "initial" => {
                if initial_state.is_some() {
                    return Err(spec_err(&format!("duplicate `{head}` directive"), Some(ln), fn_opt));
                }
                if !is_ident(rest) {
                    return Err(spec_err(&format!("`{head}` expects one state name, got {rest:?}"), Some(ln), fn_opt));
                }
                initial_state = Some(rest.to_string());
            }
            "roles" => {
                if roles.is_some() {
                    return Err(spec_err("duplicate `roles` directive", Some(ln), fn_opt));
                }
                let r_list = parse_ident_list(rest, "roles", Some(ln), fn_opt)?;
                let mut seen_r = HashSet::new();
                for r in &r_list {
                    if r.contains("__") {
                        return Err(spec_err(&format!("`roles` name {r:?} must not contain '__'"), Some(ln), fn_opt));
                    }
                    if !seen_r.insert(r.as_str()) {
                        return Err(spec_err(&format!("duplicate role {r:?}"), Some(ln), fn_opt));
                    }
                }
                if r_list.len() > schema.limits.max_roles {
                    return Err(DeclError::limit(format!(
                        "{} roles exceeds `max_roles`={}",
                        r_list.len(),
                        schema.limits.max_roles
                    )));
                }
                roles = Some(r_list);
            }
            "user" => {
                let Some((uname_r, uroles_r)) = rest.split_once(':') else {
                    return Err(spec_err("`user` syntax: `user <name>: <role1>, <role2>`", Some(ln), fn_opt));
                };
                let uname = uname_r.trim();
                if !is_ident(uname) {
                    return Err(spec_err(&format!("invalid user name {uname:?}"), Some(ln), fn_opt));
                }
                if uname.contains("__") {
                    return Err(spec_err(&format!("`user` name {uname:?} must not contain '__'"), Some(ln), fn_opt));
                }
                if user_map.contains_key(uname) {
                    return Err(spec_err(&format!("duplicate user {uname:?}"), Some(ln), fn_opt));
                }
                let rlist = parse_ident_list(uroles_r.trim(), &format!("user {uname}"), Some(ln), fn_opt)?;
                let mut dedup = Vec::new();
                for r in rlist {
                    if !dedup.contains(&r) {
                        dedup.push(r);
                    }
                }
                if users.len() >= schema.limits.max_users {
                    return Err(DeclError::limit(format!(
                        "user count exceeds `max_users`={}",
                        schema.limits.max_users
                    )));
                }
                user_map.insert(uname.to_string(), dedup.clone());
                users.push((uname.to_string(), dedup));
            }
            "records" => {
                if records.is_some() {
                    return Err(spec_err("duplicate `records` directive", Some(ln), fn_opt));
                }
                let rec_list = parse_ident_list(rest, "records", Some(ln), fn_opt)?;
                let mut seen_rec = HashSet::new();
                for r in &rec_list {
                    if r.contains("__") {
                        return Err(spec_err(&format!("`records` name {r:?} must not contain '__'"), Some(ln), fn_opt));
                    }
                    if !seen_rec.insert(r.as_str()) {
                        return Err(spec_err(&format!("duplicate record slot {r:?}"), Some(ln), fn_opt));
                    }
                }
                if rec_list.len() > schema.limits.max_records {
                    return Err(DeclError::limit(format!(
                        "{} records exceeds `max_records`={}",
                        rec_list.len(),
                        schema.limits.max_records
                    )));
                }
                records = Some(rec_list);
            }
            "flags" => {
                for f in parse_ident_list(rest, "flags", Some(ln), fn_opt)? {
                    if f.contains("__") {
                        return Err(spec_err(&format!("`flags` name {f:?} must not contain '__'"), Some(ln), fn_opt));
                    }
                    if !flag_set.insert(f.clone()) {
                        return Err(spec_err(&format!("duplicate flag {f:?}"), Some(ln), fn_opt));
                    }
                    flags.push(f);
                }
            }
            "var" => {
                if !is_ident(rest) {
                    return Err(spec_err(&format!("`var` expects one identifier, got {rest:?}"), Some(ln), fn_opt));
                }
                if rest.contains("__") {
                    return Err(spec_err(&format!("`var` name {rest:?} must not contain '__'"), Some(ln), fn_opt));
                }
                vars_bool.push(rest.to_string());
            }
            "counter" => {
                let parts: Vec<&str> = rest.split_whitespace().collect();
                if parts.len() != 2 || !is_ident(parts[0]) {
                    return Err(spec_err("`counter` syntax: `counter <name> <max>`", Some(ln), fn_opt));
                }
                let cname = parts[0];
                if cname.contains("__") {
                    return Err(spec_err(&format!("`counter` name {cname:?} must not contain '__'"), Some(ln), fn_opt));
                }
                let hi_str = parts[1].strip_prefix("0..").unwrap_or(parts[1]);
                if hi_str.is_empty() || !hi_str.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(spec_err(&format!("invalid counter max {:?}", parts[1]), Some(ln), fn_opt));
                }
                let hi: i64 = hi_str.parse().map_err(|_| spec_err("counter max overflow", Some(ln), fn_opt))?;
                if hi < 1 {
                    return Err(spec_err(&format!("counter {cname:?} max must be >= 1"), Some(ln), fn_opt));
                }
                let max_iw = schema.limits.max_int_width.min(MAX_DOMAIN_VALUES) as i64;
                if hi + 1 > max_iw {
                    return Err(DeclError::limit(format!(
                        "counter {cname:?} width {} exceeds max_int_width ({max_iw})",
                        hi + 1
                    )));
                }
                counters.push((cname.to_string(), 0, hi));
            }
            "int" => {
                let parts: Vec<&str> = rest.split_whitespace().collect();
                let mut parsed_rng: Option<(i64, i64)> = None;
                if parts.len() == 2 && is_ident(parts[0]) {
                    if let Some((lo_s, hi_s)) = parts[1].split_once("..") {
                        if let (Ok(lo), Ok(hi)) = (lo_s.parse::<i64>(), hi_s.parse::<i64>()) {
                            parsed_rng = Some((lo, hi));
                        }
                    }
                }
                let Some((lo, hi)) = parsed_rng else {
                    return Err(spec_err("`int` syntax: `int <name> <lo>..<hi>`", Some(ln), fn_opt));
                };
                let iname = parts[0];
                if iname.contains("__") {
                    return Err(spec_err(&format!("`int` name {iname:?} must not contain '__'"), Some(ln), fn_opt));
                }
                if lo > hi {
                    return Err(spec_err(&format!("int {iname:?} has lo > hi ({lo}..{hi})"), Some(ln), fn_opt));
                }
                let max_iw = schema.limits.max_int_width.min(MAX_DOMAIN_VALUES) as i128;
                if (hi as i128 - lo as i128 + 1) > max_iw {
                    return Err(DeclError::limit(format!(
                        "int {iname:?} width exceeds max_int_width ({max_iw})"
                    )));
                }
                ints.push((iname.to_string(), lo, hi));
            }
            "enum" => {
                let Some((lhs, rhs)) = rest.split_once('=') else {
                    return Err(spec_err("`enum` syntax: `enum <name> = v1 | v2 | ...`", Some(ln), fn_opt));
                };
                let ename = lhs.trim();
                if !is_ident(ename) {
                    return Err(spec_err(&format!("invalid enum name {ename:?}"), Some(ln), fn_opt));
                }
                if ename.contains("__") {
                    return Err(spec_err(&format!("`enum` name {ename:?} must not contain '__'"), Some(ln), fn_opt));
                }
                let evals: Vec<String> = rhs
                    .split('|')
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
                    .collect();
                let ev_limit = schema.limits.max_enum_values.min(MAX_DOMAIN_VALUES);
                if evals.is_empty() || evals.len() > ev_limit {
                    return Err(DeclError::limit(format!(
                        "enum {ename:?} value count must be in 1..{ev_limit}"
                    )));
                }
                let mut seen_ev = HashSet::new();
                for v in &evals {
                    if !is_enum_val_ident(v) {
                        return Err(spec_err(&format!("invalid enum value {v:?} in {ename:?}"), Some(ln), fn_opt));
                    }
                    if v.contains("__") {
                        return Err(spec_err(&format!("`enum` value {v:?} must not contain '__'"), Some(ln), fn_opt));
                    }
                    if RESERVED_BASE.contains(&v.as_str()) {
                        return Err(spec_err(&format!("enum value {v:?} in {ename:?} is reserved"), Some(ln), fn_opt));
                    }
                    if !seen_ev.insert(v.as_str()) {
                        return Err(spec_err(&format!("duplicate value {v:?} in enum {ename:?}"), Some(ln), fn_opt));
                    }
                }
                enums.push((ename.to_string(), evals));
            }
            "pool" => {
                let bal = brace_balance(rest).map_err(|msg| {
                    spec_err(&format!("{msg} inside `pool` body"), Some(ln), fn_opt)
                })?;
                if rest.contains('{') && bal == 0 {
                    parse_pool_block(rest, ln, fn_opt, &types, &mut pools, &mut pool_map)?;
                } else if bal > 0 {
                    block_acc = Some(("pool", ln, sl.file.clone(), rest.to_string(), bal));
                } else {
                    return Err(spec_err("`pool` requires `{ <fields> }`", Some(ln), fn_opt));
                }
            }
            "type" => {
                let bal = brace_balance(rest).map_err(|msg| {
                    spec_err(&format!("{msg} inside `type` body"), Some(ln), fn_opt)
                })?;
                if bal > 0 {
                    block_acc = Some(("type", ln, sl.file.clone(), rest.to_string(), bal));
                } else {
                    parse_type_decl(rest, ln, fn_opt, &mut types)?;
                }
            }
            "struct" => {
                let bal = brace_balance(rest).map_err(|msg| {
                    spec_err(&format!("{msg} inside `struct` body"), Some(ln), fn_opt)
                })?;
                if bal > 0 {
                    block_acc = Some(("struct", ln, sl.file.clone(), rest.to_string(), bal));
                } else {
                    parse_struct_decl(rest, ln, fn_opt, &types, &mut structs, &mut struct_map)?;
                }
            }
            "map" => {
                let bal = brace_balance(rest).map_err(|msg| {
                    spec_err(&format!("{msg} inside `map` body"), Some(ln), fn_opt)
                })?;
                if bal > 0 {
                    block_acc = Some(("map", ln, sl.file.clone(), rest.to_string(), bal));
                } else {
                    parse_map_decl(rest, ln, fn_opt, &types, &mut maps, &mut map_map)?;
                }
            }
            "rel" => {
                parse_rel_decl(rest, ln, fn_opt, &types, &mut maps, &mut map_map)?;
            }
            "set" => {
                parse_set_decl(rest, ln, fn_opt, &types, &mut maps, &mut map_map)?;
            }
            "sequence" => {
                if schema.features.sequences
                    && seq_forbidden.is_empty()
                    && raw_sequences.len() >= schema.limits.max_sequences
                {
                    return Err(DeclError::limit(format!(
                        "sequence count ({}) exceeds limit ({})",
                        raw_sequences.len() + 1,
                        schema.limits.max_sequences
                    )));
                }
                let bal = brace_balance(rest).map_err(|msg| {
                    spec_err(&format!("{msg} inside `sequence` body"), Some(ln), fn_opt)
                })?;
                if rest.contains('{') && bal == 0 {
                    let single = vec![(ln, sl.file.clone(), rest.to_string())];
                    parse_sequence_block(
                        &single,
                        ln,
                        fn_opt,
                        &mut raw_sequences,
                        &mut seq_forbidden,
                        &mut first_seq_forbidden_loc,
                    )?;
                } else if bal > 0 {
                    seq_buf_lines.clear();
                    seq_explicit_entries = 0;
                    seq_saw_forbidden = None;
                    if schema.features.sequences {
                        if let Some(pos) = rest.find('{') {
                            let after_open = rest[pos + 1..].trim();
                            if !after_open.is_empty() {
                                let is_forbidden = is_seq_forbidden_entry(after_open);
                                if is_forbidden {
                                    seq_saw_forbidden.get_or_insert((ln, sl.file.clone()));
                                }
                                if is_forbidden || is_seq_step_or_apply_entry(after_open) {
                                    seq_explicit_entries += 1;
                                    if seq_explicit_entries > schema.limits.max_sequence_steps {
                                        if seq_saw_forbidden.is_some() || !seq_forbidden.is_empty() {
                                            let (err_ln, err_fn) = first_seq_forbidden_loc
                                                .as_ref()
                                                .or(seq_saw_forbidden.as_ref())
                                                .map(|(l, f)| (*l, f.as_deref()))
                                                .unwrap_or((ln, fn_opt));
                                            return Err(spec_err(
                                                "forbidden dynamic loop or nested `sequence` inside `sequence`",
                                                Some(err_ln),
                                                err_fn,
                                            ));
                                        }
                                        return Err(seq_step_limit_err(
                                            Some(rest),
                                            seq_explicit_entries,
                                            schema.limits.max_sequence_steps,
                                        ));
                                    }
                                }
                            }
                        }
                    }
                    seq_buf_lines.push((ln, sl.file.clone(), rest.to_string()));
                    block_acc = Some(("sequence", ln, sl.file.clone(), String::new(), bal));
                } else {
                    return Err(spec_err("`sequence` requires `{ step <label>: ... }`", Some(ln), fn_opt));
                }
            }
            "queue" => {
                let parts: Vec<&str> = rest.split_whitespace().collect();
                let Some(of_pos) = parts.iter().position(|&p| p == "of") else {
                    return Err(spec_err(
                        "`queue` syntax: `queue <name> cap <N> of (<item1>, <item2>, ...)`",
                        Some(ln),
                        fn_opt,
                    ));
                };
                if parts.len() < 5 || parts[1] != "cap" || of_pos != 3 {
                    return Err(spec_err(
                        "`queue` syntax: `queue <name> cap <N> of (<item1>, <item2>, ...)`",
                        Some(ln),
                        fn_opt,
                    ));
                }
                let qname = parts[0];
                let cap_s = parts[2];
                if !is_ident(qname) || qname.contains("__") {
                    return Err(spec_err(&format!("invalid queue name {qname:?}"), Some(ln), fn_opt));
                }
                if queue_map.contains_key(qname) {
                    return Err(spec_err(&format!("duplicate queue {qname:?}"), Some(ln), fn_opt));
                }
                if queues.len() >= schema.limits.max_queues {
                    return Err(DeclError::limit(format!(
                        "queue count exceeds `max_queues`={}",
                        schema.limits.max_queues
                    )));
                }
                let cap: usize = cap_s
                    .parse()
                    .ok()
                    .filter(|_| cap_s.bytes().all(|b| b.is_ascii_digit()))
                    .ok_or_else(|| spec_err(&format!("invalid queue capacity {cap_s:?}"), Some(ln), fn_opt))?;
                if cap < 1 || cap > schema.limits.max_queue_cap {
                    return Err(spec_err(
                        &format!("queue {qname:?} cap {cap} must be in 1..{}", schema.limits.max_queue_cap),
                        Some(ln),
                        fn_opt,
                    ));
                }
                let max_iw = schema.limits.max_int_width.min(MAX_DOMAIN_VALUES);
                if cap + 1 > max_iw {
                    return Err(DeclError::limit(format!(
                        "queue {qname:?} cap+1 exceeds `max_int_width`={max_iw}"
                    )));
                }
                let after_of = parts[of_pos + 1..].join(" ");
                let trimmed = after_of.trim();
                let inner = trimmed
                    .strip_prefix('(')
                    .and_then(|s| s.strip_suffix(')'))
                    .unwrap_or(trimmed);
                let qitems: Vec<String> = inner
                    .replace(',', " ")
                    .replace('|', " ")
                    .split_whitespace()
                    .map(str::to_string)
                    .collect();
                let ev_limit = schema.limits.max_enum_values.min(MAX_DOMAIN_VALUES);
                if qitems.is_empty() || qitems.len() + 1 > ev_limit {
                    return Err(DeclError::limit(format!(
                        "queue {qname:?} items count {} invalid (must be 1..{})",
                        qitems.len(),
                        ev_limit - 1
                    )));
                }
                let mut seen_qi = HashSet::new();
                for it in &qitems {
                    if !is_enum_val_ident(it) || it.contains("__") {
                        return Err(spec_err(&format!("invalid queue item {it:?} in {qname:?}"), Some(ln), fn_opt));
                    }
                    if it == "none" || RESERVED_BASE.contains(&it.as_str()) {
                        return Err(spec_err(&format!("queue item {it:?} in {qname:?} is reserved (`none` cannot be queued)"), Some(ln), fn_opt));
                    }
                    if !seen_qi.insert(it.as_str()) {
                        return Err(spec_err(&format!("duplicate item {it:?} in queue {qname:?}"), Some(ln), fn_opt));
                    }
                }
                queue_map.insert(qname.to_string(), queues.len());
                queues.push(QueueDef {
                    name: qname.to_string(),
                    cap,
                    items: qitems,
                });
            }
            "bag" => {
                let parts: Vec<&str> = rest.split_whitespace().collect();
                let Some(of_pos) = parts.iter().position(|&p| p == "of") else {
                    return Err(spec_err(
                        "`bag` syntax: `bag <name> cap <N> of (<item1>, <item2>, ...)`",
                        Some(ln),
                        fn_opt,
                    ));
                };
                if parts.len() < 5 || parts[1] != "cap" || of_pos != 3 {
                    return Err(spec_err(
                        "`bag` syntax: `bag <name> cap <N> of (<item1>, <item2>, ...)`",
                        Some(ln),
                        fn_opt,
                    ));
                }
                let bname = parts[0];
                let cap_s = parts[2];
                if !is_ident(bname) || bname.contains("__") {
                    return Err(spec_err(&format!("invalid bag name {bname:?}"), Some(ln), fn_opt));
                }
                if bag_map.contains_key(bname) {
                    return Err(spec_err(&format!("duplicate bag {bname:?}"), Some(ln), fn_opt));
                }
                if bags.len() >= schema.limits.max_bags {
                    return Err(DeclError::limit(format!(
                        "bag count exceeds `max_bags`={}",
                        schema.limits.max_bags
                    )));
                }
                let cap: usize = cap_s
                    .parse()
                    .ok()
                    .filter(|_| cap_s.bytes().all(|b| b.is_ascii_digit()))
                    .ok_or_else(|| spec_err(&format!("invalid bag capacity {cap_s:?}"), Some(ln), fn_opt))?;
                if cap < 1 || cap > schema.limits.max_bag_cap {
                    return Err(spec_err(
                        &format!("bag {bname:?} cap {cap} must be in 1..{}", schema.limits.max_bag_cap),
                        Some(ln),
                        fn_opt,
                    ));
                }
                let max_iw = schema.limits.max_int_width.min(MAX_DOMAIN_VALUES);
                if cap + 1 > max_iw {
                    return Err(DeclError::limit(format!(
                        "bag {bname:?} cap+1 exceeds `max_int_width`={max_iw}"
                    )));
                }
                let after_of = parts[of_pos + 1..].join(" ");
                let trimmed = after_of.trim();
                let inner = trimmed
                    .strip_prefix('(')
                    .and_then(|s| s.strip_suffix(')'))
                    .unwrap_or(trimmed);
                let bitems: Vec<String> = inner
                    .replace(',', " ")
                    .replace('|', " ")
                    .split_whitespace()
                    .map(str::to_string)
                    .collect();
                if bitems.is_empty() || bitems.len() > schema.limits.max_bag_items {
                    return Err(DeclError::limit(format!(
                        "bag {bname:?} items count {} invalid (must be 1..`max_bag_items`={})",
                        bitems.len(),
                        schema.limits.max_bag_items
                    )));
                }
                let mut seen_bi = HashSet::new();
                for it in &bitems {
                    if !is_enum_val_ident(it) || it.contains("__") {
                        return Err(spec_err(&format!("invalid bag item {it:?} in {bname:?}"), Some(ln), fn_opt));
                    }
                    if RESERVED_BASE.contains(&it.as_str()) {
                        return Err(spec_err(&format!("bag item {it:?} in {bname:?} is reserved"), Some(ln), fn_opt));
                    }
                    if !seen_bi.insert(it.as_str()) {
                        return Err(spec_err(&format!("duplicate item {it:?} in bag {bname:?}"), Some(ln), fn_opt));
                    }
                }
                bag_map.insert(bname.to_string(), bags.len());
                bags.push(BagDef {
                    name: bname.to_string(),
                    cap,
                    items: bitems,
                });
            }
            "assume" | "rule" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires an expression"), Some(ln), fn_opt));
                }
                assume_raw.push(RawLine { ln, fn_opt: sl.file.clone(), rest: rest.to_string() });
            }
            "init" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires an expression"), Some(ln), fn_opt));
                }
                init_raw.push(RawLine { ln, fn_opt: sl.file.clone(), rest: rest.to_string() });
            }
            "deny" => deny_raw.push(RawKv { ln, fn_opt: sl.file.clone(), head: head.to_string(), rest: rest.to_string() }),
            "transition" => tr_raw.push(RawKv { ln, fn_opt: sl.file.clone(), head: head.to_string(), rest: rest.to_string() }),
            "action" => {
                if is_first_match_header(rest) {
                    let bal = brace_balance(rest).map_err(|msg| {
                        spec_err(&format!("{msg} inside `action first_match` body"), Some(ln), fn_opt)
                    })?;
                    if rest.contains('{') && bal == 0 {
                        expand_first_match_block(
                            rest,
                            ln,
                            fn_opt,
                            head,
                            schema.limits.max_transitions,
                            &mut act_raw,
                        )?;
                    } else if bal > 0 {
                        block_acc = Some(("action_first_match", ln, sl.file.clone(), rest.to_string(), bal));
                    } else {
                        return Err(spec_err(
                            "`action first_match` requires `{ <branches> }`",
                            Some(ln),
                            fn_opt,
                        ));
                    }
                } else {
                    let raw_kv = RawKv { ln, fn_opt: sl.file.clone(), head: head.to_string(), rest: rest.to_string() };
                    for expanded in expand_grouped_actions(&raw_kv, schema.limits.max_transitions)? {
                        act_raw.push(expanded);
                    }
                }
            }
            "trans" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires an expression"), Some(ln), fn_opt));
                }
                raw_trans_raw.push(RawLine { ln, fn_opt: sl.file.clone(), rest: rest.to_string() });
            }
            "forbid" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires an expression"), Some(ln), fn_opt));
                }
                forbid_raw.push(RawLine { ln, fn_opt: sl.file.clone(), rest: rest.to_string() });
            }
            "eventually" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires an expression"), Some(ln), fn_opt));
                }
                ev_raw.push(RawLine { ln, fn_opt: sl.file.clone(), rest: rest.to_string() });
            }
            "always_eventually" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires `<trig> -> <goal>`"), Some(ln), fn_opt));
                }
                ae_raw.push(RawLine { ln, fn_opt: sl.file.clone(), rest: rest.to_string() });
            }
            "fair" | "weak_fair" | "strong_fair" => {
                if rest.is_empty() {
                    return Err(spec_err(&format!("`{head}` requires an action or expression"), Some(ln), fn_opt));
                }
                fair_raw.push((canon.to_string(), ln, sl.file.clone(), rest.to_string()));
            }
            other => {
                return Err(spec_err(&format!("unhandled directive {other:?}"), Some(ln), fn_opt));
            }
        }
    }

    if let Some((bkind, b_ln, b_fn, _, _)) = block_acc {
        return Err(spec_err(&format!("unclosed '{{' in `{bkind}`"), Some(b_ln), b_fn.as_deref()));
    }

    let final_mode = mode.unwrap_or_else(|| schema.default_mode.clone());
    let final_steps = steps.unwrap_or(schema.default_steps);

    // Structural validation
    let state_list = match states {
        Some(sl) => sl,
        None => {
            if schema.features.state_machine {
                return Err(spec_err(
                    &format!("missing required `{}` directive", schema.keywords["states"]),
                    None,
                    opts.source_name,
                ));
            }
            Vec::new()
        }
    };
    if schema.features.state_machine && schema.features.initial_required && initial_state.is_none() {
        return Err(spec_err(
            &format!("missing required `{}` directive", schema.keywords["initial"]),
            None,
            opts.source_name,
        ));
    }
    if let Some(ref init_st) = initial_state {
        if !state_list.iter().any(|s| s == init_st) {
            return Err(spec_err(
                &format!(
                    "`{}` state {:?} not declared in `{}`{}",
                    schema.keywords["initial"],
                    init_st,
                    schema.keywords["states"],
                    did_you_mean(init_st, state_list.iter().map(String::as_str))
                ),
                None,
                opts.source_name,
            ));
        }
    }
    let role_list = roles.unwrap_or_default();
    let role_set: HashSet<String> = role_list.iter().cloned().collect();
    for (uname, uroles) in &users {
        if role_set.is_empty() {
            return Err(spec_err(
                &format!("`user {uname}` declared without `roles` directive"),
                None,
                opts.source_name,
            ));
        }
        for r in uroles {
            if !role_set.contains(r) {
                return Err(spec_err(
                    &format!(
                        "user {uname:?} references unknown role {r:?}{}",
                        did_you_mean(r, role_list.iter().map(String::as_str))
                    ),
                    None,
                    opts.source_name,
                ));
            }
        }
    }
    let rec_list = records.unwrap_or_default();
    if !rec_list.is_empty() && users.is_empty() {
        return Err(spec_err("`records` requires at least one `user` directive", None, opts.source_name));
    }

    // Aggregate limits
    let pool_flags: usize = pools
        .iter()
        .map(|p| p.size * p.fields.iter().filter(|f| matches!(f.kind, PoolFieldKind::Bool)).count())
        .sum();
    let pool_ints: usize = pools
        .iter()
        .map(|p| p.size * p.fields.iter().filter(|f| matches!(f.kind, PoolFieldKind::Int(_, _))).count())
        .sum();
    let pool_enums: usize = pools
        .iter()
        .map(|p| p.size * p.fields.iter().filter(|f| matches!(f.kind, PoolFieldKind::Enum(_))).count())
        .sum();
    let queue_ints = queues.len();
    let queue_enums: usize = queues.iter().map(|q| q.cap).sum();
    let bag_ints: usize = bags.iter().map(|b| 1 + b.items.len()).sum();

    let total_flags = flags.len() + vars_bool.len() + pool_flags;
    if total_flags > schema.limits.max_flags {
        return Err(DeclError::limit(format!(
            "{total_flags} flags/bools exceeds `max_flags`={}",
            schema.limits.max_flags
        )));
    }
    let total_ints = counters.len() + ints.len() + pool_ints + queue_ints + bag_ints;
    if total_ints > schema.limits.max_ints {
        return Err(DeclError::limit(format!(
            "{total_ints} counters/ints exceeds `max_ints`={}",
            schema.limits.max_ints
        )));
    }
    let total_enums = usize::from(!state_list.is_empty()) + rec_list.len() + enums.len() + pool_enums + queue_enums;
    if total_enums > schema.limits.max_enums {
        return Err(DeclError::limit(format!(
            "{total_enums} enum/state/record vars exceeds `max_enums`={}",
            schema.limits.max_enums
        )));
    }
    let mut total_map_struct_cells: usize = 0;
    for m in &maps {
        let mut prod: usize = 1;
        for dom in &m.key_domains {
            prod = prod.saturating_mul(dom.len());
        }
        let mult = match &m.value {
            MapValueKind::Scalar(_, _) => 1,
            MapValueKind::Record(fields) => fields.len(),
        };
        total_map_struct_cells = total_map_struct_cells.saturating_add(prod.saturating_mul(mult));
    }
    for st in &structs {
        total_map_struct_cells = total_map_struct_cells.saturating_add(st.fields.len());
    }
    if total_map_struct_cells > schema.limits.max_map_cells {
        return Err(DeclError::limit(format!(
            "{total_map_struct_cells} expanded map/set/struct cells exceeds `max_map_cells`={}",
            schema.limits.max_map_cells
        )));
    }

    // Identifier disjointness
    let mut reserved_vars: HashSet<String> = RESERVED_BASE.iter().map(|s| (*s).to_string()).collect();
    if !users.is_empty() || !rec_list.is_empty() {
        for s in ["none", "actor", "has_role"] {
            reserved_vars.insert(s.to_string());
        }
    }
    if schema.features.pools || schema.features.maps {
        for s in ["forall", "exists", "count", "in"] {
            reserved_vars.insert(s.to_string());
        }
    }
    if schema.features.queues {
        reserved_vars.insert("none".to_string());
    }
    if schema.features.state_machine {
        reserved_vars.insert("state".to_string());
        for ck in CLAUSE_KEYWORDS {
            if *ck != "havoc" && *ck != "apply" {
                reserved_vars.insert((*ck).to_string());
            }
        }
        reserved_vars.insert(schema.keywords["havoc"].clone());
        reserved_vars.insert(schema.keywords["apply"].clone());
        if schema.features.queues {
            for k in QUEUE_CLAUSE_KEYWORDS {
                reserved_vars.insert((*k).to_string());
            }
        }
        if schema.features.bags {
            for k in BAG_CLAUSE_KEYWORDS {
                reserved_vars.insert((*k).to_string());
            }
        }
        if schema.features.maps {
            for k in MAP_CLAUSE_KEYWORDS {
                reserved_vars.insert((*k).to_string());
            }
        }
    }

    let mut all_names: HashSet<String> = HashSet::new();
    let mut all_xry: HashSet<String> = HashSet::new();
    fn check_var_name(
        vname: &str,
        xname: &str,
        reserved_vars: &HashSet<String>,
        schema: &DeclarativeSchema,
        all_names: &mut HashSet<String>,
        all_xry: &mut HashSet<String>,
        source_name: Option<&str>,
    ) -> Result<(), DeclError> {
        if reserved_vars.contains(vname) {
            return Err(spec_err(&format!("variable name {vname:?} is reserved"), None, source_name));
        }
        if schema.expr_macros.contains_key(vname) {
            return Err(spec_err(
                &format!("identifier {vname:?} collides with expression macro `{vname}`"),
                None,
                source_name,
            ));
        }
        if !all_names.insert(vname.to_string()) {
            return Err(spec_err(&format!("duplicate variable/record name {vname:?}"), None, source_name));
        }
        if !all_xry.insert(xname.to_string()) {
            return Err(spec_err(&format!("internal lowered variable name collision: {xname:?}"), None, source_name));
        }
        Ok(())
    }

    if !state_list.is_empty() {
        all_names.insert("state".to_string());
        all_xry.insert("wf_state".to_string());
    }
    for f in &flags { check_var_name(f, &format!("flg_{f}"), &reserved_vars, schema, &mut all_names, &mut all_xry, opts.source_name)?; }
    for v in &vars_bool { check_var_name(v, &format!("var_{v}"), &reserved_vars, schema, &mut all_names, &mut all_xry, opts.source_name)?; }
    for (c, _, _) in &counters { check_var_name(c, &format!("cnt_{c}"), &reserved_vars, schema, &mut all_names, &mut all_xry, opts.source_name)?; }
    for (iv, _, _) in &ints { check_var_name(iv, &format!("int_{iv}"), &reserved_vars, schema, &mut all_names, &mut all_xry, opts.source_name)?; }
    for (e, _) in &enums { check_var_name(e, &format!("enm_{e}"), &reserved_vars, schema, &mut all_names, &mut all_xry, opts.source_name)?; }
    for r in &rec_list { check_var_name(r, &format!("rec_{r}"), &reserved_vars, schema, &mut all_names, &mut all_xry, opts.source_name)?; }
    for p in &pools {
        if reserved_vars.contains(&p.name) {
            return Err(spec_err(&format!("pool name {:?} is reserved", p.name), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(&p.name) {
            return Err(spec_err(
                &format!("identifier {:?} collides with expression macro `{}`", p.name, p.name),
                None,
                opts.source_name,
            ));
        }
        if !all_names.insert(p.name.clone()) {
            return Err(spec_err(&format!("duplicate variable/container name {:?}", p.name), None, opts.source_name));
        }
    }
    for q in &queues {
        if reserved_vars.contains(&q.name) {
            return Err(spec_err(&format!("queue name {:?} is reserved", q.name), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(&q.name) {
            return Err(spec_err(
                &format!("identifier {:?} collides with expression macro `{}`", q.name, q.name),
                None,
                opts.source_name,
            ));
        }
        if !all_names.insert(q.name.clone()) {
            return Err(spec_err(&format!("duplicate variable/container name {:?}", q.name), None, opts.source_name));
        }
    }
    for b in &bags {
        if reserved_vars.contains(&b.name) {
            return Err(spec_err(&format!("bag name {:?} is reserved", b.name), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(&b.name) {
            return Err(spec_err(
                &format!("identifier {:?} collides with expression macro `{}`", b.name, b.name),
                None,
                opts.source_name,
            ));
        }
        if !all_names.insert(b.name.clone()) {
            return Err(spec_err(&format!("duplicate variable/container name {:?}", b.name), None, opts.source_name));
        }
    }
    for m in &maps {
        if reserved_vars.contains(&m.name) {
            return Err(spec_err(&format!("map/set/rel name {:?} is reserved", m.name), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(&m.name) {
            return Err(spec_err(
                &format!("identifier {:?} collides with expression macro `{}`", m.name, m.name),
                None,
                opts.source_name,
            ));
        }
        if !all_names.insert(m.name.clone()) {
            return Err(spec_err(&format!("duplicate variable/container name {:?}", m.name), None, opts.source_name));
        }
    }
    for st in &structs {
        if reserved_vars.contains(&st.name) {
            return Err(spec_err(&format!("struct name {:?} is reserved", st.name), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(&st.name) {
            return Err(spec_err(
                &format!("identifier {:?} collides with expression macro `{}`", st.name, st.name),
                None,
                opts.source_name,
            ));
        }
        if !all_names.insert(st.name.clone()) {
            return Err(spec_err(&format!("duplicate variable/container name {:?}", st.name), None, opts.source_name));
        }
    }
    let mut type_names: Vec<&String> = types.keys().collect();
    type_names.sort();
    for tname in type_names {
        if reserved_vars.contains(tname) {
            return Err(spec_err(&format!("type name {tname:?} is reserved"), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(tname) {
            return Err(spec_err(
                &format!("identifier {tname:?} collides with expression macro `{tname}`"),
                None,
                opts.source_name,
            ));
        }
        if !all_names.insert(tname.clone()) {
            return Err(spec_err(
                &format!("type name {tname:?} collides with declared variable/container name"),
                None,
                opts.source_name,
            ));
        }
    }
    for (uname, _) in &users {
        if all_names.contains(uname) {
            return Err(spec_err(&format!("user {uname:?} collides with variable name"), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(uname) {
            return Err(spec_err(
                &format!("user {uname:?} collides with expression macro `{uname}`"),
                None,
                opts.source_name,
            ));
        }
    }
    for rname in &role_list {
        if all_names.contains(rname) {
            return Err(spec_err(&format!("role {rname:?} collides with variable name"), None, opts.source_name));
        }
        if schema.expr_macros.contains_key(rname) {
            return Err(spec_err(
                &format!("role {rname:?} collides with expression macro `{rname}`"),
                None,
                opts.source_name,
            ));
        }
    }

    // Build decls table
    let mut decls: Vec<VarDecl> = Vec::new();
    let mut decl_idx_by_domain: HashMap<String, usize> = HashMap::new();
    let add_decl = |d: VarDecl, decls: &mut Vec<VarDecl>, map: &mut HashMap<String, usize>| {
        let idx = decls.len();
        map.insert(d.domain_name.clone(), idx);
        decls.push(d);
    };

    if !state_list.is_empty() {
        let xvals: Vec<String> = state_list.iter().map(|s| format!("st_{s}")).collect();
        add_decl(
            VarDecl {
                domain_name: "state".to_string(),
                xry_name: "wf_state".to_string(),
                kind: VarKind::State,
                values: VarValues::Strings(state_list.clone()),
                xry_values: VarValues::Strings(xvals),
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for f in &flags {
        add_decl(
            VarDecl {
                domain_name: f.clone(),
                xry_name: format!("flg_{f}"),
                kind: VarKind::Flag,
                values: VarValues::Empty,
                xry_values: VarValues::Empty,
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for v in &vars_bool {
        add_decl(
            VarDecl {
                domain_name: v.clone(),
                xry_name: format!("var_{v}"),
                kind: VarKind::Var,
                values: VarValues::Empty,
                xry_values: VarValues::Empty,
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for (c, lo, hi) in &counters {
        let vals: Vec<i64> = (*lo..=*hi).collect();
        add_decl(
            VarDecl {
                domain_name: c.clone(),
                xry_name: format!("cnt_{c}"),
                kind: VarKind::Counter,
                values: VarValues::Ints(vals.clone()),
                xry_values: VarValues::Ints(vals),
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for (iv, lo, hi) in &ints {
        let vals: Vec<i64> = (*lo..=*hi).collect();
        add_decl(
            VarDecl {
                domain_name: iv.clone(),
                xry_name: format!("int_{iv}"),
                kind: VarKind::Int,
                values: VarValues::Ints(vals.clone()),
                xry_values: VarValues::Ints(vals),
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for (e, evs) in &enums {
        let xvals: Vec<String> = evs.iter().map(|v| format!("ev_{v}")).collect();
        add_decl(
            VarDecl {
                domain_name: e.clone(),
                xry_name: format!("enm_{e}"),
                kind: VarKind::Enum,
                values: VarValues::Strings(evs.clone()),
                xry_values: VarValues::Strings(xvals),
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for r in &rec_list {
        let mut vals = vec!["none".to_string()];
        for (u, _) in &users {
            vals.push(u.clone());
        }
        let xvals: Vec<String> = vals.iter().map(|u| format!("u_{u}")).collect();
        add_decl(
            VarDecl {
                domain_name: r.clone(),
                xry_name: format!("rec_{r}"),
                kind: VarKind::Record,
                values: VarValues::Strings(vals),
                xry_values: VarValues::Strings(xvals),
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
    }
    for p in &pools {
        for idx in 0..p.keys.len() {
            for (fi, pf) in p.fields.iter().enumerate() {
                let dname = p.cell_domain_name(idx, fi);
                let xname = p.cell_xry_name(idx, fi);
                if !all_xry.insert(xname.clone()) {
                    return Err(spec_err(&format!("internal pool variable collision: {xname:?}"), None, opts.source_name));
                }
                let (vk, vals, xvals) = field_kind_to_var_decl_parts(&pf.kind);
                add_decl(
                    VarDecl {
                        domain_name: dname,
                        xry_name: xname,
                        kind: vk,
                        values: vals,
                        xry_values: xvals,
                        is_internal: true,
                        is_container_internal: false,
                        display_name: p.cell_display_name(idx, fi),
                    },
                    &mut decls,
                    &mut decl_idx_by_domain,
                );
            }
        }
    }
    for q in &queues {
        let len_dname = format!("{}__len", q.name);
        let len_xname = format!("q_{}_{}__len", q.name.len(), q.name);
        if !all_xry.insert(len_xname.clone()) {
            return Err(spec_err(&format!("internal queue variable collision: {len_xname:?}"), None, opts.source_name));
        }
        let lvals: Vec<i64> = (0..=(q.cap as i64)).collect();
        add_decl(
            VarDecl {
                domain_name: len_dname,
                xry_name: len_xname,
                kind: VarKind::Int,
                values: VarValues::Ints(lvals.clone()),
                xry_values: VarValues::Ints(lvals),
                is_internal: true,
                is_container_internal: true,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
        let mut svals = vec!["none".to_string()];
        svals.extend(q.items.iter().cloned());
        let sxvals: Vec<String> = svals.iter().map(|v| format!("ev_{v}")).collect();
        for k in 0..q.cap {
            let sdname = format!("{}__slot_{k}", q.name);
            let sxname = format!("q_{}_{}__slot_{k}", q.name.len(), q.name);
            if !all_xry.insert(sxname.clone()) {
                return Err(spec_err(&format!("internal queue variable collision: {sxname:?}"), None, opts.source_name));
            }
            add_decl(
                VarDecl {
                    domain_name: sdname,
                    xry_name: sxname,
                    kind: VarKind::Enum,
                    values: VarValues::Strings(svals.clone()),
                    xry_values: VarValues::Strings(sxvals.clone()),
                    is_internal: true,
                    is_container_internal: true,
                    display_name: None,
                },
                &mut decls,
                &mut decl_idx_by_domain,
            );
        }
    }
    for b in &bags {
        let len_dname = format!("{}__len", b.name);
        let len_xname = format!("b_{}_{}__len", b.name.len(), b.name);
        if !all_xry.insert(len_xname.clone()) {
            return Err(spec_err(&format!("internal bag variable collision: {len_xname:?}"), None, opts.source_name));
        }
        let bvals: Vec<i64> = (0..=(b.cap as i64)).collect();
        add_decl(
            VarDecl {
                domain_name: len_dname,
                xry_name: len_xname,
                kind: VarKind::Int,
                values: VarValues::Ints(bvals.clone()),
                xry_values: VarValues::Ints(bvals.clone()),
                is_internal: true,
                is_container_internal: true,
                display_name: None,
            },
            &mut decls,
            &mut decl_idx_by_domain,
        );
        for item in &b.items {
            let cdname = format!("{}__cnt_{item}", b.name);
            let cxname = format!("b_{}_{}__cnt_{item}", b.name.len(), b.name);
            if !all_xry.insert(cxname.clone()) {
                return Err(spec_err(&format!("internal bag variable collision: {cxname:?}"), None, opts.source_name));
            }
            add_decl(
                VarDecl {
                    domain_name: cdname,
                    xry_name: cxname,
                    kind: VarKind::Int,
                    values: VarValues::Ints(bvals.clone()),
                    xry_values: VarValues::Ints(bvals.clone()),
                    is_internal: true,
                    is_container_internal: true,
                    display_name: None,
                },
                &mut decls,
                &mut decl_idx_by_domain,
            );
        }
    }
    for m in &maps {
        for kis in m.all_key_combos() {
            match &m.value {
                MapValueKind::Scalar(kind, _) => {
                    let dname = m.cell_domain_name(&kis, None);
                    let xname = m.cell_xry_name(&kis, None);
                    if !all_xry.insert(xname.clone()) {
                        return Err(spec_err(&format!("internal map variable collision: {xname:?}"), None, opts.source_name));
                    }
                    let (vk, vals, xvals) = field_kind_to_var_decl_parts(kind);
                    add_decl(
                        VarDecl {
                            domain_name: dname,
                            xry_name: xname,
                            kind: vk,
                            values: vals,
                            xry_values: xvals,
                            is_internal: true,
                            is_container_internal: false,
                            display_name: Some(m.cell_display_name(&kis, None)),
                        },
                        &mut decls,
                        &mut decl_idx_by_domain,
                    );
                }
                MapValueKind::Record(fields) => {
                    for (fi, pf) in fields.iter().enumerate() {
                        let dname = m.cell_domain_name(&kis, Some(fi));
                        let xname = m.cell_xry_name(&kis, Some(fi));
                        if !all_xry.insert(xname.clone()) {
                            return Err(spec_err(&format!("internal map variable collision: {xname:?}"), None, opts.source_name));
                        }
                        let (vk, vals, xvals) = field_kind_to_var_decl_parts(&pf.kind);
                        add_decl(
                            VarDecl {
                                domain_name: dname,
                                xry_name: xname,
                                kind: vk,
                                values: vals,
                                xry_values: xvals,
                                is_internal: true,
                                is_container_internal: false,
                                display_name: Some(m.cell_display_name(&kis, Some(&pf.name))),
                            },
                            &mut decls,
                            &mut decl_idx_by_domain,
                        );
                    }
                }
            }
        }
    }
    for st in &structs {
        for (fi, pf) in st.fields.iter().enumerate() {
            let dname = st.field_domain_name(fi);
            let xname = st.field_xry_name(fi);
            if !all_xry.insert(xname.clone()) {
                return Err(spec_err(&format!("internal struct variable collision: {xname:?}"), None, opts.source_name));
            }
            let (vk, vals, xvals) = field_kind_to_var_decl_parts(&pf.kind);
            add_decl(
                VarDecl {
                    domain_name: dname,
                    xry_name: xname,
                    kind: vk,
                    values: vals,
                    xry_values: xvals,
                    is_internal: true,
                    is_container_internal: false,
                    display_name: Some(st.field_display_name(fi)),
                },
                &mut decls,
                &mut decl_idx_by_domain,
            );
        }
    }

    if decls.is_empty() && raw_sequences.is_empty() {
        return Err(spec_err("spec declares no state variables", None, opts.source_name));
    }

    if matches!(final_mode.as_str(), "ltl" | "ltl_complete") && final_steps < 1 {
        return Err(spec_err(
            &format!("mode {final_mode:?} requires `{} >= 1` for lasso loop detection", schema.keywords["steps"]),
            None,
            opts.source_name,
        ));
    }

    let state_set: HashSet<String> = state_list.iter().cloned().collect();
    let user_set: HashSet<String> = users.iter().map(|(u, _)| u.clone()).collect();
    let rec_set: HashSet<String> = rec_list.iter().cloned().collect();
    let pools_by_name: HashMap<String, PoolDef> = pools.iter().map(|p| (p.name.clone(), p.clone())).collect();
    let queues_by_name: HashMap<String, QueueDef> = queues.iter().map(|q| (q.name.clone(), q.clone())).collect();
    let bags_by_name: HashMap<String, BagDef> = bags.iter().map(|b| (b.name.clone(), b.clone())).collect();
    let maps_by_name: HashMap<String, MapDef> = maps.iter().map(|m| (m.name.clone(), m.clone())).collect();
    let structs_by_name: HashMap<String, StructDef> = structs.iter().map(|s| (s.name.clone(), s.clone())).collect();

    let mut active_container_kws = HashSet::new();
    if schema.features.queues {
        for k in QUEUE_CLAUSE_KEYWORDS {
            active_container_kws.insert((*k).to_string());
        }
    }
    if schema.features.bags {
        for k in BAG_CLAUSE_KEYWORDS {
            active_container_kws.insert((*k).to_string());
        }
    }
    if schema.features.maps {
        for k in MAP_CLAUSE_KEYWORDS {
            active_container_kws.insert((*k).to_string());
        }
    }

    let mut existing_syms_bt: BTreeSet<String> = BTreeSet::new();
    for k in decl_idx_by_domain.keys() { existing_syms_bt.insert(k.clone()); }
    for s in &state_list { existing_syms_bt.insert(s.clone()); }
    for r in &role_list { existing_syms_bt.insert(r.clone()); }
    for (u, _) in &users { existing_syms_bt.insert(u.clone()); }
    for r in &rec_list { existing_syms_bt.insert(r.clone()); }
    for p in &pools { existing_syms_bt.insert(p.name.clone()); }
    for q in &queues { existing_syms_bt.insert(q.name.clone()); }
    for b in &bags { existing_syms_bt.insert(b.name.clone()); }
    for m in &maps { existing_syms_bt.insert(m.name.clone()); }
    for st in &structs { existing_syms_bt.insert(st.name.clone()); }
    for rs in &raw_sequences { existing_syms_bt.insert(rs.name.clone()); }
    for em in schema.expr_macros.keys() { existing_syms_bt.insert(em.clone()); }
    let existing_syms_hs: HashSet<String> = existing_syms_bt.iter().cloned().collect();

    // Check sequence names don't collide with existing decl/container/type names.
    for rs in &raw_sequences {
        if reserved_vars.contains(&rs.name) {
            return Err(spec_err(&format!("sequence name {:?} is reserved", rs.name), Some(rs.ln), rs.fn_opt.as_deref()));
        }
        if schema.expr_macros.contains_key(&rs.name) {
            return Err(spec_err(
                &format!("sequence name {:?} collides with expression macro `{}`", rs.name, rs.name),
                Some(rs.ln),
                rs.fn_opt.as_deref(),
            ));
        }
        if all_names.contains(&rs.name) {
            return Err(spec_err(
                &format!("sequence name {:?} collides with declared variable/container name", rs.name),
                Some(rs.ln),
                rs.fn_opt.as_deref(),
            ));
        }
    }

    // Build stub SequenceDefs so `<name>.pc` resolves during expression parsing (incl. forward/cross refs).
    let sm_planner = DefaultStepMacroPlanner;
    let mut seq_stubs: Vec<SequenceDef> = Vec::with_capacity(raw_sequences.len());
    for rs in &raw_sequences {
        let mut stub_existing_labels = rs.explicit_labels.clone();
        let mut stub_steps: Vec<SequenceStepDef> = Vec::with_capacity(rs.entries.len());
        for entry in &rs.entries {
            match entry {
                RawSeqEntry::Step { ln, fn_opt, label, .. } => {
                    stub_steps.push(SequenceStepDef {
                        label: label.clone(),
                        guard: BoolExpr::Const(true),
                        effect: BoolExpr::Const(true),
                        modified: Vec::new(),
                        sym_writes: Vec::new(),
                        origin: SequenceOriginMeta {
                            source_file: fn_opt.clone(),
                            source_line: Some(*ln),
                            group_id: Some(format!("sequence:{}", rs.name)),
                            synthetic_role: None,
                            frontend_origin: None,
                        },
                    });
                }
                RawSeqEntry::MacroCall { ln, fn_opt, call_label, macro_name, args } => {
                    let req = StepMacroCallRequest {
                        sequence_name: rs.name.clone(),
                        call_label: call_label.clone(),
                        macro_name: macro_name.clone(),
                        args: args.clone(),
                        sequence_enabled: schema.features.sequences,
                        existing_step_labels: stub_existing_labels.clone(),
                        source_file: fn_opt.clone(),
                        source_line: Some(*ln),
                        frontend_origin: None,
                    };
                    let planned = sm_planner
                        .plan_call_labels(&step_macro_defs, &req, &step_macro_limits)
                        .map_err(|e| DeclError {
                            kind: e.kind,
                            message: spec_err(&e.message, Some(*ln), fn_opt.as_deref()).message,
                        })?;
                    for (label, source_macros) in planned {
                        if !opts.disabled_step_macros.is_empty()
                            && source_macros
                                .iter()
                                .any(|m| opts.disabled_step_macros.contains(m))
                        {
                            continue;
                        }
                        stub_existing_labels.insert(label.clone());
                        stub_steps.push(SequenceStepDef {
                            label,
                            guard: BoolExpr::Const(true),
                            effect: BoolExpr::Const(true),
                            modified: Vec::new(),
                            sym_writes: Vec::new(),
                            origin: SequenceOriginMeta {
                                source_file: fn_opt.clone(),
                                source_line: Some(*ln),
                                group_id: Some(format!("step_macro:{}:{call_label}", rs.name)),
                                synthetic_role: None,
                                frontend_origin: None,
                            },
                        });
                    }
                }
            }
        }
        seq_stubs.push(SequenceDef {
            name: rs.name.clone(),
            steps: stub_steps,
            origin: SequenceOriginMeta {
                source_file: rs.fn_opt.clone(),
                source_line: Some(rs.ln),
                group_id: Some(format!("sequence:{}", rs.name)),
                synthetic_role: None,
                frontend_origin: None,
            },
        });
    }

    let parse_env = ParseExprEnv {
        decls: &decls,
        decl_idx_by_domain: &decl_idx_by_domain,
        states: &state_set,
        roles: &role_set,
        users: &user_set,
        records: &rec_set,
        pools: &pools_by_name,
        queues: &queues_by_name,
        bags: &bags_by_name,
        maps: &maps_by_name,
        structs: &structs_by_name,
        expr_macros: &schema.expr_macros,
        pools_enabled: schema.features.pools,
        queues_enabled: schema.features.queues,
        bags_enabled: schema.features.bags,
        maps_enabled: schema.features.maps,
        sequences: &seq_stubs,
        expr_macro_overrides: &opts.expr_macro_overrides,
    };

    let empty_bvs = HashMap::new();
    let mut used_expr_macros: Vec<String> = Vec::new();
    let mut used_effect_macros: Vec<String> = Vec::new();
    let mut used_macros: Vec<String> = Vec::new();

    // Expand deferred step macro calls now that `parse_env` (incl. forward vars & `seq_stubs`) is complete.
    let mut sm_bv_counter = 0usize;
    for rs in &mut raw_sequences {
        let mut existing_labels = rs.explicit_labels.clone();
        let entries = std::mem::take(&mut rs.entries);
        let mut steps: Vec<RawSeqStep> = Vec::with_capacity(entries.len());
        for entry in entries {
            match entry {
                RawSeqEntry::Step { ln, fn_opt, label, body } => {
                    steps.push(RawSeqStep {
                        ln,
                        fn_opt,
                        label,
                        body,
                        origin: None,
                    });
                }
                RawSeqEntry::MacroCall { ln, fn_opt, call_label, macro_name, args } => {
                    let req = StepMacroCallRequest {
                        sequence_name: rs.name.clone(),
                        call_label,
                        macro_name,
                        args,
                        sequence_enabled: schema.features.sequences,
                        existing_step_labels: existing_labels.clone(),
                        source_file: fn_opt.clone(),
                        source_line: Some(ln),
                        frontend_origin: None,
                    };
                    let mut alloc_fresh = || loop {
                        let name = format!("_smbv{sm_bv_counter}");
                        sm_bv_counter += 1;
                        if step_macro_used_idents.insert(name.clone()) {
                            return name;
                        }
                    };
                    let mut single_validate =
                        |mname: &str, param: &PropertyParam, raw_arg: &str| -> Result<String, DeclError> {
                            let mut parse_expr_cb = |e_s: &str, w_s: &str| {
                                let res = parse_expr(
                                    e_s,
                                    Some(ln),
                                    fn_opt.as_deref(),
                                    w_s,
                                    &parse_env,
                                    true,
                                    false,
                                    &empty_bvs,
                                    &mut fresh_bv_counter,
                                    &existing_syms_hs,
                                )?;
                                for em in res.used_expr_macros {
                                    if !used_expr_macros.contains(&em) {
                                        used_expr_macros.push(em);
                                    }
                                }
                                Ok(())
                            };
                            let mut subs = validate_macro_args(
                                mname,
                                std::slice::from_ref(param),
                                &[],
                                &[raw_arg.to_string()],
                                &parse_env,
                                &empty_bvs,
                                true,
                                &mut parse_expr_cb,
                                Some(ln),
                                fn_opt.as_deref(),
                            )
                            .map_err(|e| e.decl)?;
                            subs.remove(&param.name).ok_or_else(|| {
                                spec_err(
                                    &format!(
                                        "step macro `{mname}` parameter `{}` produced no validated value",
                                        param.name
                                    ),
                                    Some(ln),
                                    fn_opt.as_deref(),
                                )
                            })
                        };
                    let expanded = sm_planner
                        .expand_call_validated(
                            &step_macro_defs,
                            &req,
                            &step_macro_limits,
                            &mut alloc_fresh,
                            &mut single_validate,
                        )
                        .map_err(|e| DeclError {
                            kind: e.kind,
                            message: spec_err(&e.message, Some(ln), fn_opt.as_deref()).message,
                        })?;
                    for mname in expanded.used_macros {
                        if !used_step_macros.contains(&mname) {
                            used_step_macros.push(mname);
                        }
                    }
                    for es in expanded.steps {
                        if !opts.disabled_step_macros.is_empty()
                            && es
                                .source_macros
                                .iter()
                                .any(|m| opts.disabled_step_macros.contains(m))
                        {
                            continue;
                        }
                        let body = if !opts.neutralized_step_macros.is_empty()
                            && es
                                .source_macros
                                .iter()
                                .any(|m| opts.neutralized_step_macros.contains(m))
                        {
                            "true => true".to_string()
                        } else {
                            es.clauses
                        };
                        existing_labels.insert(es.label.clone());
                        steps.push(RawSeqStep {
                            ln,
                            fn_opt: fn_opt.clone(),
                            label: es.label,
                            body,
                            origin: Some(es.origin),
                        });
                    }
                }
            }
        }
        rs.steps = steps;
    }

    #[allow(clippy::too_many_arguments)]
    fn run_parse_expr_res_fn(
        raw_s: &str,
        ln: Option<usize>,
        fn_opt: Option<&str>,
        where_ctx: &str,
        allow_next: bool,
        allow_actor: bool,
        bvs: &HashMap<String, BoundVar>,
        fctr: &mut usize,
        parse_env: &ParseExprEnv<'_>,
        existing_syms_hs: &HashSet<String>,
        used_expr_macros: &mut Vec<String>,
    ) -> Result<ExprResult, DeclError> {
        let mut res = parse_expr(
            raw_s,
            ln,
            fn_opt,
            where_ctx,
            parse_env,
            allow_next,
            allow_actor,
            bvs,
            fctr,
            existing_syms_hs,
        )
        .map_err(|e| e.decl)?;
        for em in std::mem::take(&mut res.used_expr_macros) {
            if !used_expr_macros.contains(&em) {
                used_expr_macros.push(em);
            }
        }
        Ok(res)
    }

    fn run_parse_expr_fn(
        raw_s: &str,
        ln: Option<usize>,
        fn_opt: Option<&str>,
        where_ctx: &str,
        allow_next: bool,
        allow_actor: bool,
        bvs: &HashMap<String, BoundVar>,
        fctr: &mut usize,
        parse_env: &ParseExprEnv<'_>,
        existing_syms_hs: &HashSet<String>,
        used_expr_macros: &mut Vec<String>,
    ) -> Result<(BoolExpr, HashSet<String>, HashSet<String>), DeclError> {
        let res = run_parse_expr_res_fn(
            raw_s,
            ln,
            fn_opt,
            where_ctx,
            allow_next,
            allow_actor,
            bvs,
            fctr,
            parse_env,
            existing_syms_hs,
            used_expr_macros,
        )?;
        Ok((res.expr, res.modified_xry, res.next_containers))
    }

    // Initializations
    let mut inits: Vec<BoolExpr> = Vec::new();
    if let Some(ref init_st) = initial_state {
        inits.push(BoolExpr::StateEq {
            state: init_st.clone(),
            positive: true,
            is_next: false,
        });
    }
    if schema.features.flags_init_false {
        for f in &flags {
            inits.push(BoolExpr::BoolRef {
                name: f.clone(),
                positive: false,
                is_next: false,
            });
        }
    }
    for (cname, lo, hi) in &counters {
        let cinit = if *lo <= 0 && 0 <= *hi { 0 } else { *lo };
        inits.push(BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::Var {
                name: cname.clone(),
                is_next: false,
            },
            rhs: IntExpr::Const(cinit),
        });
    }
    for r in &rec_list {
        inits.push(BoolExpr::RecEqUser {
            slot: r.clone(),
            user: "none".to_string(),
            positive: true,
            is_next: false,
        });
    }
    for p in &pools {
        for idx in 0..p.keys.len() {
            for (fi, pf) in p.fields.iter().enumerate() {
                let dname = p.cell_domain_name(idx, fi);
                push_field_default_init(dname, &pf.default, &mut inits);
            }
        }
    }
    for m in &maps {
        if m.is_set {
            if let Some(ref init_keys) = m.set_init {
                for (ki, k) in m.key_domains[0].iter().enumerate() {
                    let dname = m.cell_domain_name(&[ki], None);
                    inits.push(BoolExpr::BoolRef {
                        name: dname,
                        positive: init_keys.contains(k),
                        is_next: false,
                    });
                }
                continue;
            }
        }
        for kis in m.all_key_combos() {
            match &m.value {
                MapValueKind::Scalar(_, def) => {
                    push_field_default_init(m.cell_domain_name(&kis, None), def, &mut inits);
                }
                MapValueKind::Record(fields) => {
                    for (fi, pf) in fields.iter().enumerate() {
                        push_field_default_init(m.cell_domain_name(&kis, Some(fi)), &pf.default, &mut inits);
                    }
                }
            }
        }
    }
    for st in &structs {
        for (fi, pf) in st.fields.iter().enumerate() {
            push_field_default_init(st.field_domain_name(fi), &pf.default, &mut inits);
        }
    }
    for q in &queues {
        inits.push(BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::Var {
                name: format!("{}__len", q.name),
                is_next: false,
            },
            rhs: IntExpr::Const(0),
        });
        for k in 0..q.cap {
            inits.push(BoolExpr::EnumEq {
                var: format!("{}__slot_{k}", q.name),
                value: "none".to_string(),
                positive: true,
                is_next: false,
            });
        }
    }
    for b in &bags {
        inits.push(BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::Var {
                name: format!("{}__len", b.name),
                is_next: false,
            },
            rhs: IntExpr::Const(0),
        });
        for item in &b.items {
            inits.push(BoolExpr::IntCmp {
                op: "==".to_string(),
                lhs: IntExpr::Var {
                    name: format!("{}__cnt_{item}", b.name),
                    is_next: false,
                },
                rhs: IntExpr::Const(0),
            });
        }
    }
    for ir in &init_raw {
        let (e, _, _) = run_parse_expr_fn(
            &ir.rest,
            Some(ir.ln),
            ir.fn_opt.as_deref(),
            "init",
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        inits.push(e);
    }

    // Assumes (defaults first, then user assumes/rules)
    let mut assumes: Vec<BoolExpr> = Vec::new();
    for da in &schema.defaults_assumes {
        let exp = expand_alpha_template(da, &mut fresh_bv_counter, &existing_syms_bt)?;
        let (e, _, _) = run_parse_expr_fn(
            &exp,
            None,
            None,
            "default assume",
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        assumes.push(e);
    }
    for ar in &assume_raw {
        let (e, _, _) = run_parse_expr_fn(
            &ar.rest,
            Some(ar.ln),
            ar.fn_opt.as_deref(),
            "assume",
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        assumes.push(e);
    }

    // Helper: _parse_tr_params
    #[derive(Clone)]
    struct TrParamDef {
        var_name: String,
        source: BoundSource,
        keys: Vec<MapKey>,
        is_legacy_pool: bool,
    }
    let parse_tr_params = |hdr: &str, ln: usize, fn_opt: Option<&str>| -> Result<(String, Vec<TrParamDef>), DeclError> {
        let Some(lp) = hdr.find('(') else {
            let nm = hdr.trim();
            if !is_ident(nm) {
                return Err(spec_err(&format!("invalid transition/action name {nm:?}"), Some(ln), fn_opt));
            }
            if nm.contains("__") {
                return Err(spec_err(
                    &format!("transition/action name {nm:?} must not contain '__'"),
                    Some(ln),
                    fn_opt,
                ));
            }
            return Ok((nm.to_string(), Vec::new()));
        };
        if !hdr.ends_with(')') {
            return Err(spec_err(&format!("invalid parameterized header {hdr:?}"), Some(ln), fn_opt));
        }
        if !schema.features.pools && !schema.features.maps {
            return Err(spec_err(
                "parameterized transitions/actions require `pools` or `maps` feature to be enabled",
                Some(ln),
                fn_opt,
            ));
        }
        let nm = hdr[..lp].trim();
        let params_raw = hdr[lp + 1..hdr.len() - 1].trim();
        if !is_ident(nm) {
            return Err(spec_err(&format!("invalid transition/action name {nm:?}"), Some(ln), fn_opt));
        }
        if nm.contains("__") {
            return Err(spec_err(
                &format!("transition/action name {nm:?} must not contain '__'"),
                Some(ln),
                fn_opt,
            ));
        }
        if params_raw.is_empty() {
            return Err(spec_err(&format!("empty parameter list in `{nm}()`"), Some(ln), fn_opt));
        }
        let mut pdefs = Vec::new();
        let mut seen_pv = HashSet::new();
        for piece in params_raw.split(',') {
            let p_str = piece.trim();
            let toks: Vec<&str> = p_str.split_whitespace().collect();
            if toks.len() != 3 || !is_ident(toks[0]) || toks[1] != "in" || !is_ident(toks[2]) {
                return Err(spec_err(
                    &format!("invalid parameter {p_str:?} in `{nm}(...)`; expected `<var> in <pool|map|set>`"),
                    Some(ln),
                    fn_opt,
                ));
            }
            let (vname, pname) = (toks[0], toks[2]);
            if vname.contains("__") {
                return Err(spec_err(&format!("parameter {vname:?} must not contain '__'"), Some(ln), fn_opt));
            }
            if !seen_pv.insert(vname.to_string()) {
                return Err(spec_err(&format!("duplicate parameter {vname:?} in `{nm}`"), Some(ln), fn_opt));
            }
            let (source, keys, is_legacy_pool) = if let Some(pool) = pools_by_name.get(pname) {
                (BoundSource::Pool(pool.name.clone()), pool.keys.clone(), pool.is_legacy_numeric)
            } else if let Some(m) = maps_by_name.get(pname) {
                if m.arity() != 1 {
                    return Err(spec_err(
                        &format!(
                            "parameterized `{nm}`: cannot bind parameter over multi-key map/rel {pname:?} (arity {}); bind each single-key domain separately",
                            m.arity()
                        ),
                        Some(ln),
                        fn_opt,
                    ));
                }
                (BoundSource::Map(m.name.clone()), m.key_domains[0].clone(), false)
            } else {
                let cands = pools_by_name
                    .keys()
                    .chain(maps_by_name.keys())
                    .map(String::as_str);
                return Err(spec_err(
                    &format!(
                        "parameterized `{nm}`: unknown pool/map/set {pname:?}{}",
                        did_you_mean(pname, cands)
                    ),
                    Some(ln),
                    fn_opt,
                ));
            };
            if reserved_vars.contains(vname)
                || matches!(vname, "in" | "forall" | "exists" | "count" | "actor" | "none" | "has_role" | "state")
                || decl_idx_by_domain.contains_key(vname)
                || pools_by_name.contains_key(vname)
                || queues_by_name.contains_key(vname)
                || bags_by_name.contains_key(vname)
                || maps_by_name.contains_key(vname)
                || structs_by_name.contains_key(vname)
                || schema.expr_macros.contains_key(vname)
                || state_set.contains(vname)
                || role_set.contains(vname)
                || user_set.contains(vname)
                || rec_set.contains(vname)
            {
                return Err(spec_err(
                    &format!("parameter {vname:?} collides with a reserved keyword or declared symbol"),
                    Some(ln),
                    fn_opt,
                ));
            }
            pdefs.push(TrParamDef {
                var_name: vname.to_string(),
                source,
                keys,
                is_legacy_pool,
            });
        }
        Ok((nm.to_string(), pdefs))
    };

    // Helper: _expand_clause_bundle (effect macro expansion)
    fn expand_clause_bundle<'a>(
        who_label: &str,
        clauses: HashMap<String, String>,
        container_ops: Vec<(String, String)>,
        apply_calls: Vec<String>,
        bound_vars: &HashMap<String, BoundVar>,
        allow_actor: bool,
        ln: Option<usize>,
        fn_opt: Option<&str>,
        stack: &[String],
        schema: &DeclarativeSchema,
        parse_env: &ParseExprEnv<'a>,
        existing_syms_bt: &BTreeSet<String>,
        existing_syms_hs: &HashSet<String>,
        active_container_kws: &HashSet<String>,
        disabled_effect_macros: &HashSet<String>,
        used_effect_macros: &mut Vec<String>,
        used_expr_macros: &mut Vec<String>,
        fresh_bv_counter: &mut usize,
    ) -> Result<
        (
            HashMap<String, Vec<(String, HashMap<String, BoundVar>)>>,
            Vec<(String, String, HashMap<String, BoundVar>)>,
        ),
        DeclError,
    > {
        let mut grouped: HashMap<String, Vec<(String, HashMap<String, BoundVar>)>> = HashMap::new();
        for (k, v) in clauses {
            grouped.entry(k).or_default().push((v, bound_vars.clone()));
        }
        let mut all_cops: Vec<(String, String, HashMap<String, BoundVar>)> = container_ops
            .into_iter()
            .map(|(k, v)| (k, v, bound_vars.clone()))
            .collect();
        let apply_kw_surf = &schema.keywords["apply"];
        for ac in apply_calls {
            let Some((ename, raw_args)) = split_balanced_call(&ac) else {
                return Err(spec_err(
                    &format!("{who_label}: invalid `{apply_kw_surf}` call {ac:?}"),
                    ln,
                    fn_opt,
                ));
            };
            let Some(emacro) = schema.effect_macros.get(&ename) else {
                return Err(spec_err(
                    &format!(
                        "{who_label}: unknown effect macro {ename:?}{}",
                        did_you_mean(&ename, schema.effect_macros.keys().map(String::as_str))
                    ),
                    ln,
                    fn_opt,
                ));
            };
            if stack.contains(&ename) {
                let mut chain = stack.to_vec();
                chain.push(ename);
                return Err(spec_err(
                    &format!("{who_label}: cyclic `{apply_kw_surf}` reference: {}", chain.join(" -> ")),
                    ln,
                    fn_opt,
                ));
            }
            let subs = validate_macro_args(
                &ename,
                &emacro.params,
                &emacro.distinct_params,
                &raw_args,
                parse_env,
                bound_vars,
                true,
                &mut |e_s, w_s| {
                    let res = parse_expr(
                        e_s,
                        ln,
                        fn_opt,
                        w_s,
                        parse_env,
                        true,
                        allow_actor,
                        bound_vars,
                        fresh_bv_counter,
                        existing_syms_hs,
                    )?;
                    for em in res.used_expr_macros {
                        if !used_expr_macros.contains(&em) {
                            used_expr_macros.push(em);
                        }
                    }
                    Ok(())
                },
                ln,
                fn_opt,
            )
            .map_err(|e| e.decl)?;

            if !used_effect_macros.contains(&ename) {
                used_effect_macros.push(ename.clone());
            }
            if disabled_effect_macros.contains(&ename) {
                continue;
            }

            let mut callee_bvs = HashMap::new();
            let mut final_subs = subs;
            if !bound_vars.is_empty() && !final_subs.is_empty() {
                let mut non_bv_lhs: HashSet<String> = parse_env.decl_idx_by_domain.keys().cloned().collect();
                non_bv_lhs.insert("state".to_string());
                non_bv_lhs.insert("actor".to_string());
                for r in parse_env.records {
                    non_bv_lhs.insert(r.clone());
                }
                let mut bv_rename = HashMap::new();
                let mut bv_keys: Vec<String> = bound_vars.keys().cloned().collect();
                bv_keys.sort();
                for bv in bv_keys {
                    let cbv = loop {
                        let cand = format!("_cbv{}", *fresh_bv_counter);
                        *fresh_bv_counter += 1;
                        if !existing_syms_hs.contains(&cand) && !bound_vars.contains_key(&cand) {
                            break cand;
                        }
                    };
                    callee_bvs.insert(cbv.clone(), bound_vars[&bv].clone());
                    bv_rename.insert(bv, cbv);
                }
                let mut renamed = HashMap::new();
                for (pk, pv) in final_subs {
                    renamed.insert(
                        pk,
                        rename_caller_bound_vars_in_arg(&pv, &bv_rename, &non_bv_lhs, ln, fn_opt)?,
                    );
                }
                final_subs = renamed;
            }

            let mut nxt_stack = stack.to_vec();
            nxt_stack.push(ename);
            for cl_tmpl in &emacro.clauses {
                let alpha_cl = expand_alpha_template(cl_tmpl, fresh_bv_counter, existing_syms_bt)?;
                let cl_exp = substitute_placeholders(&alpha_cl, &final_subs);
                let sub_parsed = parse_transition_clauses(
                    &cl_exp,
                    ln,
                    fn_opt,
                    active_container_kws,
                    Some(&schema.keywords["havoc"]),
                    Some(&schema.keywords["apply"]),
                )?;
                let (sub_grouped, sub_cops) = expand_clause_bundle(
                    who_label,
                    sub_parsed.clauses,
                    sub_parsed.container_ops,
                    sub_parsed.apply_calls,
                    &callee_bvs,
                    allow_actor,
                    ln,
                    fn_opt,
                    &nxt_stack,
                    schema,
                    parse_env,
                    existing_syms_bt,
                    existing_syms_hs,
                    active_container_kws,
                    disabled_effect_macros,
                    used_effect_macros,
                    used_expr_macros,
                    fresh_bv_counter,
                )?;
                for (sk, sv_list) in sub_grouped {
                    grouped.entry(sk).or_default().extend(sv_list);
                }
                all_cops.extend(sub_cops);
            }
        }
        Ok((grouped, all_cops))
    }

    // Helper: _compile_clauses
    struct CompiledClauses {
        guard_parts: Vec<BoolExpr>,
        eff_parts: Vec<BoolExpr>,
        mod_xry: HashSet<String>,
        sym_writes: Vec<SymWriteTarget>,
        rec_slots: Vec<String>,
    }

    fn domain_to_xry_map(decls: &[VarDecl]) -> HashMap<String, String> {
        decls
            .iter()
            .map(|d| (d.domain_name.clone(), d.xry_name.clone()))
            .collect()
    }

    #[allow(clippy::too_many_arguments)]
    fn compile_clauses_fn(
        who_label: &str,
        body: &str,
        bound_vars: &HashMap<String, BoundVar>,
        allow_records: bool,
        allow_actor: bool,
        pre_mod_xry: &[&str],
        ln: usize,
        fn_opt: Option<&str>,
        schema: &DeclarativeSchema,
        parse_env: &ParseExprEnv<'_>,
        existing_syms_bt: &BTreeSet<String>,
        existing_syms_hs: &HashSet<String>,
        active_container_kws: &HashSet<String>,
        disabled_effect_macros: &HashSet<String>,
        used_effect_macros: &mut Vec<String>,
        used_expr_macros: &mut Vec<String>,
        fresh_bv_counter: &mut usize,
    ) -> Result<CompiledClauses, DeclError> {
        let decls = parse_env.decls;
        let decl_idx_by_domain = parse_env.decl_idx_by_domain;
        let rec_set = parse_env.records;
        let pools_by_name = parse_env.pools;
        let queues_by_name = parse_env.queues;
        let bags_by_name = parse_env.bags;
        let maps_by_name = parse_env.maps;
        let structs_by_name = parse_env.structs;
        let mut guard_parts = Vec::new();
        let mut eff_parts = Vec::new();
        let mut mod_xry: HashSet<String> = pre_mod_xry.iter().map(|s| (*s).to_string()).collect();
        let mut concrete_modified_cells: Vec<String> = Vec::new();
        for &pm in pre_mod_xry {
            if let Some(d) = decls.iter().find(|d| d.xry_name == pm) {
                concrete_modified_cells.push(d.domain_name.clone());
            }
        }
        let mut sym_write_records: Vec<SymWriteRecord> = Vec::new();
        let planner = DefaultSymWritePlanner;
        let parsed = parse_transition_clauses(
            body,
            Some(ln),
            fn_opt,
            active_container_kws,
            Some(&schema.keywords["havoc"]),
            Some(&schema.keywords["apply"]),
        )?;
        let (grouped, all_cops) = expand_clause_bundle(
            who_label,
            parsed.clauses,
            parsed.container_ops,
            parsed.apply_calls,
            bound_vars,
            allow_actor,
            Some(ln),
            fn_opt,
            &[],
            schema,
            parse_env,
            existing_syms_bt,
            existing_syms_hs,
            active_container_kws,
            disabled_effect_macros,
            used_effect_macros,
            used_expr_macros,
            fresh_bv_counter,
        )?;

        let parse_target_list = |txt: &str, what: &str, bvs: &HashMap<String, BoundVar>| -> Result<Vec<ResolvedTargetRef>, DeclError> {
            let raw_items = split_target_refs(txt).map_err(|e| spec_err(&e.message, Some(ln), fn_opt))?;
            let mut out = Vec::with_capacity(raw_items.len());
            for tok in raw_items {
                out.push(resolve_sym_target_ref(
                    &tok,
                    what,
                    parse_env,
                    bvs,
                    Some(ln),
                    fn_opt,
                )?);
            }
            Ok(out)
        };

        if let Some(whens) = grouped.get("when") {
            for (wv, w_bvs) in whens {
                let (w_ast, _, _) = run_parse_expr_fn(
                    wv,
                    Some(ln),
                    fn_opt,
                    &format!("{who_label} when"),
                    false,
                    allow_actor,
                    w_bvs,
                    fresh_bv_counter,
                    parse_env,
                    existing_syms_hs,
                    used_expr_macros,
                )?;
                guard_parts.push(w_ast);
            }
        }

        let mut set_bools: HashSet<String> = HashSet::new();
        if let Some(sets) = grouped.get("set") {
            for (sv, s_bvs) in sets {
                for t in parse_target_list(sv, "set", s_bvs)? {
                    match t {
                        ResolvedTargetRef::Concrete(dn) => {
                            set_bools.insert(dn);
                        }
                        ResolvedTargetRef::Sym(lookup) => {
                            let first_decl = &decls[decl_idx_by_domain[&lookup.cells[0]]];
                            if !matches!(first_decl.kind, VarKind::Flag | VarKind::Var) {
                                return Err(spec_err(
                                    &format!("{who_label}: unknown boolean {:?}", lookup.display),
                                    Some(ln),
                                    fn_opt,
                                ));
                            }
                            let compiled = planner.compile_structured_clause(
                                SymWriteClauseKind::Set,
                                lookup,
                                None,
                            )?;
                            guard_parts.extend(compiled.guard_parts);
                            eff_parts.extend(compiled.eff_parts);
                            sym_write_records.push(SymWriteRecord {
                                target: compiled.target,
                                origin: SymWriteOrigin::StructuredClause,
                            });
                        }
                    }
                }
            }
        }
        let mut clr_bools: HashSet<String> = HashSet::new();
        if let Some(clrs) = grouped.get("clear") {
            for (cv, c_bvs) in clrs {
                for t in parse_target_list(cv, "clear", c_bvs)? {
                    match t {
                        ResolvedTargetRef::Concrete(dn) => {
                            clr_bools.insert(dn);
                        }
                        ResolvedTargetRef::Sym(lookup) => {
                            let first_decl = &decls[decl_idx_by_domain[&lookup.cells[0]]];
                            if !matches!(first_decl.kind, VarKind::Flag | VarKind::Var) {
                                return Err(spec_err(
                                    &format!("{who_label}: unknown boolean {:?}", lookup.display),
                                    Some(ln),
                                    fn_opt,
                                ));
                            }
                            let compiled = planner.compile_structured_clause(
                                SymWriteClauseKind::Clear,
                                lookup,
                                None,
                            )?;
                            guard_parts.extend(compiled.guard_parts);
                            eff_parts.extend(compiled.eff_parts);
                            sym_write_records.push(SymWriteRecord {
                                target: compiled.target,
                                origin: SymWriteOrigin::StructuredClause,
                            });
                        }
                    }
                }
            }
        }
        let display_for_domain = |dname: &str| -> String {
            decl_idx_by_domain
                .get(dname)
                .map(|&i| decls[i].display_name.as_deref().unwrap_or(decls[i].domain_name.as_str()))
                .unwrap_or(dname)
                .to_string()
        };
        let display_for_xry = |xn: &str| -> String {
            decls
                .iter()
                .find(|d| d.xry_name == xn)
                .map(|d| d.display_name.as_deref().unwrap_or(d.domain_name.as_str()))
                .unwrap_or(xn)
                .to_string()
        };

        let mut overlap_b: Vec<String> = set_bools
            .intersection(&clr_bools)
            .map(|s| display_for_domain(s))
            .collect();
        overlap_b.sort_unstable();
        if !overlap_b.is_empty() {
            return Err(spec_err(
                &format!("{who_label} both sets and clears {}", overlap_b.join(", ")),
                Some(ln),
                fn_opt,
            ));
        }
        let mut union_b: Vec<String> = set_bools.union(&clr_bools).cloned().collect();
        union_b.sort();
        for bname in union_b {
            let Some(&didx) = decl_idx_by_domain.get(&bname) else {
                return Err(spec_err(&format!("{who_label}: unknown boolean {bname:?}"), Some(ln), fn_opt));
            };
            let bd = &decls[didx];
            if !matches!(bd.kind, VarKind::Flag | VarKind::Var) {
                let bdisp = bd.display_name.as_deref().unwrap_or(&bname);
                return Err(spec_err(&format!("{who_label}: unknown boolean {bdisp:?}"), Some(ln), fn_opt));
            }
            mod_xry.insert(bd.xry_name.clone());
            concrete_modified_cells.push(bname.clone());
            eff_parts.push(BoolExpr::BoolRef {
                name: bname.clone(),
                positive: set_bools.contains(&bname),
                is_next: true,
            });
        }

        let mut inc_ints = Vec::new();
        if let Some(incs) = grouped.get("inc") {
            for (iv, i_bvs) in incs { inc_ints.extend(parse_target_list(iv, "inc", i_bvs)?); }
        }
        let mut dec_ints = Vec::new();
        if let Some(decs) = grouped.get("dec") {
            for (dv, d_bvs) in decs { dec_ints.extend(parse_target_list(dv, "dec", d_bvs)?); }
        }
        let mut rst_ints = Vec::new();
        if let Some(rsts) = grouped.get("reset") {
            for (rv, r_bvs) in rsts { rst_ints.extend(parse_target_list(rv, "reset", r_bvs)?); }
        }
        let mut seen_int_ops = HashSet::new();
        for (kind_op, clause_kind, lst) in [
            ("inc", SymWriteClauseKind::Inc, inc_ints),
            ("dec", SymWriteClauseKind::Dec, dec_ints),
            ("reset", SymWriteClauseKind::Reset, rst_ints),
        ] {
            for target_ref in lst {
                let iname = match target_ref {
                    ResolvedTargetRef::Concrete(dn) => dn,
                    ResolvedTargetRef::Sym(lookup) => {
                        let id_decl = &decls[decl_idx_by_domain[&lookup.cells[0]]];
                        if !matches!(id_decl.kind, VarKind::Counter | VarKind::Int) {
                            return Err(spec_err(
                                &format!("{who_label}: unknown counter/int {:?}", lookup.display),
                                Some(ln),
                                fn_opt,
                            ));
                        }
                        let VarValues::Ints(ref vals) = id_decl.values else {
                            unreachable!()
                        };
                        let bounds = (*vals.first().unwrap(), *vals.last().unwrap());
                        let compiled = planner.compile_structured_clause(
                            clause_kind,
                            lookup,
                            Some(bounds),
                        )?;
                        guard_parts.extend(compiled.guard_parts);
                        eff_parts.extend(compiled.eff_parts);
                        sym_write_records.push(SymWriteRecord {
                            target: compiled.target,
                            origin: SymWriteOrigin::StructuredClause,
                        });
                        continue;
                    }
                };
                if !seen_int_ops.insert(iname.clone()) {
                    let idisp = display_for_domain(&iname);
                    return Err(spec_err(
                        &format!("{who_label} modifies counter/int {idisp:?} multiple times"),
                        Some(ln),
                        fn_opt,
                    ));
                }
                let Some(&didx) = decl_idx_by_domain.get(&iname) else {
                    return Err(spec_err(&format!("{who_label}: unknown counter/int {iname:?}"), Some(ln), fn_opt));
                };
                let id_decl = &decls[didx];
                if !matches!(id_decl.kind, VarKind::Counter | VarKind::Int) {
                    let idisp = id_decl.display_name.as_deref().unwrap_or(&iname);
                    return Err(spec_err(&format!("{who_label}: unknown counter/int {idisp:?}"), Some(ln), fn_opt));
                }
                let VarValues::Ints(ref vals) = id_decl.values else { unreachable!() };
                let (lo, hi) = (*vals.first().unwrap(), *vals.last().unwrap());
                mod_xry.insert(id_decl.xry_name.clone());
                concrete_modified_cells.push(iname.clone());
                match kind_op {
                    "inc" => {
                        guard_parts.push(BoolExpr::IntCmp {
                            op: "<".to_string(),
                            lhs: IntExpr::Var { name: iname.clone(), is_next: false },
                            rhs: IntExpr::Const(hi),
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: iname.clone(), is_next: true },
                            rhs: IntExpr::Bin {
                                op: '+',
                                lhs: Box::new(IntExpr::Var { name: iname, is_next: false }),
                                rhs: Box::new(IntExpr::Const(1)),
                            },
                        });
                    }
                    "dec" => {
                        guard_parts.push(BoolExpr::IntCmp {
                            op: ">".to_string(),
                            lhs: IntExpr::Var { name: iname.clone(), is_next: false },
                            rhs: IntExpr::Const(lo),
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: iname.clone(), is_next: true },
                            rhs: IntExpr::Bin {
                                op: '-',
                                lhs: Box::new(IntExpr::Var { name: iname, is_next: false }),
                                rhs: Box::new(IntExpr::Const(1)),
                            },
                        });
                    }
                    _ => {
                        let rval = if lo <= 0 && 0 <= hi { 0 } else { lo };
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: iname, is_next: true },
                            rhs: IntExpr::Const(rval),
                        });
                    }
                }
            }
        }

        let mut rec_slots = Vec::new();
        if let Some(recs) = grouped.get("record") {
            for (rv, _) in recs {
                for sname in parse_ident_list(rv, "record", Some(ln), fn_opt)? {
                    if !rec_slots.contains(&sname) { rec_slots.push(sname); }
                }
            }
        }
        let mut clr_rec_slots = Vec::new();
        if let Some(crecs) = grouped.get("clear_record") {
            for (rv, _) in crecs {
                for sname in parse_ident_list(rv, "clear_record", Some(ln), fn_opt)? {
                    if !clr_rec_slots.contains(&sname) { clr_rec_slots.push(sname); }
                }
            }
        }
        if (!rec_slots.is_empty() || !clr_rec_slots.is_empty()) && !allow_records {
            return Err(spec_err(
                &format!("`record`/`clear_record` require at least one `{}`", schema.keywords["user"]),
                Some(ln),
                fn_opt,
            ));
        }
        let mut overlap_r: Vec<&str> = rec_slots
            .iter()
            .filter(|s| clr_rec_slots.contains(s))
            .map(String::as_str)
            .collect();
        overlap_r.sort_unstable();
        if !overlap_r.is_empty() {
            return Err(spec_err(
                &format!("{who_label} both records and clears {}", overlap_r.join(", ")),
                Some(ln),
                fn_opt,
            ));
        }
        for sname in rec_slots.iter().chain(clr_rec_slots.iter()) {
            if !rec_set.contains(sname) {
                return Err(spec_err(&format!("{who_label}: unknown record slot {sname:?}"), Some(ln), fn_opt));
            }
            mod_xry.insert(decls[decl_idx_by_domain[sname]].xry_name.clone());
            concrete_modified_cells.push(sname.clone());
        }
        for sname in clr_rec_slots {
            eff_parts.push(BoolExpr::RecEqUser {
                slot: sname,
                user: "none".to_string(),
                positive: true,
                is_next: true,
            });
        }

        // Container ops (queue, bag, and set insert/remove)
        let mut seen_containers = HashSet::new();
        let mut seen_set_cells: HashSet<String> = HashSet::new();
        for (kw, val, cop_bvs) in all_cops {
            let val_norm = val.replace(',', " ");
            let toks: Vec<&str> = val_norm.split_whitespace().collect();
            if toks.is_empty() {
                return Err(spec_err(&format!("{who_label}: `{kw}` requires a container name"), Some(ln), fn_opt));
            }
            let cname = toks[0];
            if kw == "insert" || kw == "remove" {
                let Some(m) = maps_by_name.get(cname).filter(|m| m.is_set) else {
                    let cands = maps_by_name.values().filter(|m| m.is_set).map(|m| m.name.as_str());
                    return Err(spec_err(
                        &format!("{who_label}: `{kw}` target {cname:?} is not a declared `set`{}", did_you_mean(cname, cands)),
                        Some(ln),
                        fn_opt,
                    ));
                };
                if toks.len() != 2 {
                    return Err(spec_err(
                        &format!("{who_label}: `{kw} {cname} <key>` expects exactly 1 key"),
                        Some(ln),
                        fn_opt,
                    ));
                }
                let resolved_key = resolve_sym_set_key(
                    cname,
                    m,
                    toks[1],
                    &format!("{who_label}: `{kw}`"),
                    parse_env,
                    &cop_bvs,
                    Some(ln),
                    fn_opt,
                )?;
                match resolved_key {
                    ResolvedTargetRef::Concrete(cell_dn) => {
                        if !seen_set_cells.insert(cell_dn.clone())
                            || set_bools.contains(&cell_dn)
                            || clr_bools.contains(&cell_dn)
                        {
                            return Err(spec_err(
                                &format!(
                                    "{who_label} modifies set element `{}[{}]` multiple times",
                                    cname, toks[1]
                                ),
                                Some(ln),
                                fn_opt,
                            ));
                        }
                        let didx = decl_idx_by_domain[&cell_dn];
                        mod_xry.insert(decls[didx].xry_name.clone());
                        concrete_modified_cells.push(cell_dn.clone());
                        eff_parts.push(BoolExpr::BoolRef {
                            name: cell_dn,
                            positive: kw == "insert",
                            is_next: true,
                        });
                    }
                    ResolvedTargetRef::Sym(lookup) => {
                        let ckind = if kw == "insert" {
                            SymWriteClauseKind::Insert
                        } else {
                            SymWriteClauseKind::Remove
                        };
                        let compiled = planner.compile_structured_clause(ckind, lookup, None)?;
                        guard_parts.extend(compiled.guard_parts);
                        eff_parts.extend(compiled.eff_parts);
                        sym_write_records.push(SymWriteRecord {
                            target: compiled.target,
                            origin: SymWriteOrigin::StructuredClause,
                        });
                    }
                }
                continue;
            }
            if !seen_containers.insert(cname.to_string()) {
                return Err(spec_err(
                    &format!("{who_label} modifies container {cname:?} multiple times"),
                    Some(ln),
                    fn_opt,
                ));
            }
            if let Some(q) = queues_by_name.get(cname) {
                let mark_q = |mod_x: &mut HashSet<String>, conc: &mut Vec<String>| {
                    let qlen = format!("{cname}__len");
                    mod_x.insert(decls[decl_idx_by_domain[&qlen]].xry_name.clone());
                    conc.push(qlen);
                    for k in 0..q.cap {
                        let slot = format!("{cname}__slot_{k}");
                        mod_x.insert(decls[decl_idx_by_domain[&slot]].xry_name.clone());
                        conc.push(slot);
                    }
                };
                if kw == "enqueue" {
                    if toks.len() != 2 {
                        return Err(spec_err(&format!("{who_label}: `enqueue {cname} <item>` expects exactly 1 item"), Some(ln), fn_opt));
                    }
                    let item = toks[1];
                    if !q.items.iter().any(|x| x == item) {
                        return Err(spec_err(
                            &format!("{who_label}: unknown item {item:?} for queue {cname:?}{}", did_you_mean(item, q.items.iter().map(String::as_str))),
                            Some(ln),
                            fn_opt,
                        ));
                    }
                    mark_q(&mut mod_xry, &mut concrete_modified_cells);
                    let qlen = format!("{cname}__len");
                    guard_parts.push(BoolExpr::IntCmp {
                        op: "<".to_string(),
                        lhs: IntExpr::Var { name: qlen.clone(), is_next: false },
                        rhs: IntExpr::Const(q.cap as i64),
                    });
                    eff_parts.push(BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::Var { name: qlen.clone(), is_next: true },
                        rhs: IntExpr::Bin {
                            op: '+',
                            lhs: Box::new(IntExpr::Var { name: qlen.clone(), is_next: false }),
                            rhs: Box::new(IntExpr::Const(1)),
                        },
                    });
                    for k in 0..q.cap {
                        let sd = format!("{cname}__slot_{k}");
                        eff_parts.push(BoolExpr::Imp(
                            Box::new(BoolExpr::IntCmp {
                                op: "==".to_string(),
                                lhs: IntExpr::Var { name: qlen.clone(), is_next: false },
                                rhs: IntExpr::Const(k as i64),
                            }),
                            Box::new(BoolExpr::EnumEq {
                                var: sd.clone(),
                                value: item.to_string(),
                                positive: true,
                                is_next: true,
                            }),
                        ));
                        eff_parts.push(BoolExpr::Imp(
                            Box::new(BoolExpr::IntCmp {
                                op: "!=".to_string(),
                                lhs: IntExpr::Var { name: qlen.clone(), is_next: false },
                                rhs: IntExpr::Const(k as i64),
                            }),
                            Box::new(BoolExpr::Unchanged(vec![sd])),
                        ));
                    }
                } else if kw == "dequeue" {
                    let qitem = match toks.len() {
                        1 => None,
                        2 => {
                            let item = toks[1];
                            if !q.items.iter().any(|x| x == item) {
                                return Err(spec_err(
                                    &format!("{who_label}: unknown item {item:?} for queue {cname:?}{}", did_you_mean(item, q.items.iter().map(String::as_str))),
                                    Some(ln),
                                    fn_opt,
                                ));
                            }
                            Some(item)
                        }
                        _ => return Err(spec_err(&format!("{who_label}: `dequeue {cname} [<item>]` takes at most 1 item"), Some(ln), fn_opt)),
                    };
                    mark_q(&mut mod_xry, &mut concrete_modified_cells);
                    let qlen = format!("{cname}__len");
                    guard_parts.push(BoolExpr::IntCmp {
                        op: ">".to_string(),
                        lhs: IntExpr::Var { name: qlen.clone(), is_next: false },
                        rhs: IntExpr::Const(0),
                    });
                    if let Some(it) = qitem {
                        guard_parts.push(BoolExpr::EnumEq {
                            var: format!("{cname}__slot_0"),
                            value: it.to_string(),
                            positive: true,
                            is_next: false,
                        });
                    }
                    eff_parts.push(BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::Var { name: qlen.clone(), is_next: true },
                        rhs: IntExpr::Bin {
                            op: '-',
                            lhs: Box::new(IntExpr::Var { name: qlen, is_next: false }),
                            rhs: Box::new(IntExpr::Const(1)),
                        },
                    });
                    for k in 0..(q.cap - 1) {
                        eff_parts.push(BoolExpr::EnumEqEnum {
                            var1: format!("{cname}__slot_{k}"),
                            var2: format!("{cname}__slot_{}", k + 1),
                            positive: true,
                            is_next1: true,
                            is_next2: false,
                        });
                    }
                    eff_parts.push(BoolExpr::EnumEq {
                        var: format!("{cname}__slot_{}", q.cap - 1),
                        value: "none".to_string(),
                        positive: true,
                        is_next: true,
                    });
                } else {
                    return Err(spec_err(&format!("{who_label}: `{kw}` is only supported on bags, not queue {cname:?}"), Some(ln), fn_opt));
                }
            } else if let Some(b) = bags_by_name.get(cname) {
                if toks.len() != 2 {
                    if kw == "dequeue" && toks.len() == 1 {
                        return Err(spec_err(&format!("{who_label}: bag needs `dequeue {cname} <item>`"), Some(ln), fn_opt));
                    }
                    return Err(spec_err(&format!("{who_label}: `{kw} {cname} <item>` expects exactly 1 item"), Some(ln), fn_opt));
                }
                let item = toks[1];
                if !b.items.iter().any(|x| x == item) {
                    return Err(spec_err(
                        &format!("{who_label}: unknown item {item:?} for bag {cname:?}{}", did_you_mean(item, b.items.iter().map(String::as_str))),
                        Some(ln),
                        fn_opt,
                    ));
                }
                let blen = format!("{cname}__len");
                let bcnt = format!("{cname}__cnt_{item}");
                mod_xry.insert(decls[decl_idx_by_domain[&blen]].xry_name.clone());
                mod_xry.insert(decls[decl_idx_by_domain[&bcnt]].xry_name.clone());
                concrete_modified_cells.push(blen.clone());
                concrete_modified_cells.push(bcnt.clone());
                match kw.as_str() {
                    "enqueue" => {
                        guard_parts.push(BoolExpr::IntCmp {
                            op: "<".to_string(),
                            lhs: IntExpr::Var { name: blen.clone(), is_next: false },
                            rhs: IntExpr::Const(b.cap as i64),
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: blen.clone(), is_next: true },
                            rhs: IntExpr::Bin { op: '+', lhs: Box::new(IntExpr::Var { name: blen, is_next: false }), rhs: Box::new(IntExpr::Const(1)) },
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: bcnt.clone(), is_next: true },
                            rhs: IntExpr::Bin { op: '+', lhs: Box::new(IntExpr::Var { name: bcnt, is_next: false }), rhs: Box::new(IntExpr::Const(1)) },
                        });
                    }
                    "dequeue" | "drop" => {
                        guard_parts.push(BoolExpr::IntCmp {
                            op: ">".to_string(),
                            lhs: IntExpr::Var { name: bcnt.clone(), is_next: false },
                            rhs: IntExpr::Const(0),
                        });
                        guard_parts.push(BoolExpr::IntCmp {
                            op: ">".to_string(),
                            lhs: IntExpr::Var { name: blen.clone(), is_next: false },
                            rhs: IntExpr::Const(0),
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: blen.clone(), is_next: true },
                            rhs: IntExpr::Bin { op: '-', lhs: Box::new(IntExpr::Var { name: blen, is_next: false }), rhs: Box::new(IntExpr::Const(1)) },
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: bcnt.clone(), is_next: true },
                            rhs: IntExpr::Bin { op: '-', lhs: Box::new(IntExpr::Var { name: bcnt, is_next: false }), rhs: Box::new(IntExpr::Const(1)) },
                        });
                    }
                    "duplicate" => {
                        guard_parts.push(BoolExpr::IntCmp {
                            op: ">".to_string(),
                            lhs: IntExpr::Var { name: bcnt.clone(), is_next: false },
                            rhs: IntExpr::Const(0),
                        });
                        guard_parts.push(BoolExpr::IntCmp {
                            op: "<".to_string(),
                            lhs: IntExpr::Var { name: blen.clone(), is_next: false },
                            rhs: IntExpr::Const(b.cap as i64),
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: blen.clone(), is_next: true },
                            rhs: IntExpr::Bin { op: '+', lhs: Box::new(IntExpr::Var { name: blen, is_next: false }), rhs: Box::new(IntExpr::Const(1)) },
                        });
                        eff_parts.push(BoolExpr::IntCmp {
                            op: "==".to_string(),
                            lhs: IntExpr::Var { name: bcnt.clone(), is_next: true },
                            rhs: IntExpr::Bin { op: '+', lhs: Box::new(IntExpr::Var { name: bcnt, is_next: false }), rhs: Box::new(IntExpr::Const(1)) },
                        });
                    }
                    _ => unreachable!(),
                }
            } else {
                let mut cands: Vec<&str> = queues_by_name.keys().chain(bags_by_name.keys()).map(String::as_str).collect();
                cands.sort_unstable();
                return Err(spec_err(
                    &format!("{who_label}: unknown queue/bag {cname:?}{}", did_you_mean(cname, cands)),
                    Some(ln),
                    fn_opt,
                ));
            }
        }

        let structured_mod_xry = mod_xry.clone();
        let mut seen_do_xry: HashSet<String> = HashSet::new();
        let mut seen_do_containers: HashSet<String> = HashSet::new();
        if let Some(dos) = grouped.get("do") {
            for (dv, d_bvs) in dos {
                let do_res = run_parse_expr_res_fn(
                    dv,
                    Some(ln),
                    fn_opt,
                    &format!("{who_label} do"),
                    true,
                    false,
                    d_bvs,
                    fresh_bv_counter,
                    parse_env,
                    existing_syms_hs,
                    used_expr_macros,
                )?;
                let do_expr = do_res.expr;
                let do_mods = do_res.modified_xry;
                let do_nc = do_res.next_containers;
                let mut overlap_do_s: Vec<String> = do_mods
                    .intersection(&structured_mod_xry)
                    .map(|xn| display_for_xry(xn))
                    .collect();
                overlap_do_s.sort_unstable();
                if !overlap_do_s.is_empty() {
                    return Err(spec_err(
                        &format!("{who_label}: `do` updates variable(s) already updated by structured clauses: {overlap_do_s:?}"),
                        Some(ln),
                        fn_opt,
                    ));
                }
                let overlap_dc: Vec<&str> = do_nc.intersection(&seen_containers).map(String::as_str).collect();
                if !overlap_dc.is_empty() {
                    return Err(spec_err(
                        &format!("{who_label} modifies container {:?} in both container clause and `do`", overlap_dc[0]),
                        Some(ln),
                        fn_opt,
                    ));
                }
                if !do_mods.is_disjoint(&seen_do_xry) || !do_nc.is_disjoint(&seen_do_containers) {
                    return Err(spec_err(
                        &format!("{who_label}: multiple `do` clauses modify overlapping variables"),
                        Some(ln),
                        fn_opt,
                    ));
                }
                seen_do_xry.extend(do_mods.iter().cloned());
                seen_do_containers.extend(do_nc);
                mod_xry.extend(do_mods);
                concrete_modified_cells.extend(do_res.concrete_modified_cells);
                for target in do_res.sym_writes {
                    sym_write_records.push(SymWriteRecord {
                        target,
                        origin: SymWriteOrigin::DoOrArrowExpr,
                    });
                }
                eff_parts.push(do_expr);
            }
        }

        let explicit_mod_xry = mod_xry.clone();
        let havoc_surf = &schema.keywords["havoc"];
        if let Some(havs) = grouped.get("havoc") {
            for (hv, h_bvs) in havs {
                for href in parse_target_list(hv, havoc_surf, h_bvs)? {
                    let hname = match href {
                        ResolvedTargetRef::Concrete(dn) => dn,
                        ResolvedTargetRef::Sym(lookup) => {
                            let hd = &decls[decl_idx_by_domain[&lookup.cells[0]]];
                            if hd.is_container_internal
                                || !matches!(
                                    hd.kind,
                                    VarKind::Flag
                                        | VarKind::Var
                                        | VarKind::Counter
                                        | VarKind::Int
                                        | VarKind::Enum
                                        | VarKind::Record
                                )
                            {
                                return Err(spec_err(
                                    &format!(
                                        "{who_label}: {:?} is not a mutable state variable for `{havoc_surf}`",
                                        lookup.display
                                    ),
                                    Some(ln),
                                    fn_opt,
                                ));
                            }
                            let compiled = planner.compile_structured_clause(
                                SymWriteClauseKind::Havoc,
                                lookup,
                                None,
                            )?;
                            sym_write_records.push(SymWriteRecord {
                                target: compiled.target,
                                origin: SymWriteOrigin::HavocClause,
                            });
                            continue;
                        }
                    };
                    if queues_by_name.contains_key(&hname)
                        || bags_by_name.contains_key(&hname)
                        || pools_by_name.contains_key(&hname)
                        || maps_by_name.contains_key(&hname)
                        || structs_by_name.contains_key(&hname)
                    {
                        return Err(spec_err(
                            &format!("{who_label}: `{havoc_surf}` cannot target container/pool/map/struct {hname:?}; list a specific cell or field"),
                            Some(ln),
                            fn_opt,
                        ));
                    }
                    let Some(&didx) = decl_idx_by_domain.get(&hname) else {
                        let mut cands: Vec<&str> = decls
                            .iter()
                            .filter(|d| !d.is_internal && matches!(d.kind, VarKind::Flag | VarKind::Var | VarKind::Counter | VarKind::Int | VarKind::Enum | VarKind::Record))
                            .map(|d| d.domain_name.as_str())
                            .collect();
                        cands.sort_unstable();
                        return Err(spec_err(
                            &format!("{who_label}: unknown `{havoc_surf}` target {hname:?}{}", did_you_mean(&hname, cands)),
                            Some(ln),
                            fn_opt,
                        ));
                    };
                    let hd = &decls[didx];
                    let hdisp = hd.display_name.as_deref().unwrap_or(&hname);
                    if hd.is_container_internal || !matches!(hd.kind, VarKind::Flag | VarKind::Var | VarKind::Counter | VarKind::Int | VarKind::Enum | VarKind::Record) {
                        return Err(spec_err(
                            &format!("{who_label}: {hdisp:?} is not a mutable state variable for `{havoc_surf}`"),
                            Some(ln),
                            fn_opt,
                        ));
                    }
                    if explicit_mod_xry.contains(&hd.xry_name) {
                        return Err(spec_err(
                            &format!("{who_label}: variable {hdisp:?} cannot be both explicitly updated and in `{havoc_surf}`"),
                            Some(ln),
                            fn_opt,
                        ));
                    }
                    mod_xry.insert(hd.xry_name.clone());
                    concrete_modified_cells.push(hname);
                }
            }
        }

        let sym_writes = if sym_write_records.is_empty() {
            Vec::new()
        } else {
            let plan = planner.validate_and_plan(&SymWriteValidationInput {
                action_label: who_label.to_string(),
                concrete_modified_cells,
                writes: sym_write_records,
                domain_to_xry: domain_to_xry_map(decls),
            })?;
            mod_xry.extend(plan.extra_modified_xry);
            plan.sym_writes
        };

        Ok(CompiledClauses {
            guard_parts,
            eff_parts,
            mod_xry,
            sym_writes,
            rec_slots,
        })
    }

    // Build transitions + parameterized instances
    struct ParsedTrEntry {
        tname: String,
        inst_name: String,
        inst_label: String,
        tr_roles: Vec<String>,
        raw_guard: BoolExpr,
        eff_parts: Vec<BoolExpr>,
        mod_xry: HashSet<String>,
        sym_writes: Vec<SymWriteTarget>,
        rec_slots: Vec<String>,
    }
    struct ParsedArrowAct {
        inst_name: String,
        inst_label: String,
        guard: BoolExpr,
        effect: BoolExpr,
        mod_xry: HashSet<String>,
        sym_writes: Vec<SymWriteTarget>,
    }

    let mut parsed_tr_entries: Vec<ParsedTrEntry> = Vec::new();
    let mut parsed_arrow_actions: Vec<ParsedArrowAct> = Vec::new();
    let mut seen_tr_names: HashSet<String> = HashSet::new();
    let mut param_tr_instances: HashMap<String, Vec<(String, String)>> = HashMap::new();
    let mut planned_actions: usize = 0;

    for tr in &tr_raw {
        let Some((hdr_r, rest_r)) = tr.rest.split_once(':') else {
            return Err(spec_err(
                &format!("`{}` requires `<name>: <src> -> <dst> ...`", tr.head),
                Some(tr.ln),
                tr.fn_opt.as_deref(),
            ));
        };
        let (tname, pdefs) = parse_tr_params(hdr_r.trim(), tr.ln, tr.fn_opt.as_deref())?;
        if !seen_tr_names.insert(tname.clone()) {
            return Err(spec_err(
                &format!("duplicate transition/action name {tname:?}"),
                Some(tr.ln),
                tr.fn_opt.as_deref(),
            ));
        }
        let body = rest_r.trim();
        let Some((src_raw, after_arrow_r)) = body.split_once("->") else {
            return Err(spec_err(
                &format!("`{} {tname}` requires `<src> -> <dst>`", tr.head),
                Some(tr.ln),
                tr.fn_opt.as_deref(),
            ));
        };
        let src = src_raw.trim();
        if src != "*" && !state_set.contains(src) {
            return Err(spec_err(
                &format!("transition {tname:?}: unknown source state {src:?}{}", did_you_mean(src, state_list.iter().map(String::as_str))),
                Some(tr.ln),
                tr.fn_opt.as_deref(),
            ));
        }
        let after_arrow = after_arrow_r.trim();
        let mut after_split = after_arrow.splitn(2, char::is_whitespace);
        let dst = after_split.next().unwrap_or("").trim();
        if dst.is_empty() {
            return Err(spec_err(&format!("transition {tname:?} missing destination state"), Some(tr.ln), tr.fn_opt.as_deref()));
        }
        if dst != "*" && !state_set.contains(dst) {
            return Err(spec_err(
                &format!("transition {tname:?}: unknown destination state {dst:?}{}", did_you_mean(dst, state_list.iter().map(String::as_str))),
                Some(tr.ln),
                tr.fn_opt.as_deref(),
            ));
        }
        let mut tail = after_split.next().unwrap_or("").trim().to_string();

        // Parse optional `by <roles>`
        let mut tr_roles: Vec<String> = Vec::new();
        if tail == "by" || tail.starts_with("by ") || tail.starts_with("by\t") {
            if role_list.is_empty() {
                return Err(spec_err(&format!("transition {tname:?}: `by` used without `roles` directive"), Some(tr.ln), tr.fn_opt.as_deref()));
            }
            let by_body = tail[2..].trim();
            let mut stop_kws: HashSet<String> = CLAUSE_KEYWORDS
                .iter()
                .copied()
                .filter(|&k| k != "havoc" && k != "apply")
                .map(str::to_string)
                .collect();
            stop_kws.insert(schema.keywords["havoc"].clone());
            stop_kws.insert(schema.keywords["apply"].clone());
            stop_kws.extend(active_container_kws.iter().cloned());

            let by_bytes = by_body.as_bytes();
            let mut first_kw_pos = None;
            let mut i = 0usize;
            while i < by_bytes.len() {
                let c = by_bytes[i];
                if c.is_ascii_alphabetic() || c == b'_' {
                    let mut j = i;
                    while j < by_bytes.len() && (by_bytes[j].is_ascii_alphanumeric() || by_bytes[j] == b'_') {
                        j += 1;
                    }
                    let prev_ok = i == 0 || by_body[..i].chars().next_back().map_or(false, char::is_whitespace);
                    let next_ok = j < by_bytes.len() && by_body[j..].chars().next().map_or(false, char::is_whitespace);
                    if prev_ok && next_ok && stop_kws.contains(&by_body[i..j]) {
                        first_kw_pos = Some(i);
                        break;
                    }
                    i = j;
                } else {
                    i += 1;
                }
            }
            let (roles_part, rem_tail) = match first_kw_pos {
                Some(idx) => (&by_body[..idx], by_body[idx..].trim().to_string()),
                None => (by_body, String::new()),
            };
            tr_roles = parse_ident_list(roles_part.trim(), &format!("transition {tname} by"), Some(tr.ln), tr.fn_opt.as_deref())?;
            if tr_roles.len() > 1 && users.is_empty() {
                return Err(spec_err(
                    &format!("transition {tname:?}: multiple roles in `by` require `user` declarations"),
                    Some(tr.ln),
                    tr.fn_opt.as_deref(),
                ));
            }
            for r in &tr_roles {
                if !role_set.contains(r) {
                    return Err(spec_err(
                        &format!("transition {tname:?}: unknown role {r:?}{}", did_you_mean(r, role_list.iter().map(String::as_str))),
                        Some(tr.ln),
                        tr.fn_opt.as_deref(),
                    ));
                }
            }
            tail = rem_tail;
        } else if !role_list.is_empty() {
            return Err(spec_err(
                &format!("transition {tname:?}: missing required `by <role>` clause"),
                Some(tr.ln),
                tr.fn_opt.as_deref(),
            ));
        }

        // Cartesian product of parameter key domains (checked against max_transitions before allocation)
        let all_legacy = pdefs.iter().all(|pd| pd.is_legacy_pool);
        let mut total_combos: usize = 1;
        for pd in &pdefs {
            match total_combos.checked_mul(pd.keys.len()) {
                Some(n) if n <= schema.limits.max_transitions => total_combos = n,
                Some(n) => {
                    return Err(DeclError::limit(format!(
                        "{n} expanded actions exceeds `max_transitions`={}",
                        schema.limits.max_transitions
                    )));
                }
                None => {
                    return Err(DeclError::limit(format!(
                        "expanded actions exceed `max_transitions`={}",
                        schema.limits.max_transitions
                    )));
                }
            }
        }
        planned_actions = planned_actions.saturating_add(total_combos);
        if planned_actions > schema.limits.max_transitions {
            return Err(DeclError::limit(format!(
                "{planned_actions} expanded actions exceeds `max_transitions`={}",
                schema.limits.max_transitions
            )));
        }
        let mut combos: Vec<Vec<usize>> = vec![Vec::new()];
        for pd in &pdefs {
            let psize = pd.keys.len();
            let mut nxt = Vec::with_capacity(combos.len() * psize);
            for c in &combos {
                for iv in 0..psize {
                    let mut c2 = c.clone();
                    c2.push(iv);
                    nxt.push(c2);
                }
            }
            combos = nxt;
        }
        let mut inst_names = Vec::new();
        for combo in combos {
            let (inst_name, inst_label, bvs): (String, String, HashMap<String, BoundVar>) = if pdefs.is_empty() {
                (tname.clone(), tname.clone(), HashMap::new())
            } else {
                let mut m = HashMap::new();
                let mut key_disps = Vec::with_capacity(pdefs.len());
                for (pd, &iv) in pdefs.iter().zip(combo.iter()) {
                    let k = pd.keys[iv].clone();
                    key_disps.push(k.display());
                    m.insert(
                        pd.var_name.clone(),
                        BoundVar {
                            source: pd.source.clone(),
                            key_idx: iv,
                            key: k,
                            domain: pd.keys.clone(),
                        },
                    );
                }
                let suf: Vec<String> = combo.iter().map(|i| i.to_string()).collect();
                if all_legacy {
                    let iname = format!("{tname}__{}", suf.join("__"));
                    (iname.clone(), iname, m)
                } else {
                    let iname = format!("{tname}__k{}", suf.join("_"));
                    let ilabel = format!("{tname}({})", key_disps.join(", "));
                    (iname, ilabel, m)
                }
            };
            inst_names.push((inst_name.clone(), inst_label.clone()));
            let pre_mods: &[&str] = if dst != "*" { &["wf_state"] } else { &[] };
            let cc = compile_clauses_fn(
                &format!("transition {inst_label:?}"),
                &tail,
                &bvs,
                !users.is_empty(),
                true,
                pre_mods,
                tr.ln,
                tr.fn_opt.as_deref(),
                schema,
                &parse_env,
                &existing_syms_bt,
                &existing_syms_hs,
                &active_container_kws,
                &opts.disabled_effect_macros,
                &mut used_effect_macros,
                &mut used_expr_macros,
                &mut fresh_bv_counter,
            )?;
            let mut guard_parts = cc.guard_parts;
            let mut eff_parts = cc.eff_parts;
            let mut mod_xry = cc.mod_xry;
            if src != "*" {
                guard_parts.insert(0, BoolExpr::StateEq { state: src.to_string(), positive: true, is_next: false });
            }
            if dst != "*" {
                eff_parts.insert(0, BoolExpr::StateEq { state: dst.to_string(), positive: true, is_next: true });
                mod_xry.insert("wf_state".to_string());
            }
            parsed_tr_entries.push(ParsedTrEntry {
                tname: tname.clone(),
                inst_name,
                inst_label,
                tr_roles: tr_roles.clone(),
                raw_guard: b_and(guard_parts),
                eff_parts,
                mod_xry,
                sym_writes: cc.sym_writes,
                rec_slots: cc.rec_slots,
            });
        }
        if !pdefs.is_empty() {
            param_tr_instances.insert(tname, inst_names);
        }
    }

    // Actions (`action <name>: <guard> => <effect>` OR clauses)
    for act in &act_raw {
        let Some((hdr_r, rest_r)) = act.rest.split_once(':') else {
            return Err(spec_err(
                &format!("`{}` requires `<name>: <guard> => <effect>` or `<name>: <clauses>`", act.head),
                Some(act.ln),
                act.fn_opt.as_deref(),
            ));
        };
        let (aname, pdefs) = parse_tr_params(hdr_r.trim(), act.ln, act.fn_opt.as_deref())?;
        if !seen_tr_names.insert(aname.clone()) {
            return Err(spec_err(
                &format!("duplicate transition/action name {aname:?}"),
                Some(act.ln),
                act.fn_opt.as_deref(),
            ));
        }
        let body = rest_r.trim();
        let all_legacy = pdefs.iter().all(|pd| pd.is_legacy_pool);
        let mut total_combos: usize = 1;
        for pd in &pdefs {
            match total_combos.checked_mul(pd.keys.len()) {
                Some(n) if n <= schema.limits.max_transitions => total_combos = n,
                Some(n) => {
                    return Err(DeclError::limit(format!(
                        "{n} expanded actions exceeds `max_transitions`={}",
                        schema.limits.max_transitions
                    )));
                }
                None => {
                    return Err(DeclError::limit(format!(
                        "expanded actions exceed `max_transitions`={}",
                        schema.limits.max_transitions
                    )));
                }
            }
        }
        planned_actions = planned_actions.saturating_add(total_combos);
        if planned_actions > schema.limits.max_transitions {
            return Err(DeclError::limit(format!(
                "{planned_actions} expanded actions exceeds `max_transitions`={}",
                schema.limits.max_transitions
            )));
        }
        let mut combos: Vec<Vec<usize>> = vec![Vec::new()];
        for pd in &pdefs {
            let psize = pd.keys.len();
            let mut nxt = Vec::with_capacity(combos.len() * psize);
            for c in &combos {
                for iv in 0..psize {
                    let mut c2 = c.clone();
                    c2.push(iv);
                    nxt.push(c2);
                }
            }
            combos = nxt;
        }
        let mut inst_names = Vec::new();
        for combo in combos {
            let (inst_name, inst_label, bvs): (String, String, HashMap<String, BoundVar>) = if pdefs.is_empty() {
                (aname.clone(), aname.clone(), HashMap::new())
            } else {
                let mut m = HashMap::new();
                let mut key_disps = Vec::with_capacity(pdefs.len());
                for (pd, &iv) in pdefs.iter().zip(combo.iter()) {
                    let k = pd.keys[iv].clone();
                    key_disps.push(k.display());
                    m.insert(
                        pd.var_name.clone(),
                        BoundVar {
                            source: pd.source.clone(),
                            key_idx: iv,
                            key: k,
                            domain: pd.keys.clone(),
                        },
                    );
                }
                let suf: Vec<String> = combo.iter().map(|i| i.to_string()).collect();
                if all_legacy {
                    let iname = format!("{aname}__{}", suf.join("__"));
                    (iname.clone(), iname, m)
                } else {
                    let iname = format!("{aname}__k{}", suf.join("_"));
                    let ilabel = format!("{aname}({})", key_disps.join(", "));
                    (iname, ilabel, m)
                }
            };
            inst_names.push((inst_name.clone(), inst_label.clone()));
            if let Some((g_str, e_str)) = body.split_once("=>") {
                let g_trim = g_str.trim();
                let e_trim = e_str.trim();
                if g_trim.is_empty() || e_trim.is_empty() {
                    return Err(spec_err(&format!("action {inst_label:?} needs `<guard> => <effect>`"), Some(act.ln), act.fn_opt.as_deref()));
                }
                let (g_ast, _, _) = run_parse_expr_fn(
                    g_trim,
                    Some(act.ln),
                    act.fn_opt.as_deref(),
                    &format!("action {inst_label:?} guard"),
                    false,
                    false,
                    &bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                let e_res = run_parse_expr_res_fn(
                    e_trim,
                    Some(act.ln),
                    act.fn_opt.as_deref(),
                    &format!("action {inst_label:?} effect"),
                    true,
                    false,
                    &bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                let e_ast = e_res.expr;
                let mut e_mods = e_res.modified_xry;
                let sym_writes = if e_res.sym_writes.is_empty() {
                    Vec::new()
                } else {
                    let planner = DefaultSymWritePlanner;
                    let writes = e_res
                        .sym_writes
                        .into_iter()
                        .map(|target| SymWriteRecord {
                            target,
                            origin: SymWriteOrigin::DoOrArrowExpr,
                        })
                        .collect();
                    let plan = planner.validate_and_plan(&SymWriteValidationInput {
                        action_label: format!("action {inst_label:?}"),
                        concrete_modified_cells: e_res.concrete_modified_cells,
                        writes,
                        domain_to_xry: domain_to_xry_map(parse_env.decls),
                    })?;
                    e_mods.extend(plan.extra_modified_xry);
                    plan.sym_writes
                };
                parsed_arrow_actions.push(ParsedArrowAct {
                    inst_name,
                    inst_label,
                    guard: g_ast,
                    effect: e_ast,
                    mod_xry: e_mods,
                    sym_writes,
                });
            } else {
                let cc = compile_clauses_fn(
                    &format!("action {inst_label:?}"),
                    body,
                    &bvs,
                    false,
                    false,
                    &[],
                    act.ln,
                    act.fn_opt.as_deref(),
                    schema,
                    &parse_env,
                    &existing_syms_bt,
                    &existing_syms_hs,
                    &active_container_kws,
                    &opts.disabled_effect_macros,
                    &mut used_effect_macros,
                    &mut used_expr_macros,
                    &mut fresh_bv_counter,
                )?;
                parsed_arrow_actions.push(ParsedArrowAct {
                    inst_name,
                    inst_label,
                    guard: b_and(cc.guard_parts),
                    effect: b_and(cc.eff_parts),
                    mod_xry: cc.mod_xry,
                    sym_writes: cc.sym_writes,
                });
            }
        }
        if !pdefs.is_empty() {
            param_tr_instances.insert(aname, inst_names);
        }
    }

    // `deny`
    let mut denied_role_tr: HashSet<(String, String)> = HashSet::new();
    let mut denied_user_tr: HashSet<(String, String)> = HashSet::new();
    for dr in &deny_raw {
        let parts: Vec<&str> = dr.rest.split_whitespace().collect();
        if parts.len() != 2 {
            return Err(spec_err("`deny` syntax: `deny <role|user> <transition>`", Some(dr.ln), dr.fn_opt.as_deref()));
        }
        let (who, tname) = (parts[0], parts[1]);
        if !seen_tr_names.contains(tname) {
            return Err(spec_err(
                &format!("`deny`: unknown transition {tname:?}{}", did_you_mean(tname, seen_tr_names.iter().map(String::as_str))),
                Some(dr.ln),
                dr.fn_opt.as_deref(),
            ));
        }
        if user_set.contains(who) {
            denied_user_tr.insert((who.to_string(), tname.to_string()));
        } else if role_set.contains(who) {
            denied_role_tr.insert((who.to_string(), tname.to_string()));
        } else {
            let cands = users.iter().map(|(u, _)| u.as_str()).chain(role_list.iter().map(String::as_str));
            return Err(spec_err(
                &format!("`deny`: unknown role or user {who:?}{}", did_you_mean(who, cands)),
                Some(dr.ln),
                dr.fn_opt.as_deref(),
            ));
        }
    }

    // Expand transitions into actions + transition_meta
    let mut actions: Vec<ActionDef> = Vec::new();
    let mut action_xry_set: HashSet<String> = HashSet::new();
    let mut transition_meta: HashMap<String, TransitionMeta> = HashMap::new();
    let mut internal_tr_names: HashSet<String> = HashSet::new();
    let mut param_children_actions: HashMap<String, Vec<String>> = HashMap::new();

    for pe in parsed_tr_entries {
        let mut mod_sorted: Vec<String> = pe.mod_xry.into_iter().collect();
        mod_sorted.sort();
        if !users.is_empty() {
            let elig_users: Vec<&str> = users
                .iter()
                .filter(|(uname, uroles)| {
                    uroles.iter().any(|ur| pe.tr_roles.contains(ur))
                        && !uroles.iter().any(|r| denied_role_tr.contains(&(r.clone(), pe.tname.clone())))
                        && !denied_user_tr.contains(&(uname.clone(), pe.tname.clone()))
                })
                .map(|(u, _)| u.as_str())
                .collect();
            if elig_users.is_empty() {
                let xname = format!("act_{}", pe.inst_name);
                if !action_xry_set.insert(xname.clone()) {
                    return Err(spec_err(&format!("internal action name collision: {xname:?}"), None, opts.source_name));
                }
                actions.push(ActionDef {
                    xry_name: xname,
                    label: pe.inst_label.clone(),
                    guard: BoolExpr::Const(false),
                    effect: BoolExpr::Const(true),
                    modified: Vec::new(),
                    sym_writes: Vec::new(),
                    is_stutter: false,
                });
                let tm = TransitionMeta {
                    name: pe.inst_name.clone(),
                    roles: pe.tr_roles,
                    raw_guard: pe.raw_guard,
                    action_names: Vec::new(),
                };
                if pe.inst_label != pe.inst_name {
                    internal_tr_names.insert(pe.inst_name.clone());
                    transition_meta.insert(pe.inst_label.clone(), tm.clone());
                }
                transition_meta.insert(pe.inst_name.clone(), tm);
            } else {
                if actions.len().saturating_add(elig_users.len()) > schema.limits.max_transitions {
                    return Err(DeclError::limit(format!(
                        "{} expanded actions exceeds `max_transitions`={}",
                        actions.len().saturating_add(elig_users.len()),
                        schema.limits.max_transitions
                    )));
                }
                let mut act_list = Vec::new();
                for uname in elig_users {
                    let xname = format!("act_{}_{}__{uname}", pe.inst_name.len(), pe.inst_name);
                    if !action_xry_set.insert(xname.clone()) {
                        return Err(spec_err(&format!("internal action name collision: {xname:?}"), None, opts.source_name));
                    }
                    let u_guard = substitute_actor_in_expr(&pe.raw_guard, uname);
                    let mut u_eff_parts = pe.eff_parts.clone();
                    for slot in &pe.rec_slots {
                        u_eff_parts.push(BoolExpr::RecEqUser {
                            slot: slot.clone(),
                            user: uname.to_string(),
                            positive: true,
                            is_next: true,
                        });
                    }
                    actions.push(ActionDef {
                        xry_name: xname.clone(),
                        label: format!("{} by {uname}", pe.inst_label),
                        guard: u_guard,
                        effect: b_and(u_eff_parts),
                        modified: mod_sorted.clone(),
                        sym_writes: pe.sym_writes.clone(),
                        is_stutter: false,
                    });
                    act_list.push(xname);
                }
                param_children_actions.entry(pe.tname.clone()).or_default().extend(act_list.iter().cloned());
                let tm = TransitionMeta {
                    name: pe.inst_name.clone(),
                    roles: pe.tr_roles,
                    raw_guard: pe.raw_guard,
                    action_names: act_list,
                };
                if pe.inst_label != pe.inst_name {
                    internal_tr_names.insert(pe.inst_name.clone());
                    transition_meta.insert(pe.inst_label.clone(), tm.clone());
                }
                transition_meta.insert(pe.inst_name.clone(), tm);
            }
        } else {
            let disabled = pe
                .tr_roles
                .iter()
                .any(|r| denied_role_tr.contains(&(r.clone(), pe.tname.clone())));
            let xname = format!("act_{}", pe.inst_name);
            if !action_xry_set.insert(xname.clone()) {
                return Err(spec_err(&format!("internal action name collision: {xname:?}"), None, opts.source_name));
            }
            let eff_fin = b_and(pe.eff_parts);
            let (guard_fin, act_list) = if disabled {
                (BoolExpr::Const(false), Vec::new())
            } else {
                let al = vec![xname.clone()];
                param_children_actions.entry(pe.tname.clone()).or_default().extend(al.iter().cloned());
                (pe.raw_guard.clone(), al)
            };
            let mod_fin = mod_sorted;
            actions.push(ActionDef {
                xry_name: xname,
                label: pe.inst_label.clone(),
                guard: guard_fin.clone(),
                effect: eff_fin,
                modified: mod_fin,
                sym_writes: pe.sym_writes,
                is_stutter: false,
            });
            let tm = TransitionMeta {
                name: pe.inst_name.clone(),
                roles: pe.tr_roles,
                raw_guard: guard_fin,
                action_names: act_list,
            };
            if pe.inst_label != pe.inst_name {
                internal_tr_names.insert(pe.inst_name.clone());
                transition_meta.insert(pe.inst_label.clone(), tm.clone());
            }
            transition_meta.insert(pe.inst_name.clone(), tm);
        }
    }

    for pa in parsed_arrow_actions {
        let mut mod_sorted: Vec<String> = pa.mod_xry.into_iter().collect();
        mod_sorted.sort();
        let xname = format!("act_{}", pa.inst_name);
        if !action_xry_set.insert(xname.clone()) {
            return Err(spec_err(&format!("internal action name collision: {xname:?}"), None, opts.source_name));
        }
        actions.push(ActionDef {
            xry_name: xname.clone(),
            label: pa.inst_label.clone(),
            guard: pa.guard.clone(),
            effect: pa.effect,
            modified: mod_sorted,
            sym_writes: pa.sym_writes,
            is_stutter: false,
        });
        let tm = TransitionMeta {
            name: pa.inst_name.clone(),
            roles: Vec::new(),
            raw_guard: pa.guard,
            action_names: vec![xname],
        };
        if pa.inst_label != pa.inst_name {
            internal_tr_names.insert(pa.inst_name.clone());
            transition_meta.insert(pa.inst_label.clone(), tm.clone());
        }
        transition_meta.insert(pa.inst_name.clone(), tm);
    }

    for (pname, inst_names) in &param_tr_instances {
        let mut agg_acts = Vec::new();
        for (inst, _) in inst_names {
            if let Some(tm) = transition_meta.get(inst) {
                agg_acts.extend(tm.action_names.iter().cloned());
            }
        }
        transition_meta.insert(
            pname.clone(),
            TransitionMeta {
                name: pname.clone(),
                roles: Vec::new(),
                raw_guard: BoolExpr::Const(true),
                action_names: agg_acts,
            },
        );
    }

    if actions.len() > schema.limits.max_transitions {
        return Err(DeclError::limit(format!(
            "{} expanded actions exceeds `max_transitions`={}",
            actions.len(),
            schema.limits.max_transitions
        )));
    }

    if schema.features.stutter {
        let mut stut_name = "act___stutter".to_string();
        while action_xry_set.contains(&stut_name) {
            stut_name.push('_');
        }
        action_xry_set.insert(stut_name.clone());
        actions.push(ActionDef {
            xry_name: stut_name,
            label: "idle".to_string(),
            guard: BoolExpr::Const(true),
            effect: BoolExpr::Const(true),
            modified: Vec::new(),
            sym_writes: Vec::new(),
            is_stutter: true,
        });
    }

    // Named `sequence` blocks (kept explicit in DeclarativeSpec for independent Path A/B lowering).
    let mut sequences: Vec<SequenceDef> = Vec::with_capacity(raw_sequences.len());
    let mut seq_pc_refs: Vec<(SequencePcRefSite, SequencePcRef)> = Vec::new();
    let seq_planner = DefaultSequencePlanner;
    let check_pc_refs = |site: SequencePcRefSite,
                         expr: &BoolExpr,
                         out: &mut Vec<(SequencePcRefSite, SequencePcRef)>|
     -> Result<(), DeclError> {
        if seq_stubs.is_empty() {
            return Ok(());
        }
        let refs = seq_planner.collect_and_validate_pc_refs(&seq_stubs, site, expr)?;
        for r in refs {
            out.push((site, r));
        }
        Ok(())
    };
    for rs in &raw_sequences {
        let mut compiled_steps: Vec<SequenceStepDef> = Vec::with_capacity(rs.steps.len());
        for st in &rs.steps {
            let step_ctx = format!("sequence `{}` step `{}`", rs.name, st.label);
            let (guard, effect, mod_vec, sym_writes) = if let Some((g_str, e_str)) = st.body.split_once("=>") {
                let g_trim = g_str.trim();
                let e_trim = e_str.trim();
                if g_trim.is_empty() || e_trim.is_empty() {
                    return Err(spec_err(
                        &format!("{step_ctx} needs `<guard> => <effect>`"),
                        Some(st.ln),
                        st.fn_opt.as_deref(),
                    ));
                }
                let (g_ast, _, _) = run_parse_expr_fn(
                    g_trim,
                    Some(st.ln),
                    st.fn_opt.as_deref(),
                    &format!("{step_ctx} guard"),
                    false,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                let e_res = run_parse_expr_res_fn(
                    e_trim,
                    Some(st.ln),
                    st.fn_opt.as_deref(),
                    &format!("{step_ctx} effect"),
                    true,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                let mut e_mods = e_res.modified_xry;
                let sym_writes = if e_res.sym_writes.is_empty() {
                    Vec::new()
                } else {
                    let sw_planner = DefaultSymWritePlanner;
                    let writes = e_res
                        .sym_writes
                        .into_iter()
                        .map(|target| SymWriteRecord {
                            target,
                            origin: SymWriteOrigin::DoOrArrowExpr,
                        })
                        .collect();
                    let plan = sw_planner.validate_and_plan(&SymWriteValidationInput {
                        action_label: step_ctx.clone(),
                        concrete_modified_cells: e_res.concrete_modified_cells,
                        writes,
                        domain_to_xry: domain_to_xry_map(parse_env.decls),
                    })?;
                    e_mods.extend(plan.extra_modified_xry);
                    plan.sym_writes
                };
                let mut mod_vec: Vec<String> = e_mods.into_iter().collect();
                mod_vec.sort();
                (g_ast, e_res.expr, mod_vec, sym_writes)
            } else {
                let cc = compile_clauses_fn(
                    &step_ctx,
                    &st.body,
                    &empty_bvs,
                    false,
                    false,
                    &[],
                    st.ln,
                    st.fn_opt.as_deref(),
                    schema,
                    &parse_env,
                    &existing_syms_bt,
                    &existing_syms_hs,
                    &active_container_kws,
                    &opts.disabled_effect_macros,
                    &mut used_effect_macros,
                    &mut used_expr_macros,
                    &mut fresh_bv_counter,
                )?;
                let mut mod_vec: Vec<String> = cc.mod_xry.into_iter().collect();
                mod_vec.sort();
                (b_and(cc.guard_parts), b_and(cc.eff_parts), mod_vec, cc.sym_writes)
            };
            check_pc_refs(SequencePcRefSite::StepGuard, &guard, &mut seq_pc_refs)?;
            check_pc_refs(SequencePcRefSite::StepEffect, &effect, &mut seq_pc_refs)?;
            compiled_steps.push(SequenceStepDef {
                label: st.label.clone(),
                guard,
                effect,
                modified: mod_vec,
                sym_writes,
                origin: st.origin.clone().unwrap_or_else(|| SequenceOriginMeta {
                    source_file: st.fn_opt.clone(),
                    source_line: Some(st.ln),
                    group_id: Some(format!("sequence:{}", rs.name)),
                    synthetic_role: None,
                    frontend_origin: None,
                }),
            });
        }
        sequences.push(SequenceDef {
            name: rs.name.clone(),
            steps: compiled_steps,
            origin: SequenceOriginMeta {
                source_file: rs.fn_opt.clone(),
                source_line: Some(rs.ln),
                group_id: Some(format!("sequence:{}", rs.name)),
                synthetic_role: None,
                frontend_origin: None,
            },
        });
    }

    // raw_trans
    let mut raw_trans = Vec::new();
    for rt in &raw_trans_raw {
        let res = run_parse_expr_res_fn(
            &rt.rest,
            Some(rt.ln),
            rt.fn_opt.as_deref(),
            "trans",
            true,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        if !res.sym_writes.is_empty() {
            return Err(spec_err(
                "symbolic writes are not supported in `trans`",
                Some(rt.ln),
                rt.fn_opt.as_deref(),
            ));
        }
        raw_trans.push(res.expr);
    }

    // forbids / eventuallies / always_eventuallies + property macros
    let mut forbids: Vec<BoolExpr> = Vec::new();
    if matches!(final_mode.as_str(), "bmc" | "induction") {
        for df in &schema.defaults_forbids {
            let exp = expand_alpha_template(df, &mut fresh_bv_counter, &existing_syms_bt)?;
            let (e, _, _) = run_parse_expr_fn(
                &exp,
                None,
                None,
                "default forbid",
                false,
                false,
                &empty_bvs,
                &mut fresh_bv_counter,
                &parse_env,
                &existing_syms_hs,
                &mut used_expr_macros,
            )?;
            forbids.push(e);
        }
    }
    for fr in &forbid_raw {
        let (e, _, _) = run_parse_expr_fn(
            &fr.rest,
            Some(fr.ln),
            fr.fn_opt.as_deref(),
            "forbid",
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        forbids.push(e);
    }
    let mut eventuallies: Vec<BoolExpr> = Vec::new();
    for er in &ev_raw {
        let (e, _, _) = run_parse_expr_fn(
            &er.rest,
            Some(er.ln),
            er.fn_opt.as_deref(),
            "eventually",
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        eventuallies.push(e);
    }
    let mut always_eventuallies: Vec<(BoolExpr, BoolExpr)> = Vec::new();
    for aer in &ae_raw {
        let Some((tr_s, gl_s)) = split_top_level_arrow(&aer.rest) else {
            return Err(spec_err(
                &format!("`{}` needs `<trig> -> <goal>`", schema.keywords["always_eventually"]),
                Some(aer.ln),
                aer.fn_opt.as_deref(),
            ));
        };
        let (tr_ast, _, _) = run_parse_expr_fn(
            &tr_s,
            Some(aer.ln),
            aer.fn_opt.as_deref(),
            &schema.keywords["always_eventually"],
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        let (gl_ast, _, _) = run_parse_expr_fn(
            &gl_s,
            Some(aer.ln),
            aer.fn_opt.as_deref(),
            &schema.keywords["always_eventually"],
            false,
            false,
            &empty_bvs,
            &mut fresh_bv_counter,
            &parse_env,
            &existing_syms_hs,
            &mut used_expr_macros,
        )?;
        always_eventuallies.push((tr_ast, gl_ast));
    }

    let mut skipped_macro_kind = false;
    for mc in macro_calls {
        let pmacro = &schema.properties[&mc.head];
        let (body_main, when_str) = if pmacro.optional_when {
            strip_optional_when(&mc.rest)
        } else {
            (mc.rest.clone(), "true".to_string())
        };
        let raw_args: Vec<String> = if pmacro.kind == "always_eventually" && pmacro.params.len() == 2 {
            if let Some((a0, a1)) = split_top_level_arrow(&body_main) {
                vec![a0, a1]
            } else if pmacro.params[0].kind == "expr" || pmacro.params[1].kind == "expr" {
                return Err(spec_err(
                    &format!("`{}` needs `<trig> -> <goal>`", mc.head),
                    Some(mc.ln),
                    mc.fn_opt.as_deref(),
                ));
            } else {
                body_main.split_whitespace().map(str::to_string).collect()
            }
        } else if pmacro.params.len() == 1 && pmacro.params[0].kind == "expr" {
            vec![body_main.trim().to_string()]
        } else {
            body_main
                .replace(',', " ")
                .split_whitespace()
                .map(str::to_string)
                .collect()
        };

        let mut subs = validate_macro_args(
            &mc.head,
            &pmacro.params,
            &pmacro.distinct_params,
            &raw_args,
            &parse_env,
            &empty_bvs,
            false,
            &mut |e_s, w_s| {
                let res = parse_expr(
                    e_s,
                    Some(mc.ln),
                    mc.fn_opt.as_deref(),
                    w_s,
                    &parse_env,
                    false,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &existing_syms_hs,
                )?;
                for em in res.used_expr_macros {
                    if !used_expr_macros.contains(&em) {
                        used_expr_macros.push(em);
                    }
                }
                Ok(())
            },
            Some(mc.ln),
            mc.fn_opt.as_deref(),
        )
        .map_err(|e| e.decl)?;

        if pmacro.optional_when {
            let _ = run_parse_expr_fn(
                &when_str,
                Some(mc.ln),
                mc.fn_opt.as_deref(),
                &format!("{} when", mc.head),
                false,
                false,
                &empty_bvs,
                &mut fresh_bv_counter,
                &parse_env,
                &existing_syms_hs,
                &mut used_expr_macros,
            )?;
            subs.insert("when".to_string(), format!("({when_str})"));
        }

        if !used_macros.contains(&mc.head) {
            used_macros.push(mc.head.clone());
        }
        let expand_tmpl = |tmpl: &str, fctr: &mut usize, uem: &mut Vec<String>| -> Result<BoolExpr, DeclError> {
            let alpha = expand_alpha_template(tmpl, fctr, &existing_syms_bt)?;
            let expanded = substitute_placeholders(&alpha, &subs);
            let res = parse_expr(
                &expanded,
                Some(mc.ln),
                mc.fn_opt.as_deref(),
                &mc.head,
                &parse_env,
                false,
                false,
                &empty_bvs,
                fctr,
                &existing_syms_hs,
            )
            .map_err(|e| e.decl)?;
            for em in res.used_expr_macros {
                if !uem.contains(&em) {
                    uem.push(em);
                }
            }
            Ok(res.expr)
        };

        match pmacro.kind.as_str() {
            "always_eventually" => {
                let tr_e = expand_tmpl(&pmacro.trigger, &mut fresh_bv_counter, &mut used_expr_macros)?;
                let gl_e = expand_tmpl(&pmacro.goal, &mut fresh_bv_counter, &mut used_expr_macros)?;
                if opts.disabled_macros.contains(&mc.head) {
                    skipped_macro_kind = true;
                } else {
                    always_eventuallies.push((tr_e, gl_e));
                }
            }
            "forbid" | "eventually" | "assume" | "init" => {
                let ev_e = expand_tmpl(&pmacro.expr, &mut fresh_bv_counter, &mut used_expr_macros)?;
                if opts.disabled_macros.contains(&mc.head) {
                    skipped_macro_kind = true;
                } else {
                    match pmacro.kind.as_str() {
                        "forbid" => forbids.push(ev_e),
                        "eventually" => eventuallies.push(ev_e),
                        "assume" => assumes.push(ev_e),
                        "init" => inits.push(ev_e),
                        _ => unreachable!(),
                    }
                }
            }
            _ => unreachable!(),
        }
    }

    if skipped_macro_kind {
        if matches!(final_mode.as_str(), "bmc" | "induction") && forbids.is_empty() {
            forbids.push(BoolExpr::Const(false));
        } else if matches!(final_mode.as_str(), "ltl" | "ltl_complete")
            && eventuallies.is_empty()
            && always_eventuallies.is_empty()
        {
            eventuallies.push(BoolExpr::Const(true));
        }
    }

    if matches!(final_mode.as_str(), "bmc" | "induction") {
        if !eventuallies.is_empty() || !always_eventuallies.is_empty() {
            return Err(spec_err(
                &format!("liveness properties require `mode ltl` or `mode ltl_complete` (mode is {final_mode})"),
                None,
                opts.source_name,
            ));
        }
        if let Some((fk, fln, ffile, _)) = fair_raw.first() {
            let fkw = schema
                .keywords
                .get(fk.as_str())
                .map(String::as_str)
                .unwrap_or(fk.as_str());
            return Err(spec_err(
                &format!("`{fkw}` requires `mode ltl` or `mode ltl_complete` (mode is {final_mode})"),
                Some(*fln),
                ffile.as_deref().or(opts.source_name),
            ));
        }
        if forbids.is_empty() {
            return Err(spec_err(
                &format!("`mode {final_mode}` requires at least one safety property; nothing to verify"),
                None,
                opts.source_name,
            ));
        }
    } else {
        if !forbids.is_empty() {
            return Err(spec_err(
                "safety `forbid` properties require `mode bmc` or `mode induction`",
                None,
                opts.source_name,
            ));
        }
        if eventuallies.is_empty() && always_eventuallies.is_empty() {
            return Err(spec_err(
                &format!("`mode {final_mode}` requires at least one liveness property (`eventually` / `always_eventually`)"),
                None,
                opts.source_name,
            ));
        }
    }

    // Fairness
    let mut fairs: Vec<FairItem> = Vec::new();
    let mut weak_fairs: Vec<FairImpItem> = Vec::new();
    let mut strong_fairs: Vec<FairImpItem> = Vec::new();

    if matches!(final_mode.as_str(), "ltl" | "ltl_complete") {
        let mut seq_fair_by_label: HashMap<String, String> = HashMap::new();
        let mut seq_fair_by_xry: HashSet<String> = HashSet::new();
        for seq in &sequences {
            for st in &seq.steps {
                let x = seq.step_action_xry_name(&st.label);
                seq_fair_by_label.insert(seq.step_action_label(&st.label), x.clone());
                seq_fair_by_xry.insert(x);
            }
        }
        let resolve_fair_actions = |arg: &str, fkw: &str, ln: Option<usize>, fn_opt: Option<&str>| -> Result<Option<Vec<String>>, DeclError> {
            if let Some(sx) = seq_fair_by_label.get(arg) {
                return Ok(Some(vec![sx.clone()]));
            }
            if seq_fair_by_xry.contains(arg) {
                return Ok(Some(vec![arg.to_string()]));
            }
            if let Some((tn, un)) = arg.split_once('@') {
                let tn_valid = is_ident(tn)
                    || (tn.ends_with(')')
                        && tn
                            .split_once('(')
                            .map_or(false, |(head, inner)| is_ident(head) && !inner.trim().is_empty()));
                if !tn_valid || !is_ident(un) {
                    return Err(spec_err(&format!("invalid `{fkw}` target {arg:?}"), ln, fn_opt));
                }
                if let Some(insts) = param_tr_instances.get(tn) {
                    let samp = insts.first().map(|(_, lbl)| format!("{lbl}@{un}")).unwrap_or_default();
                    return Err(spec_err(
                        &format!("cannot target parameterized transition {tn:?} with `@{un}` directly; target a concrete instance like `{samp}`"),
                        ln,
                        fn_opt,
                    ));
                }
                let Some(tm) = transition_meta.get(tn).filter(|_| !internal_tr_names.contains(tn)) else {
                    let pub_cands = transition_meta
                        .keys()
                        .filter(|k| !internal_tr_names.contains(*k))
                        .map(String::as_str);
                    return Err(spec_err(
                        &format!("`{fkw}`: unknown transition {tn:?}{}", did_you_mean(tn, pub_cands)),
                        ln,
                        fn_opt,
                    ));
                };
                if !user_set.contains(un) {
                    return Err(spec_err(
                        &format!("`{fkw}`: unknown user {un:?}{}", did_you_mean(un, user_set.iter().map(String::as_str))),
                        ln,
                        fn_opt,
                    ));
                }
                let xact = format!("act_{}_{}__{un}", tm.name.len(), tm.name);
                if action_xry_set.contains(&xact) {
                    return Ok(Some(vec![xact]));
                }
                return Ok(Some(Vec::new()));
            }
            if !internal_tr_names.contains(arg) {
                if let Some(tm) = transition_meta.get(arg) {
                    return Ok(Some(tm.action_names.clone()));
                }
            }
            if action_xry_set.contains(arg) {
                return Ok(Some(vec![arg.to_string()]));
            }
            Ok(None)
        };

        for df in &schema.defaults_fair {
            let exp = expand_alpha_template(df, &mut fresh_bv_counter, &existing_syms_bt)?;
            if let Some(anames) = resolve_fair_actions(exp.trim(), "fair", None, opts.source_name)? {
                if anames.is_empty() {
                    fairs.push(FairItem::Expr(BoolExpr::Const(false)));
                } else {
                    for an in anames { fairs.push(FairItem::Action(an)); }
                }
            } else {
                let (e, _, _) = run_parse_expr_fn(
                    &exp,
                    None,
                    None,
                    "default fair",
                    true,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                fairs.push(FairItem::Expr(e));
            }
        }

        for (fkw, ln, fn_opt_owned, rest) in &fair_raw {
            let fn_opt = fn_opt_owned.as_deref();
            if let Some(anames) = resolve_fair_actions(rest, fkw, Some(*ln), fn_opt)? {
                if anames.is_empty() {
                    match fkw.as_str() {
                        "fair" => fairs.push(FairItem::Expr(BoolExpr::Const(false))),
                        "weak_fair" => weak_fairs.push(FairImpItem::Imp(BoolExpr::Const(false), BoolExpr::Const(false))),
                        _ => strong_fairs.push(FairImpItem::Imp(BoolExpr::Const(false), BoolExpr::Const(false))),
                    }
                } else {
                    for an in anames {
                        match fkw.as_str() {
                            "fair" => fairs.push(FairItem::Action(an)),
                            "weak_fair" => weak_fairs.push(FairImpItem::Action(an)),
                            _ => strong_fairs.push(FairImpItem::Action(an)),
                        }
                    }
                }
            } else if fkw == "fair" {
                let (e, _, _) = run_parse_expr_fn(
                    rest,
                    Some(*ln),
                    fn_opt,
                    "fair",
                    true,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                fairs.push(FairItem::Expr(e));
            } else {
                if is_ident(rest) && !RESERVED_BASE.contains(&rest.as_str()) {
                    let pub_cands = transition_meta
                        .keys()
                        .filter(|k| !internal_tr_names.contains(*k))
                        .map(String::as_str);
                    return Err(spec_err(
                        &format!("`{fkw}`: unknown transition/action {rest:?}{}", did_you_mean(rest, pub_cands)),
                        Some(*ln),
                        fn_opt,
                    ));
                }
                let Some((en_s, tk_s)) = split_top_level_arrow(rest) else {
                    return Err(spec_err(
                        &format!("`{fkw}` needs a transition/action name or `<enabled> -> <taken>`"),
                        Some(*ln),
                        fn_opt,
                    ));
                };
                let (en_e, _, _) = run_parse_expr_fn(
                    &en_s,
                    Some(*ln),
                    fn_opt,
                    fkw,
                    true,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                let (tk_e, _, _) = run_parse_expr_fn(
                    &tk_s,
                    Some(*ln),
                    fn_opt,
                    fkw,
                    true,
                    false,
                    &empty_bvs,
                    &mut fresh_bv_counter,
                    &parse_env,
                    &existing_syms_hs,
                    &mut used_expr_macros,
                )?;
                if fkw == "weak_fair" {
                    weak_fairs.push(FairImpItem::Imp(en_e, tk_e));
                } else {
                    strong_fairs.push(FairImpItem::Imp(en_e, tk_e));
                }
            }
        }

        if matches!(schema.features.default_fairness.as_str(), "weak" | "strong") {
            let target = if schema.features.default_fairness == "weak" {
                &mut weak_fairs
            } else {
                &mut strong_fairs
            };
            for a in &actions {
                if !a.is_stutter {
                    target.push(FairImpItem::Action(a.xry_name.clone()));
                }
            }
            for seq in &sequences {
                for st in &seq.steps {
                    target.push(FairImpItem::Action(seq.step_action_xry_name(&st.label)));
                }
            }
        }
    }

    if !sequences.is_empty() || !seq_forbidden.is_empty() {
        for e in &inits {
            check_pc_refs(SequencePcRefSite::Init, e, &mut seq_pc_refs)?;
        }
        for e in &assumes {
            check_pc_refs(SequencePcRefSite::Assume, e, &mut seq_pc_refs)?;
        }
        for e in &raw_trans {
            check_pc_refs(SequencePcRefSite::RawTrans, e, &mut seq_pc_refs)?;
        }
        for a in &actions {
            check_pc_refs(SequencePcRefSite::ActionGuard, &a.guard, &mut seq_pc_refs)?;
            check_pc_refs(SequencePcRefSite::ActionEffect, &a.effect, &mut seq_pc_refs)?;
        }
        for e in &forbids {
            check_pc_refs(SequencePcRefSite::Property, e, &mut seq_pc_refs)?;
        }
        for e in &eventuallies {
            check_pc_refs(SequencePcRefSite::Property, e, &mut seq_pc_refs)?;
        }
        for (tr, gl) in &always_eventuallies {
            check_pc_refs(SequencePcRefSite::Property, tr, &mut seq_pc_refs)?;
            check_pc_refs(SequencePcRefSite::Property, gl, &mut seq_pc_refs)?;
        }
        for f in &fairs {
            if let FairItem::Expr(e) = f {
                check_pc_refs(SequencePcRefSite::Property, e, &mut seq_pc_refs)?;
            }
        }
        for wf in &weak_fairs {
            if let FairImpItem::Imp(en, tk) = wf {
                check_pc_refs(SequencePcRefSite::Property, en, &mut seq_pc_refs)?;
                check_pc_refs(SequencePcRefSite::Property, tk, &mut seq_pc_refs)?;
            }
        }
        for sf in &strong_fairs {
            if let FairImpItem::Imp(en, tk) = sf {
                check_pc_refs(SequencePcRefSite::Property, en, &mut seq_pc_refs)?;
                check_pc_refs(SequencePcRefSite::Property, tk, &mut seq_pc_refs)?;
            }
        }
        let existing_decl_domains: HashSet<String> = decls.iter().map(|d| d.domain_name.clone()).collect();
        let existing_decl_xry_names: HashSet<String> = decls.iter().map(|d| d.xry_name.clone()).collect();
        let existing_action_xry_names: HashSet<String> = actions.iter().map(|a| a.xry_name.clone()).collect();
        let known_var_xry_names = existing_decl_xry_names.clone();
        seq_planner.validate_and_plan(&SequenceValidationInput {
            features: SequenceFeatures {
                sequences: schema.features.sequences,
            },
            limits: SequenceLimits {
                max_sequences: schema.limits.max_sequences,
                max_sequence_steps: schema.limits.max_sequence_steps,
                max_enum_values: schema.limits.max_enum_values,
                max_total_transitions: Some(schema.limits.max_transitions),
            },
            existing_decl_domains,
            existing_decl_xry_names,
            existing_action_xry_names,
            existing_action_count: actions.iter().filter(|a| !a.is_stutter).count(),
            known_var_xry_names,
            sequences: sequences.clone(),
            forbidden_constructs: seq_forbidden,
            pc_refs: seq_pc_refs,
            modified_pc_refs: Vec::new(),
        })?;
    }

    let takes_steps = opts.needs_steps || final_mode != "bmc" || final_steps > 0;
    if let Some(first) = raw_trans_raw.first() {
        if takes_steps
            && sequences.is_empty()
            && actions.iter().all(|a| a.is_stutter)
            && !raw_trans.contains(&BoolExpr::Const(false))
        {
            return Err(trans_without_action(
                first.ln,
                &decls,
                schema.features.actions && state_list.is_empty(),
                &schema.keywords["havoc"],
                first.fn_opt.as_deref().or(opts.source_name),
            ));
        }
    }

    Ok(DeclarativeSpec {
        schema_name: schema.name.clone(),
        mode: final_mode,
        steps: final_steps,
        decls,
        decl_idx_by_domain,
        pools: pools_by_name,
        queues: queues_by_name,
        bags: bags_by_name,
        maps: maps_by_name,
        structs: structs_by_name,
        states: state_list,
        initial_state,
        roles: role_list,
        users,
        records: rec_list,
        inits,
        assumes,
        raw_trans,
        actions,
        sequences,
        forbids,
        eventuallies,
        always_eventuallies,
        fairs,
        weak_fairs,
        strong_fairs,
        used_macros,
        used_expr_macros,
        used_effect_macros,
        used_step_macros,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use crate::schema::load_declarative_schema_from_source;
    use crate::templates::BUILTIN_TEMPLATES;

    #[test]
    fn parses_every_example_across_builtin_and_shipped_schemas() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let tdir = repo_root.join("xiryu-forge/declarative_templates");

        let mut sources: Vec<(String, Option<PathBuf>)> = BUILTIN_TEMPLATES
            .iter()
            .map(|(n, _)| ((*n).to_string(), None))
            .collect();
        for rel in [
            "examples/declarative/approval_declarative.toml",
            "examples/declarative/order_flow.toml",
            "examples/declarative/peterson_dsl.toml",
        ] {
            let p = repo_root.join(rel);
            let parent = p.parent().map(Path::to_path_buf);
            sources.push((p.to_str().unwrap().to_string(), parent));
        }

        for (src, bdir) in &sources {
            let schema = load_declarative_schema_from_source(src, None, Some(&tdir)).unwrap();
            for ex in &schema.examples {
                let sname = format!("{}#example:{}", schema.name, ex.name);
                let opts = ParseOptions {
                    base_dir: bdir.as_deref(),
                    source_name: Some(&sname),
                    ..Default::default()
                };
                let res = parse_declarative_spec(&schema, &ex.spec, &opts);
                if ex.expect == "SPEC ERROR" {
                    let err = res.expect_err(&format!("{sname} expected SPEC ERROR"));
                    if let Some(ref exp_sub) = ex.expect_error {
                        assert!(
                            err.message.contains(exp_sub),
                            "{sname}: error {:?} missing substring {:?}",
                            err.message,
                            exp_sub
                        );
                    }
                } else {
                    res.unwrap_or_else(|e| panic!("{sname} failed to parse: {e}"));
                }
            }
        }
    }

    #[test]
    fn phase2_maps_sets_rels_structs_types_and_per_field_framing() {
        let schema_toml = r#"
[domain]
name = "phase2_test"
extends = "cluster"
default_mode = "induction"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]
default_steps = 1

[features]
maps = true
pools = true
"#;
        let tmp_path = std::env::temp_dir().join(format!("xiryu-phase2-test-{}.toml", std::process::id()));
        std::fs::write(&tmp_path, schema_toml).unwrap();
        let schema = load_declarative_schema_from_source(tmp_path.to_str().unwrap(), None, None).unwrap();
        let _ = std::fs::remove_file(&tmp_path);
        let spec_text = r#"
mode induction
steps 1
type User = alice | bob
type Peer = alice | bob
type Slot = -1..1
type Status = enum(active, locked)
type UserRec = struct {
    status: Status = active
    failed: int 0..3 = 0
}
struct cfg {
    tls: bool = true
    level: enum(low, high) = low
}
map u : User -> UserRec
map holder : Slot -> enum(none, alice, bob) = none
rel perm : User, doc1 | doc2 = false
set members of (alice, bob) = {alice}
pool workers {alice, bob} {
    ready: bool = false
}

action lock(k in u): u[k].status == active => next.u[k].status == locked
action toggle_tls: when cfg.tls clear cfg.tls
action add_member(k in members): insert members k
action grant(k in u): when not perm[k, doc1] set perm[k, doc1]
action wake(w in workers): when not w.ready set w.ready

forbid forall(k in u: u[k].failed > 0) and not cfg.tls and members.empty and holder[-1] == bob
"#;
        let spec = parse_declarative_spec(&schema, spec_text, &ParseOptions::default()).unwrap();

        // Display names are preserved on every Phase 2 variable.
        let disp_names: HashSet<String> = spec
            .decls
            .iter()
            .filter_map(|d| d.display_name.clone())
            .collect();
        for expected in [
            "cfg.tls",
            "cfg.level",
            "u[alice].status",
            "u[alice].failed",
            "u[bob].status",
            "u[bob].failed",
            "holder[-1]",
            "holder[0]",
            "holder[1]",
            "perm[alice,doc1]",
            "perm[bob,doc2]",
            "members[alice]",
            "members[bob]",
            "workers[alice].ready",
            "workers[bob].ready",
        ] {
            assert!(disp_names.contains(expected), "missing display name {expected:?} in {disp_names:?}");
        }

        // Per-field frame check: `lock(alice)` modifies ONLY `u[alice].status`!
        let lock_alice = spec.actions.iter().find(|a| a.label == "lock(alice)").unwrap();
        let u_alice_status = spec.decls.iter().find(|d| d.display_name.as_deref() == Some("u[alice].status")).unwrap();
        assert_eq!(lock_alice.modified, vec![u_alice_status.xry_name.clone()]);

        // Per-field frame check: `toggle_tls` modifies ONLY `cfg.tls`, keeping `cfg.level` fixed!
        let toggle = spec.actions.iter().find(|a| a.label == "toggle_tls").unwrap();
        let cfg_tls = spec.decls.iter().find(|d| d.display_name.as_deref() == Some("cfg.tls")).unwrap();
        assert_eq!(toggle.modified, vec![cfg_tls.xry_name.clone()]);

        // Per-key frame check: `add_member(bob)` modifies ONLY `members[bob]`!
        let add_bob = spec.actions.iter().find(|a| a.label == "add_member(bob)").unwrap();
        let mem_bob = spec.decls.iter().find(|d| d.display_name.as_deref() == Some("members[bob]")).unwrap();
        assert_eq!(add_bob.modified, vec![mem_bob.xry_name.clone()]);

        // Structural type matching: `u` (User) and `p2` (Peer) compare cleanly.
        let struct_match_spec = r#"
mode induction
steps 1
type User = alice | bob
type Peer = alice | bob
map a : User -> bool = false
map b : Peer -> bool = false
action flip(x in a, y in b): x == y and not a[x] => next.a[x] and next.b[y]
forbid a != b
"#;
        parse_declarative_spec(&schema, struct_match_spec, &ParseOptions::default()).unwrap();

        // Disabled `features.maps = false` rejects map/set/rel/struct/type cleanly.
        let no_maps = load_declarative_schema_from_source("cluster", None, None).unwrap();
        for bad in [
            "mode induction\nsteps 1\nmap m : 0..1 -> bool = false\nforbid m[0]\n",
            "mode induction\nsteps 1\nstruct cfg { tls: bool = true }\nforbid cfg.tls\n",
            "mode induction\nsteps 1\nset s of (a, b)\nforbid s.has(a)\n",
            "mode induction\nsteps 1\npool p {a, b} { ok: bool = true }\nforbid p[a].ok\n",
        ] {
            assert!(parse_declarative_spec(&no_maps, bad, &ParseOptions::default()).is_err(), "expected failure for {bad:?}");
        }
    }

    #[test]
    fn phase3_symbolic_reads_stay_explicit_in_ir_and_preserve_framing() {
        let schema_toml = r#"
[domain]
name = "phase3_ir_test"
extends = "cluster"
default_mode = "induction"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]
default_steps = 1

[features]
maps = true
pools = true
"#;
        let tmp_path = std::env::temp_dir().join(format!("xiryu-phase3-ir-{}.toml", std::process::id()));
        std::fs::write(&tmp_path, schema_toml).unwrap();
        let schema = load_declarative_schema_from_source(tmp_path.to_str().unwrap(), None, None).unwrap();
        let _ = std::fs::remove_file(&tmp_path);

        let spec_text = r#"
mode induction
steps 1
type User = alice | bob
enum x = alice | bob
int out 0..3
enum out_st = active | locked
var out_b
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
set members of (alice, bob) = {alice}
action copy_all: true => (next.out == u[x].failed) and (next.out_st == u[x].status) and (next.out_b <-> members.has(x))
forbid u[x].status == locked and u[x].failed > 0 and members[x]
"#;
        let spec = parse_declarative_spec(&schema, spec_text, &ParseOptions::default()).unwrap();

        // Framing: `copy_all` modifies ONLY `out`, `out_st`, `out_b` — NEVER `x` or any cell of `u`/`members`!
        let act = spec.actions.iter().find(|a| a.label == "copy_all").unwrap();
        let mut expected_mods = vec!["enm_out_st".to_string(), "int_out".to_string(), "var_out_b".to_string()];
        expected_mods.sort();
        assert_eq!(act.modified, expected_mods);

        // Explicit IR: symbolic reads MUST NOT be erased in xiryu-decl-ir!
        let BoolExpr::And(ref eff_parts) = act.effect else {
            panic!("expected And effect, got {:?}", act.effect);
        };
        assert!(matches!(
            eff_parts[0],
            BoolExpr::IntCmp { rhs: IntExpr::SymLookup(_), .. }
        ));
        assert!(matches!(
            eff_parts[1],
            BoolExpr::SymEnumEqOp { rhs: crate::ast::EnumOperand::Sym(_), .. }
        ));
        assert!(matches!(
            eff_parts[2],
            BoolExpr::Iff(_, ref r) if matches!(**r, BoolExpr::SymBoolRef { .. })
        ));
        let BoolExpr::And(ref f_parts) = spec.forbids[0] else {
            panic!("expected And forbid, got {:?}", spec.forbids[0]);
        };
        assert!(matches!(f_parts[0], BoolExpr::SymEnumEq { .. }));
        assert!(matches!(
            f_parts[1],
            BoolExpr::IntCmp { lhs: IntExpr::SymLookup(_), .. }
        ));
        assert!(matches!(f_parts[2], BoolExpr::SymBoolRef { .. }));
    }
}
