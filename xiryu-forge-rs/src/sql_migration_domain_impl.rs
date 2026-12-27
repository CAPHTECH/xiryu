//! Disposable BoDD Phase B implementation for the native Tier 2 `sql_migration`
//! [`VerifiedDomain`] adapter (Issue #425).
//!
//! Strict isolation invariant:
//! - Path A (`lower_to_decl`, `domain_mutants`) calls ONLY `crate::sql_migration::translator`.
//! - Path B (`build_reference_semantics`) calls ONLY `crate::sql_migration::reference::semantics`.

use std::collections::{BTreeMap, HashMap};

use xiryu_decl_ir::{
    ActionDef, BoolExpr, DeclarativeSpec, IntExpr, VarDecl, VarKind, VarValues,
};

use crate::meta_origin_spec::MetaRole;
use crate::sql_migration::translator;
use crate::sql_migration_domain_spec::{
    SqlMigrationDomainAdapter, SQL_MIGRATION_DESCRIPTION, SQL_MIGRATION_DOMAIN_NAME,
    SQL_MIGRATION_EXTENSIONS,
};
use crate::tv::BSemantics;
use crate::verified_domain_spec::{
    DomainActionName, DomainMetaGroup, DomainMutant, DomainNames, DomainOriginEntry,
    DomainVarName, LoweredDomainBundle, VerifiedDomain, VerifiedDomainError,
};

/// Native Tier 2 `VerifiedDomain` adapter for `.sqlm` SQL migration verification.
///
/// Architectural invariant: Path A (`lower_to_decl`) calls ONLY `crate::sql_migration::translator`
/// and Path B (`build_reference_semantics`) calls ONLY `crate::sql_migration::reference::semantics`.
#[derive(Debug, Clone, Copy, Default)]
pub struct SqlMigrationDomain;

impl SqlMigrationDomain {
    pub fn new() -> Self {
        Self
    }
}

impl VerifiedDomain for SqlMigrationDomain {
    fn name(&self) -> &'static str {
        SQL_MIGRATION_DOMAIN_NAME
    }

    fn description(&self) -> &'static str {
        SQL_MIGRATION_DESCRIPTION
    }

    fn extensions(&self) -> &'static [&'static str] {
        SQL_MIGRATION_EXTENSIONS
    }

    fn lower_to_decl(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let xry_text = translator::translate(source).map_err(|detail| {
            VerifiedDomainError::Spec {
                domain: SQL_MIGRATION_DOMAIN_NAME.to_string(),
                detail,
            }
        })?;
        let decl = parse_translated_xry(&xry_text).map_err(|detail| {
            VerifiedDomainError::Spec {
                domain: SQL_MIGRATION_DOMAIN_NAME.to_string(),
                detail,
            }
        })?;
        let meta = scan_sqlm_metadata(source).map_err(|detail| VerifiedDomainError::Spec {
            domain: SQL_MIGRATION_DOMAIN_NAME.to_string(),
            detail,
        })?;
        Ok(build_bundle(decl, &meta, source_name))
    }

    fn build_reference_semantics(
        &self,
        source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        crate::sql_migration::reference::semantics(source).map_err(|detail| {
            VerifiedDomainError::Spec {
                domain: SQL_MIGRATION_DOMAIN_NAME.to_string(),
                detail,
            }
        })
    }

    fn domain_mutants(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        translator::translate(source).map_err(|detail| VerifiedDomainError::Spec {
            domain: SQL_MIGRATION_DOMAIN_NAME.to_string(),
            detail,
        })?;
        let meta = scan_sqlm_metadata(source).map_err(|detail| VerifiedDomainError::Spec {
            domain: SQL_MIGRATION_DOMAIN_NAME.to_string(),
            detail,
        })?;
        Ok(generate_mutants(source, source_name, &meta))
    }
}

impl SqlMigrationDomainAdapter for SqlMigrationDomain {}

// ---------------------------------------------------------------------------
// Path A: Exact `.xry` -> `DeclarativeSpec` parser for `translator::translate`
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
enum XryTok {
    Ident(String),
    Int(i64),
    Dot,
    LParen,
    RParen,
    EqEq,
    NotEq,
    Lt,
    LtEq,
    Gt,
    GtEq,
    Iff,
    Imp,
}

fn tokenize_xry_expr(text: &str) -> Result<Vec<XryTok>, String> {
    let bytes = text.as_bytes();
    let mut i = 0usize;
    let mut out = Vec::new();
    while i < bytes.len() {
        let b = bytes[i];
        if b.is_ascii_whitespace() {
            i += 1;
            continue;
        }
        if b == b'(' {
            out.push(XryTok::LParen);
            i += 1;
        } else if b == b')' {
            out.push(XryTok::RParen);
            i += 1;
        } else if b == b'.' {
            out.push(XryTok::Dot);
            i += 1;
        } else if b == b'=' && bytes.get(i + 1) == Some(&b'=') {
            out.push(XryTok::EqEq);
            i += 2;
        } else if b == b'!' && bytes.get(i + 1) == Some(&b'=') {
            out.push(XryTok::NotEq);
            i += 2;
        } else if b == b'<' && bytes.get(i + 1) == Some(&b'-') && bytes.get(i + 2) == Some(&b'>') {
            out.push(XryTok::Iff);
            i += 3;
        } else if b == b'-' && bytes.get(i + 1) == Some(&b'>') {
            out.push(XryTok::Imp);
            i += 2;
        } else if b == b'<' && bytes.get(i + 1) == Some(&b'=') {
            out.push(XryTok::LtEq);
            i += 2;
        } else if b == b'<' {
            out.push(XryTok::Lt);
            i += 1;
        } else if b == b'>' && bytes.get(i + 1) == Some(&b'=') {
            out.push(XryTok::GtEq);
            i += 2;
        } else if b == b'>' {
            out.push(XryTok::Gt);
            i += 1;
        } else if b.is_ascii_digit() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            let num = text[start..i]
                .parse::<i64>()
                .map_err(|_| format!("invalid integer literal in lowered .xry: {}", &text[start..i]))?;
            out.push(XryTok::Int(num));
        } else if b.is_ascii_alphabetic() || b == b'_' {
            let start = i;
            while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
            }
            out.push(XryTok::Ident(text[start..i].to_string()));
        } else {
            return Err(format!("unexpected character {:?} in lowered .xry expression", b as char));
        }
    }
    Ok(out)
}

struct XryExprParser<'a> {
    toks: Vec<XryTok>,
    pos: usize,
    kinds: &'a HashMap<String, VarKind>,
}

impl<'a> XryExprParser<'a> {
    fn peek(&self) -> Option<&XryTok> {
        self.toks.get(self.pos)
    }

    fn take(&mut self) -> Option<XryTok> {
        let tok = self.toks.get(self.pos).cloned()?;
        self.pos += 1;
        Some(tok)
    }

    fn parse_full(&mut self) -> Result<BoolExpr, String> {
        let expr = self.parse_iff()?;
        if let Some(rem) = self.peek() {
            return Err(format!("unexpected trailing token in lowered .xry expression: {rem:?}"));
        }
        Ok(expr)
    }

    fn parse_iff(&mut self) -> Result<BoolExpr, String> {
        let mut lhs = self.parse_imp()?;
        while matches!(self.peek(), Some(XryTok::Iff)) {
            self.pos += 1;
            let rhs = self.parse_imp()?;
            lhs = BoolExpr::Iff(Box::new(lhs), Box::new(rhs));
        }
        Ok(lhs)
    }

    fn parse_imp(&mut self) -> Result<BoolExpr, String> {
        let lhs = self.parse_or()?;
        if matches!(self.peek(), Some(XryTok::Imp)) {
            self.pos += 1;
            let rhs = self.parse_imp()?;
            return Ok(BoolExpr::Imp(Box::new(lhs), Box::new(rhs)));
        }
        Ok(lhs)
    }

    fn parse_or(&mut self) -> Result<BoolExpr, String> {
        let mut items = vec![self.parse_and()?];
        while matches!(self.peek(), Some(XryTok::Ident(s)) if s == "or") {
            self.pos += 1;
            items.push(self.parse_and()?);
        }
        if items.len() == 1 {
            items.pop().ok_or_else(|| "empty disjunction".to_string())
        } else {
            Ok(BoolExpr::Or(items))
        }
    }

    fn parse_and(&mut self) -> Result<BoolExpr, String> {
        let mut items = vec![self.parse_unary()?];
        while matches!(self.peek(), Some(XryTok::Ident(s)) if s == "and") {
            self.pos += 1;
            items.push(self.parse_unary()?);
        }
        if items.len() == 1 {
            items.pop().ok_or_else(|| "empty conjunction".to_string())
        } else {
            Ok(BoolExpr::And(items))
        }
    }

    fn parse_unary(&mut self) -> Result<BoolExpr, String> {
        if matches!(self.peek(), Some(XryTok::Ident(s)) if s == "not") {
            self.pos += 1;
            let inner = self.parse_unary()?;
            return match inner {
                BoolExpr::BoolRef {
                    name,
                    positive,
                    is_next,
                } => Ok(BoolExpr::BoolRef {
                    name,
                    positive: !positive,
                    is_next,
                }),
                other => Ok(BoolExpr::Not(Box::new(other))),
            };
        }
        self.parse_atom()
    }

    fn parse_atom(&mut self) -> Result<BoolExpr, String> {
        match self.take() {
            Some(XryTok::LParen) => {
                let inner = self.parse_iff()?;
                if !matches!(self.take(), Some(XryTok::RParen)) {
                    return Err("unclosed '(' in lowered .xry expression".to_string());
                }
                Ok(inner)
            }
            Some(XryTok::Ident(s)) if s == "true" => Ok(BoolExpr::Const(true)),
            Some(XryTok::Ident(s)) if s == "false" => Ok(BoolExpr::Const(false)),
            Some(XryTok::Ident(first)) => {
                let (name, is_next) = if first == "next" {
                    if !matches!(self.take(), Some(XryTok::Dot)) {
                        return Err("expected '.' after `next` in lowered .xry expression".to_string());
                    }
                    match self.take() {
                        Some(XryTok::Ident(var_name)) => (var_name, true),
                        other => {
                            return Err(format!(
                                "expected variable name after `next.` in lowered .xry, got {other:?}"
                            ))
                        }
                    }
                } else {
                    (first, false)
                };

                let kind = self
                    .kinds
                    .get(&name)
                    .copied()
                    .ok_or_else(|| format!("undeclared variable `{name}` in lowered .xry"))?;

                match self.peek() {
                    Some(
                        XryTok::EqEq
                        | XryTok::NotEq
                        | XryTok::Lt
                        | XryTok::LtEq
                        | XryTok::Gt
                        | XryTok::GtEq,
                    ) => {
                        let cmp_tok = self.take().ok_or_else(|| "missing comparison op".to_string())?;
                        match kind {
                            VarKind::Int | VarKind::Counter => {
                                let op = match cmp_tok {
                                    XryTok::EqEq => "==",
                                    XryTok::NotEq => "!=",
                                    XryTok::Lt => "<",
                                    XryTok::LtEq => "<=",
                                    XryTok::Gt => ">",
                                    XryTok::GtEq => ">=",
                                    _ => return Err("invalid int comparison operator".to_string()),
                                };
                                let rhs_val = match self.take() {
                                    Some(XryTok::Int(v)) => v,
                                    other => {
                                        return Err(format!(
                                            "expected integer literal on rhs of `{name} {op}`, got {other:?}"
                                        ))
                                    }
                                };
                                Ok(BoolExpr::IntCmp {
                                    op: op.to_string(),
                                    lhs: IntExpr::Var { name, is_next },
                                    rhs: IntExpr::Const(rhs_val),
                                })
                            }
                            VarKind::Enum | VarKind::State | VarKind::Record => {
                                let positive = match cmp_tok {
                                    XryTok::EqEq => true,
                                    XryTok::NotEq => false,
                                    other => {
                                        return Err(format!(
                                            "unsupported enum comparison operator {other:?} on `{name}`"
                                        ))
                                    }
                                };
                                let value = match self.take() {
                                    Some(XryTok::Ident(v)) => v,
                                    other => {
                                        return Err(format!(
                                            "expected enum label on rhs of `{name}`, got {other:?}"
                                        ))
                                    }
                                };
                                Ok(BoolExpr::EnumEq {
                                    var: name,
                                    value,
                                    positive,
                                    is_next,
                                })
                            }
                            VarKind::Var | VarKind::Flag => Err(format!(
                                "unexpected comparison operator {cmp_tok:?} on boolean variable `{name}`"
                            )),
                        }
                    }
                    _ => {
                        if matches!(kind, VarKind::Var | VarKind::Flag) {
                            Ok(BoolExpr::BoolRef {
                                name,
                                positive: true,
                                is_next,
                            })
                        } else {
                            Err(format!(
                                "non-boolean variable `{name}` used as boolean atom in lowered .xry"
                            ))
                        }
                    }
                }
            }
            other => Err(format!("unexpected token in lowered .xry atom: {other:?}")),
        }
    }
}

fn parse_xry_expr(text: &str, kinds: &HashMap<String, VarKind>) -> Result<BoolExpr, String> {
    let toks = tokenize_xry_expr(text)?;
    let mut parser = XryExprParser {
        toks,
        pos: 0,
        kinds,
    };
    parser.parse_full()
}

fn parse_translated_xry(xry_text: &str) -> Result<DeclarativeSpec, String> {
    let mut mode = String::new();
    let mut steps: Option<usize> = None;
    let mut decls: Vec<VarDecl> = Vec::new();
    let mut decl_idx_by_domain: HashMap<String, usize> = HashMap::new();
    let mut kinds: HashMap<String, VarKind> = HashMap::new();
    let mut inits: Vec<BoolExpr> = Vec::new();
    let mut assumes: Vec<BoolExpr> = Vec::new();
    let mut raw_trans: Vec<BoolExpr> = Vec::new();
    let mut actions: Vec<ActionDef> = Vec::new();
    let mut forbids: Vec<BoolExpr> = Vec::new();
    let mut saw_trans_false = false;

    for raw in xry_text.lines() {
        let line = raw.trim();
        if line.is_empty() {
            continue;
        }
        if let Some(rest) = line.strip_prefix("mode ") {
            mode = rest.trim().to_string();
        } else if let Some(rest) = line.strip_prefix("steps ") {
            let n = rest
                .trim()
                .parse::<usize>()
                .map_err(|_| format!("invalid steps value in lowered .xry: {rest}"))?;
            steps = Some(n);
        } else if let Some(rest) = line.strip_prefix("int ") {
            let mut parts = rest.split_whitespace();
            let name = parts
                .next()
                .ok_or_else(|| format!("missing int name in lowered .xry: {line}"))?;
            let range = parts
                .next()
                .ok_or_else(|| format!("missing int range in lowered .xry: {line}"))?;
            let (lo_s, hi_s) = range
                .split_once("..")
                .ok_or_else(|| format!("invalid int range in lowered .xry: {range}"))?;
            let lo = lo_s
                .parse::<i64>()
                .map_err(|_| format!("invalid int lower bound: {lo_s}"))?;
            let hi = hi_s
                .parse::<i64>()
                .map_err(|_| format!("invalid int upper bound: {hi_s}"))?;
            if hi < lo {
                return Err(format!("invalid int range {lo}..{hi} in lowered .xry"));
            }
            let idx = decls.len();
            decl_idx_by_domain.insert(name.to_string(), idx);
            kinds.insert(name.to_string(), VarKind::Int);
            decls.push(VarDecl {
                domain_name: name.to_string(),
                xry_name: name.to_string(),
                kind: VarKind::Int,
                values: VarValues::Ints((lo..=hi).collect()),
                xry_values: VarValues::Empty,
                is_internal: false,
                is_container_internal: false,
                display_name: var_display_name(name, &[]),
            });
        } else if let Some(rest) = line.strip_prefix("enum ") {
            let (name_part, vals_part) = rest
                .split_once('=')
                .ok_or_else(|| format!("invalid enum declaration in lowered .xry: {line}"))?;
            let name = name_part.trim();
            let vals: Vec<String> = vals_part
                .split('|')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .collect();
            if name.is_empty() || vals.is_empty() {
                return Err(format!("empty enum declaration in lowered .xry: {line}"));
            }
            let idx = decls.len();
            decl_idx_by_domain.insert(name.to_string(), idx);
            kinds.insert(name.to_string(), VarKind::Enum);
            decls.push(VarDecl {
                domain_name: name.to_string(),
                xry_name: name.to_string(),
                kind: VarKind::Enum,
                values: VarValues::Strings(vals.clone()),
                xry_values: VarValues::Strings(vals),
                is_internal: false,
                is_container_internal: false,
                display_name: var_display_name(name, &[]),
            });
        } else if let Some(rest) = line.strip_prefix("var ") {
            let name = rest.trim();
            if name.is_empty() {
                return Err(format!("empty var declaration in lowered .xry: {line}"));
            }
            let idx = decls.len();
            decl_idx_by_domain.insert(name.to_string(), idx);
            kinds.insert(name.to_string(), VarKind::Var);
            decls.push(VarDecl {
                domain_name: name.to_string(),
                xry_name: name.to_string(),
                kind: VarKind::Var,
                values: VarValues::Empty,
                xry_values: VarValues::Empty,
                is_internal: false,
                is_container_internal: false,
                display_name: var_display_name(name, &[]),
            });
        } else if let Some(rest) = line.strip_prefix("init ") {
            inits.push(parse_xry_expr(rest, &kinds)?);
        } else if let Some(rest) = line.strip_prefix("rule ") {
            assumes.push(parse_xry_expr(rest, &kinds)?);
        } else if let Some(rest) = line.strip_prefix("trans ") {
            let expr = rest.trim();
            if expr == "false" {
                saw_trans_false = true;
            } else {
                raw_trans.push(parse_xry_expr(expr, &kinds)?);
            }
        } else if let Some(rest) = line.strip_prefix("action ") {
            let (name_part, body) = rest
                .split_once(':')
                .ok_or_else(|| format!("invalid action header in lowered .xry: {line}"))?;
            let (guard_s, eff_s) = body
                .split_once("=>")
                .ok_or_else(|| format!("invalid action arrow in lowered .xry: {line}"))?;
            let xry_name = name_part.trim().to_string();
            let guard = parse_xry_expr(guard_s, &kinds)?;
            let effect = parse_xry_expr(eff_s, &kinds)?;
            // Keep `modified` and `sym_writes` empty so `emit_xry_checked` matches `translator.rs` auto-framing.
            actions.push(ActionDef {
                label: xry_name.clone(),
                xry_name,
                guard,
                effect,
                modified: Vec::new(),
                sym_writes: Vec::new(),
                is_stutter: false,
            });
        } else if let Some(rest) = line.strip_prefix("forbid ") {
            forbids.push(parse_xry_expr(rest, &kinds)?);
        } else {
            return Err(format!("unexpected directive in lowered .xry: {line}"));
        }
    }

    if mode != "bmc" {
        return Err(format!("expected `mode bmc` in lowered .xry, got `{mode}`"));
    }
    let steps = steps.ok_or_else(|| "missing `steps` directive in lowered .xry".to_string())?;
    if saw_trans_false && !actions.is_empty() {
        return Err("unexpected `trans false` alongside actions in lowered .xry".to_string());
    }

    Ok(DeclarativeSpec {
        schema_name: SQL_MIGRATION_DOMAIN_NAME.to_string(),
        mode,
        steps,
        decls,
        decl_idx_by_domain,
        pools: HashMap::new(),
        queues: HashMap::new(),
        bags: HashMap::new(),
        maps: HashMap::new(),
        structs: HashMap::new(),
        states: Vec::new(),
        initial_state: None,
        roles: Vec::new(),
        users: Vec::new(),
        records: Vec::new(),
        inits,
        assumes,
        raw_trans,
        actions,
        sequences: Vec::new(),
        forbids,
        eventuallies: Vec::new(),
        always_eventuallies: Vec::new(),
        fairs: Vec::new(),
        weak_fairs: Vec::new(),
        strong_fairs: Vec::new(),
        used_macros: Vec::new(),
        used_expr_macros: Vec::new(),
        used_effect_macros: Vec::new(),
        used_step_macros: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// Path A: Self-contained `.sqlm` metadata & mutant scanner (zero ref imports)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
enum STokKind {
    Arrow,
    LBrace,
    RBrace,
    LBrack,
    RBrack,
    LParen,
    RParen,
    Comma,
    Colon,
    Dot,
    Bang,
    Semi,
    Int(usize),
    Ident(String),
    Nl,
}

#[derive(Debug, Clone)]
struct STok {
    kind: STokKind,
    line: usize,
    col_start: usize,
    col_end: usize,
}

fn strip_comment_preserve_len(raw: &str) -> &str {
    let bytes = raw.as_bytes();
    for i in 0..bytes.len() {
        if bytes[i] == b'#' {
            return &raw[..i];
        }
        if bytes[i] == b'-' && bytes.get(i + 1) == Some(&b'-') {
            return &raw[..i];
        }
    }
    raw
}

fn lex_sqlm_spans(text: &str) -> Vec<STok> {
    let mut tokens = Vec::new();
    for (idx, mut raw) in text.split('\n').enumerate() {
        let line = idx + 1;
        if let Some(stripped) = raw.strip_suffix('\r') {
            raw = stripped;
        }
        let clean = strip_comment_preserve_len(raw);
        let bytes = clean.as_bytes();
        let mut i = 0usize;
        let mut had_tok = false;
        while i < bytes.len() {
            let b = bytes[i];
            if b == b' ' || b == b'\t' {
                i += 1;
                continue;
            }
            let start = i;
            let kind = if b == b'-' && bytes.get(i + 1) == Some(&b'>') {
                i += 2;
                STokKind::Arrow
            } else {
                match b {
                    b'{' => {
                        i += 1;
                        STokKind::LBrace
                    }
                    b'}' => {
                        i += 1;
                        STokKind::RBrace
                    }
                    b'[' => {
                        i += 1;
                        STokKind::LBrack
                    }
                    b']' => {
                        i += 1;
                        STokKind::RBrack
                    }
                    b'(' => {
                        i += 1;
                        STokKind::LParen
                    }
                    b')' => {
                        i += 1;
                        STokKind::RParen
                    }
                    b',' => {
                        i += 1;
                        STokKind::Comma
                    }
                    b':' => {
                        i += 1;
                        STokKind::Colon
                    }
                    b'.' => {
                        i += 1;
                        STokKind::Dot
                    }
                    b'!' => {
                        i += 1;
                        STokKind::Bang
                    }
                    b';' => {
                        i += 1;
                        STokKind::Semi
                    }
                    b'0'..=b'9' => {
                        while i < bytes.len() && bytes[i].is_ascii_digit() {
                            i += 1;
                        }
                        let val = clean[start..i].parse::<usize>().unwrap_or(0);
                        STokKind::Int(val)
                    }
                    b'A'..=b'Z' | b'a'..=b'z' | b'_' => {
                        while i < bytes.len()
                            && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_')
                        {
                            i += 1;
                        }
                        STokKind::Ident(clean[start..i].to_string())
                    }
                    _ => {
                        i += 1;
                        continue;
                    }
                }
            };
            tokens.push(STok {
                kind,
                line,
                col_start: start,
                col_end: i,
            });
            had_tok = true;
        }
        if had_tok {
            tokens.push(STok {
                kind: STokKind::Nl,
                line,
                col_start: clean.len(),
                col_end: clean.len(),
            });
        }
    }
    tokens
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct FkMeta {
    ct: String,
    fkc: String,
    pt: String,
    pc: String,
    on_delete: String,
}

#[derive(Debug, Clone)]
struct StepMeta {
    idx: usize,
    op: String,
    line_no: usize,
    rolling_deploy_line: Option<usize>,
    table: String,
    col: String,
    new_col: String,
    parent_table: String,
    parent_col: String,
    on_delete: String,
    r1: String,
    r2: String,
}

#[derive(Debug, Clone)]
struct FlagSpan {
    flag: &'static str,
    line_no: usize,
    col_start: usize,
    col_end: usize,
}

#[derive(Debug, Clone)]
struct SpanRef {
    line_no: usize,
    col_start: usize,
    col_end: usize,
}

#[derive(Debug, Clone)]
struct SqlmMetadata {
    dialect: String,
    tables: Vec<(String, usize)>,
    releases: BTreeMap<String, usize>,
    has_migration: bool,
    migration_kw_span: Option<SpanRef>,
    allow_rollback_span: Option<SpanRef>,
    steps: Vec<StepMeta>,
    fk_universe: Vec<FkMeta>,
    flag_spans: Vec<FlagSpan>,
    assume_lines: Vec<(usize, SpanRef, SpanRef)>,
    checks: Vec<(String, usize)>,
}

struct MetaCursor {
    toks: Vec<STok>,
    pos: usize,
}

impl MetaCursor {
    fn peek(&self) -> Option<&STok> {
        self.toks.get(self.pos)
    }

    fn take(&mut self) -> Option<STok> {
        let t = self.toks.get(self.pos).cloned()?;
        self.pos += 1;
        Some(t)
    }

    fn skip_nls(&mut self) {
        while matches!(self.peek().map(|t| &t.kind), Some(STokKind::Nl)) {
            self.pos += 1;
        }
    }

    fn skip_seps(&mut self) {
        while matches!(
            self.peek().map(|t| &t.kind),
            Some(STokKind::Nl | STokKind::Semi)
        ) {
            self.pos += 1;
        }
    }

    fn at_stmt_end(&self) -> bool {
        matches!(
            self.peek().map(|t| &t.kind),
            None | Some(STokKind::Nl | STokKind::Semi | STokKind::RBrace)
        )
    }

    fn take_ident(&mut self) -> Result<(String, STok), String> {
        match self.take() {
            Some(t) => match t.kind.clone() {
                STokKind::Ident(s) => Ok((s, t)),
                _ => Err(format!("sql_migration metadata line {}: expected identifier", t.line)),
            },
            None => Err("sql_migration metadata: unexpected EOF".to_string()),
        }
    }

    fn take_col_ref(&mut self) -> Result<(String, String, usize), String> {
        let (t, ttok) = self.take_ident()?;
        if !matches!(self.take().map(|x| x.kind), Some(STokKind::Dot)) {
            return Err(format!("sql_migration metadata line {}: expected '.'", ttok.line));
        }
        let (c, _) = self.take_ident()?;
        Ok((t, c, ttok.line))
    }

    fn consume_stmt_end(&mut self) {
        if matches!(
            self.peek().map(|t| &t.kind),
            Some(STokKind::Nl | STokKind::Semi)
        ) {
            self.pos += 1;
        }
    }
}

fn scan_sqlm_metadata(text: &str) -> Result<SqlmMetadata, String> {
    let mut cur = MetaCursor {
        toks: lex_sqlm_spans(text),
        pos: 0,
    };
    let mut dialect = "postgres".to_string();
    let mut tables: Vec<(String, usize)> = Vec::new();
    let mut releases: BTreeMap<String, usize> = BTreeMap::new();
    let mut has_migration = false;
    let mut migration_kw_span: Option<SpanRef> = None;
    let mut allow_rollback_span: Option<SpanRef> = None;
    let mut steps: Vec<StepMeta> = Vec::new();
    let mut table_fks: Vec<FkMeta> = Vec::new();
    let mut migration_fks: Vec<FkMeta> = Vec::new();
    let mut flag_spans: Vec<FlagSpan> = Vec::new();
    let mut assume_lines: Vec<(usize, SpanRef, SpanRef)> = Vec::new();
    let mut checks: Vec<(String, usize)> = Vec::new();

    cur.skip_seps();
    while cur.peek().is_some() {
        let (kw, kw_tok) = cur.take_ident()?;
        match kw.as_str() {
            "dialect" => {
                let (dval, _) = cur.take_ident()?;
                dialect = dval;
                cur.consume_stmt_end();
            }
            "horizon" | "initial_release" => {
                let _ = cur.take();
                cur.consume_stmt_end();
            }
            "table" => {
                let (tname, ttok) = cur.take_ident()?;
                tables.push((tname.clone(), ttok.line));
                cur.skip_nls();
                if !matches!(cur.take().map(|t| t.kind), Some(STokKind::LBrace)) {
                    return Err(format!("sql_migration metadata line {}: expected '{{'", ttok.line));
                }
                cur.skip_seps();
                while let Some(tok) = cur.peek() {
                    if matches!(tok.kind, STokKind::RBrace) {
                        cur.pos += 1;
                        break;
                    }
                    let (tkw, _) = cur.take_ident()?;
                    if tkw == "fk" {
                        let (fkc, _) = cur.take_ident()?;
                        let _ = cur.take(); // ->
                        let (pt, pc, _) = cur.take_col_ref()?;
                        let mut od = "restrict".to_string();
                        if !cur.at_stmt_end() {
                            let (od_kw, _) = cur.take_ident()?;
                            if od_kw == "on_delete" {
                                let (od_val, _) = cur.take_ident()?;
                                od = od_val;
                            }
                        }
                        let edge = FkMeta {
                            ct: tname.clone(),
                            fkc,
                            pt,
                            pc,
                            on_delete: od,
                        };
                        if !table_fks.contains(&edge) {
                            table_fks.push(edge);
                        }
                    } else {
                        while !cur.at_stmt_end() {
                            let _ = cur.take();
                        }
                    }
                    cur.consume_stmt_end();
                    cur.skip_seps();
                }
                cur.consume_stmt_end();
            }
            "release" => {
                let (rname, rtok) = cur.take_ident()?;
                releases.insert(rname, rtok.line);
                cur.skip_nls();
                if !matches!(cur.take().map(|t| t.kind), Some(STokKind::LBrace)) {
                    return Err(format!("sql_migration metadata line {}: expected '{{'", rtok.line));
                }
                let mut depth = 1usize;
                while let Some(t) = cur.take() {
                    match t.kind {
                        STokKind::LBrace => depth += 1,
                        STokKind::RBrace => {
                            depth -= 1;
                            if depth == 0 {
                                break;
                            }
                        }
                        _ => {}
                    }
                }
                cur.consume_stmt_end();
            }
            "migration" => {
                has_migration = true;
                migration_kw_span = Some(SpanRef {
                    line_no: kw_tok.line,
                    col_start: kw_tok.col_start,
                    col_end: kw_tok.col_end,
                });
                cur.skip_nls();
                if matches!(cur.peek().map(|t| &t.kind), Some(STokKind::Ident(_))) {
                    let (opt, opt_tok) = cur.take_ident()?;
                    if opt == "allow_rollback" {
                        allow_rollback_span = Some(SpanRef {
                            line_no: opt_tok.line,
                            col_start: opt_tok.col_start,
                            col_end: opt_tok.col_end,
                        });
                    }
                    cur.skip_nls();
                }
                if !matches!(cur.take().map(|t| t.kind), Some(STokKind::LBrace)) {
                    return Err(format!("sql_migration metadata line {}: expected '{{'", kw_tok.line));
                }
                cur.skip_seps();
                while let Some(tok) = cur.peek() {
                    if matches!(tok.kind, STokKind::RBrace) {
                        cur.pos += 1;
                        break;
                    }
                    let (op, op_tok) = cur.take_ident()?;
                    match op.as_str() {
                        "add_fk" => {
                            let (t, c, _) = cur.take_col_ref()?;
                            let _ = cur.take(); // ->
                            let (pt, pc, _) = cur.take_col_ref()?;
                            let mut od = "restrict".to_string();
                            while !cur.at_stmt_end() {
                                let (m, mtok) = cur.take_ident()?;
                                match m.as_str() {
                                    "on_delete" => {
                                        let (v, _) = cur.take_ident()?;
                                        od = v;
                                    }
                                    "not_valid" => flag_spans.push(FlagSpan {
                                        flag: "not_valid",
                                        line_no: mtok.line,
                                        col_start: mtok.col_start,
                                        col_end: mtok.col_end,
                                    }),
                                    "lock_none" => flag_spans.push(FlagSpan {
                                        flag: "lock_none",
                                        line_no: mtok.line,
                                        col_start: mtok.col_start,
                                        col_end: mtok.col_end,
                                    }),
                                    _ => {}
                                }
                            }
                            let edge = FkMeta {
                                ct: t.clone(),
                                fkc: c.clone(),
                                pt: pt.clone(),
                                pc: pc.clone(),
                                on_delete: od.clone(),
                            };
                            if !migration_fks.contains(&edge) {
                                migration_fks.push(edge);
                            }
                            steps.push(StepMeta {
                                idx: steps.len(),
                                op,
                                line_no: op_tok.line,
                                rolling_deploy_line: None,
                                table: t,
                                col: c,
                                new_col: String::new(),
                                parent_table: pt,
                                parent_col: pc,
                                on_delete: od,
                                r1: String::new(),
                                r2: String::new(),
                            });
                        }
                        "rename_column" => {
                            let (t, c, _) = cur.take_col_ref()?;
                            let _ = cur.take(); // ->
                            let (first, _) = cur.take_ident()?;
                            let new_col = if matches!(cur.peek().map(|x| &x.kind), Some(STokKind::Dot)) {
                                cur.pos += 1;
                                let (second, _) = cur.take_ident()?;
                                second
                            } else {
                                first
                            };
                            while !cur.at_stmt_end() {
                                let _ = cur.take();
                            }
                            steps.push(StepMeta {
                                idx: steps.len(),
                                op,
                                line_no: op_tok.line,
                                rolling_deploy_line: None,
                                table: t,
                                col: c,
                                new_col,
                                parent_table: String::new(),
                                parent_col: String::new(),
                                on_delete: String::new(),
                                r1: String::new(),
                                r2: String::new(),
                            });
                        }
                        "rolling_deploy" | "start_deploy" | "complete_deploy" => {
                            let (r1, _) = cur.take_ident()?;
                            let _ = cur.take(); // ->
                            let (r2, _) = cur.take_ident()?;
                            if op == "rolling_deploy"
                                && matches!(cur.peek().map(|t| &t.kind), Some(STokKind::LParen))
                            {
                                let mut depth = 0usize;
                                while let Some(t) = cur.take() {
                                    match t.kind {
                                        STokKind::LParen => depth += 1,
                                        STokKind::RParen => {
                                            depth = depth.saturating_sub(1);
                                            if depth == 0 {
                                                break;
                                            }
                                        }
                                        _ => {}
                                    }
                                }
                            }
                            while !cur.at_stmt_end() {
                                let _ = cur.take();
                            }
                            if op == "rolling_deploy" {
                                steps.push(StepMeta {
                                    idx: steps.len(),
                                    op: "start_deploy".to_string(),
                                    line_no: op_tok.line,
                                    rolling_deploy_line: Some(op_tok.line),
                                    table: String::new(),
                                    col: String::new(),
                                    new_col: String::new(),
                                    parent_table: String::new(),
                                    parent_col: String::new(),
                                    on_delete: String::new(),
                                    r1: r1.clone(),
                                    r2: r2.clone(),
                                });
                                steps.push(StepMeta {
                                    idx: steps.len(),
                                    op: "complete_deploy".to_string(),
                                    line_no: op_tok.line,
                                    rolling_deploy_line: Some(op_tok.line),
                                    table: String::new(),
                                    col: String::new(),
                                    new_col: String::new(),
                                    parent_table: String::new(),
                                    parent_col: String::new(),
                                    on_delete: String::new(),
                                    r1,
                                    r2,
                                });
                            } else {
                                steps.push(StepMeta {
                                    idx: steps.len(),
                                    op,
                                    line_no: op_tok.line,
                                    rolling_deploy_line: None,
                                    table: String::new(),
                                    col: String::new(),
                                    new_col: String::new(),
                                    parent_table: String::new(),
                                    parent_col: String::new(),
                                    on_delete: String::new(),
                                    r1,
                                    r2,
                                });
                            }
                        }
                        _ => {
                            let (t, c, _) = cur.take_col_ref()?;
                            while !cur.at_stmt_end() {
                                if let Some(STok {
                                    kind: STokKind::Ident(m),
                                    line,
                                    col_start,
                                    col_end,
                                }) = cur.take()
                                {
                                    if op == "add_check_not_null" && m == "not_valid" {
                                        flag_spans.push(FlagSpan {
                                            flag: "not_valid",
                                            line_no: line,
                                            col_start,
                                            col_end,
                                        });
                                    } else if op == "create_index" && m == "concurrently" {
                                        flag_spans.push(FlagSpan {
                                            flag: "concurrently",
                                            line_no: line,
                                            col_start,
                                            col_end,
                                        });
                                    } else if (op == "set_not_null" || op == "create_index")
                                        && m == "lock_none"
                                    {
                                        flag_spans.push(FlagSpan {
                                            flag: "lock_none",
                                            line_no: line,
                                            col_start,
                                            col_end,
                                        });
                                    }
                                }
                            }
                            steps.push(StepMeta {
                                idx: steps.len(),
                                op,
                                line_no: op_tok.line,
                                rolling_deploy_line: None,
                                table: t,
                                col: c,
                                new_col: String::new(),
                                parent_table: String::new(),
                                parent_col: String::new(),
                                on_delete: String::new(),
                                r1: String::new(),
                                r2: String::new(),
                            });
                        }
                    }
                    cur.consume_stmt_end();
                    cur.skip_seps();
                }
                cur.consume_stmt_end();
            }
            "assume" => {
                let start = SpanRef {
                    line_no: kw_tok.line,
                    col_start: kw_tok.col_start,
                    col_end: kw_tok.col_end,
                };
                let mut end = start.clone();
                let mut depth = 0usize;
                while let Some(tok) = cur.peek() {
                    match &tok.kind {
                        STokKind::Nl if depth > 0 => {
                            cur.pos += 1;
                        }
                        STokKind::Nl | STokKind::Semi | STokKind::RBrace if depth == 0 => {
                            break;
                        }
                        STokKind::LParen => {
                            let Some(t) = cur.take() else {
                                break;
                            };
                            depth += 1;
                            end = SpanRef {
                                line_no: t.line,
                                col_start: t.col_start,
                                col_end: t.col_end,
                            };
                        }
                        STokKind::RParen => {
                            let Some(t) = cur.take() else {
                                break;
                            };
                            depth = depth.saturating_sub(1);
                            end = SpanRef {
                                line_no: t.line,
                                col_start: t.col_start,
                                col_end: t.col_end,
                            };
                            if depth == 0
                                && matches!(
                                    cur.peek().map(|n| &n.kind),
                                    Some(STokKind::Ident(s)) if s == "and"
                                )
                            {
                                if let Some(and_tok) = cur.take() {
                                    end = SpanRef {
                                        line_no: and_tok.line,
                                        col_start: and_tok.col_start,
                                        col_end: and_tok.col_end,
                                    };
                                }
                                cur.skip_nls();
                            }
                        }
                        _ => {
                            let Some(t) = cur.take() else {
                                break;
                            };
                            end = SpanRef {
                                line_no: t.line,
                                col_start: t.col_start,
                                col_end: t.col_end,
                            };
                        }
                    }
                }
                assume_lines.push((kw_tok.line, start, end));
                cur.consume_stmt_end();
            }
            "check" => {
                while !cur.at_stmt_end() {
                    match cur.take() {
                        Some(STok {
                            kind: STokKind::Ident(pol),
                            line,
                            ..
                        }) => {
                            checks.push((pol, line));
                        }
                        Some(STok {
                            kind: STokKind::Comma,
                            ..
                        }) => {
                            cur.skip_nls();
                        }
                        _ => {}
                    }
                }
                cur.consume_stmt_end();
            }
            _ => {
                while !cur.at_stmt_end() {
                    let _ = cur.take();
                }
                cur.consume_stmt_end();
            }
        }
        cur.skip_seps();
    }

    // Match translator.rs ordering: all table-declared FKs first, then migration `add_fk` steps.
    let mut fk_universe: Vec<FkMeta> = table_fks;
    for edge in migration_fks {
        if !fk_universe.contains(&edge) {
            fk_universe.push(edge);
        }
    }

    // Mirror translator.rs `rename_column` fixpoint so `fk_act_<k>` / `fk_val_<k>` indices match.
    let mut changed = true;
    while changed {
        changed = false;
        for step in &steps {
            if step.op != "rename_column" {
                continue;
            }
            let snap = fk_universe.clone();
            for e in snap {
                if e.ct == step.table && e.fkc == step.col {
                    let derived = FkMeta {
                        ct: step.table.clone(),
                        fkc: step.new_col.clone(),
                        pt: e.pt,
                        pc: e.pc,
                        on_delete: e.on_delete,
                    };
                    if !fk_universe.contains(&derived) {
                        fk_universe.push(derived);
                        changed = true;
                    }
                }
            }
        }
    }

    Ok(SqlmMetadata {
        dialect,
        tables,
        releases,
        has_migration,
        migration_kw_span,
        allow_rollback_span,
        steps,
        fk_universe,
        flag_spans,
        assume_lines,
        checks,
    })
}

// ---------------------------------------------------------------------------
// Display-name, origin, group, and annotated_dsl construction
// ---------------------------------------------------------------------------

fn split_len_prefixed_pair(rest: &str) -> Option<(&str, &str)> {
    let (len_s, tail) = rest.split_once('_')?;
    let len = len_s.parse::<usize>().ok()?;
    if tail.len() < len + 2 {
        return None;
    }
    let first = tail.get(..len)?;
    let sep = tail.get(len..len + 2)?;
    if sep != "__" {
        return None;
    }
    let second = tail.get(len + 2..)?;
    Some((first, second))
}

fn var_display_name(xry_name: &str, fk_universe: &[FkMeta]) -> Option<String> {
    if xry_name == "mig_pc" {
        return Some("migration.pc".to_string());
    }
    if xry_name == "prev_rel" {
        return Some("migration.prev_release".to_string());
    }
    match xry_name {
        "err_rw" => return Some("policy.read_write_safety".to_string()),
        "err_null_constraint" => return Some("policy.backfill_safety".to_string()),
        "err_blocking_lock" => return Some("policy.zero_downtime_lock".to_string()),
        "err_fk_integrity" => return Some("policy.fk_integrity".to_string()),
        "err_soft_delete" => return Some("policy.soft_delete_integrity".to_string()),
        _ => {}
    }
    if let Some(rel) = xry_name.strip_prefix("rel_active_") {
        return Some(format!("release.{rel}.active"));
    }
    if let Some(tbl) = xry_name.strip_prefix("tbl_sd_") {
        return Some(format!("table.{tbl}.soft_deleted"));
    }
    for (short, long) in [
        ("col_ex_", "exists"),
        ("col_nn_", "not_null"),
        ("col_def_", "has_default"),
        ("col_uq_", "unique"),
        ("col_null_", "has_null"),
        ("col_chknn_", "check_not_null"),
        ("col_chkval_", "check_valid"),
    ] {
        if let Some(rest) = xry_name.strip_prefix(short) {
            if let Some((t, c)) = split_len_prefixed_pair(rest) {
                return Some(format!("{t}.{c}.{long}"));
            }
        }
    }
    if let Some(ks) = xry_name.strip_prefix("fk_act_") {
        if let Ok(k) = ks.parse::<usize>() {
            if let Some(e) = fk_universe.get(k) {
                return Some(format!(
                    "fk.{}.{}->{}.{}({}).active",
                    e.ct, e.fkc, e.pt, e.pc, e.on_delete
                ));
            }
        }
    }
    if let Some(ks) = xry_name.strip_prefix("fk_val_") {
        if let Ok(k) = ks.parse::<usize>() {
            if let Some(e) = fk_universe.get(k) {
                return Some(format!(
                    "fk.{}.{}->{}.{}({}).valid",
                    e.ct, e.fkc, e.pt, e.pc, e.on_delete
                ));
            }
        }
    }
    None
}

fn describe_step_meta(step: &StepMeta) -> String {
    match step.op.as_str() {
        "start_deploy" | "complete_deploy" => {
            format!("mig[{}]: {} {} -> {}", step.idx, step.op, step.r1, step.r2)
        }
        "rename_column" => format!(
            "mig[{}]: rename_column {}.{} -> {}",
            step.idx, step.table, step.col, step.new_col
        ),
        "add_fk" => format!(
            "mig[{}]: add_fk {}.{} -> {}.{} ({})",
            step.idx, step.table, step.col, step.parent_table, step.parent_col, step.on_delete
        ),
        op => format!("mig[{}]: {op} {}.{}", step.idx, step.table, step.col),
    }
}

fn classify_action(
    xry_name: &str,
    meta: &SqlmMetadata,
    source_name: &str,
) -> (String, MetaRole, String, Vec<String>) {
    if let Some(idx_s) = xry_name.strip_prefix("act_mig_") {
        if let Ok(idx) = idx_s.parse::<usize>() {
            if let Some(step) = meta.steps.get(idx) {
                let display = describe_step_meta(step);
                let group = if let Some(rd_line) = step.rolling_deploy_line {
                    format!("mig:rolling_deploy:{rd_line}")
                } else {
                    format!("mig:{idx}:{}", step.op)
                };
                return (
                    display,
                    MetaRole::User,
                    group,
                    vec![format!("{source_name}:{}", step.line_no)],
                );
            }
        }
    }
    if let Some(r) = xry_name.strip_prefix("act_read_") {
        let ln = meta.releases.get(r).copied().unwrap_or(1);
        return (
            format!("app_read({r})"),
            MetaRole::Synthetic,
            format!("release:{r}:read"),
            vec![format!("{source_name}:{ln}")],
        );
    }
    if let Some(r) = xry_name.strip_prefix("act_write_") {
        let ln = meta.releases.get(r).copied().unwrap_or(1);
        return (
            format!("app_write({r})"),
            MetaRole::Synthetic,
            format!("release:{r}:write"),
            vec![format!("{source_name}:{ln}")],
        );
    }
    if let Some(rest) = xry_name.strip_prefix("act_sdel_") {
        if let Some((r, t)) = split_len_prefixed_pair(rest) {
            let ln = meta.releases.get(r).copied().unwrap_or(1);
            return (
                format!("app_soft_delete({r}, {t})"),
                MetaRole::Synthetic,
                format!("release:{r}:soft_delete:{t}"),
                vec![format!("{source_name}:{ln}")],
            );
        }
    }
    if let Some(rest) = xry_name.strip_prefix("act_hdel_") {
        if let Some((r, t)) = split_len_prefixed_pair(rest) {
            let ln = meta.releases.get(r).copied().unwrap_or(1);
            return (
                format!("app_hard_delete({r}, {t})"),
                MetaRole::Synthetic,
                format!("release:{r}:hard_delete:{t}"),
                vec![format!("{source_name}:{ln}")],
            );
        }
    }
    if xry_name == "act_rollback" {
        let ln = meta
            .migration_kw_span
            .as_ref()
            .map(|s| s.line_no)
            .unwrap_or(1);
        return (
            "rollback_release".to_string(),
            MetaRole::Synthetic,
            "migration:rollback".to_string(),
            vec![format!("{source_name}:{ln}")],
        );
    }
    (
        xry_name.to_string(),
        MetaRole::Synthetic,
        format!("action:{xry_name}"),
        vec![format!("{source_name}:1")],
    )
}

fn build_bundle(
    mut decl: DeclarativeSpec,
    meta: &SqlmMetadata,
    source_name: &str,
) -> LoweredDomainBundle {
    let mut vars = Vec::with_capacity(decl.decls.len());
    for d in &mut decl.decls {
        let disp = var_display_name(&d.xry_name, &meta.fk_universe);
        d.display_name = disp.clone();
        let value_labels = if d.xry_name == "prev_rel" {
            match &d.values {
                VarValues::Strings(vs) => vs
                    .iter()
                    .map(|v| {
                        let label = v.strip_prefix("rel_").unwrap_or(v.as_str()).to_string();
                        (v.clone(), label)
                    })
                    .collect(),
                _ => Vec::new(),
            }
        } else {
            Vec::new()
        };
        vars.push(DomainVarName {
            xry_name: d.xry_name.clone(),
            display_name: disp.unwrap_or_else(|| d.xry_name.clone()),
            value_labels,
        });
    }

    let mut actions_meta = Vec::with_capacity(decl.actions.len());
    let mut origin_entries = Vec::with_capacity(decl.actions.len());
    let mut group_order: Vec<String> = Vec::new();
    let mut group_map: HashMap<String, DomainMetaGroup> = HashMap::new();
    let mut annotated_lines: Vec<String> = Vec::new();

    if let Some((tname, tline)) = meta.tables.first() {
        annotated_lines.push(format!("#: src: {source_name}:{tline}"));
        annotated_lines.push("#: x.meta.role: user".to_string());
        annotated_lines.push(format!("#: x.meta.group: table:{tname}"));
    } else {
        annotated_lines.push(format!("#: src: {source_name}:1"));
        annotated_lines.push("#: x.meta.role: user".to_string());
        annotated_lines.push("#: x.meta.group: sql_migration".to_string());
    }

    for (pol, pline) in &meta.checks {
        annotated_lines.push(format!("#: src: {source_name}:{pline}"));
        annotated_lines.push("#: x.meta.role: user".to_string());
        annotated_lines.push(format!("#: x.meta.group: policy:{pol}"));
    }

    for act in &mut decl.actions {
        let (display_name, role, group_id, src) = classify_action(&act.xry_name, meta, source_name);
        act.label = display_name.clone();
        let role_str = match role {
            MetaRole::User => "user",
            MetaRole::Synthetic => "synthetic",
        };
        for s in &src {
            annotated_lines.push(format!("#: src: {s}"));
        }
        annotated_lines.push(format!("#: x.meta.role: {role_str}"));
        annotated_lines.push(format!("#: x.meta.group: {group_id}"));
        annotated_lines.push(format!("action {}: {}", act.xry_name, act.label));

        actions_meta.push(DomainActionName {
            xry_name: act.xry_name.clone(),
            display_name,
            group: Some(group_id.clone()),
            src: src.clone(),
        });
        origin_entries.push(DomainOriginEntry {
            target_name: act.xry_name.clone(),
            role,
            group: Some(group_id.clone()),
            frontend_origin: None,
            src: src.clone(),
        });

        if let Some(grp) = group_map.get_mut(&group_id) {
            if !grp.members.contains(&act.xry_name) {
                grp.members.push(act.xry_name.clone());
            }
            for s in src {
                if !grp.src.contains(&s) {
                    grp.src.push(s);
                }
            }
        } else {
            group_order.push(group_id.clone());
            group_map.insert(
                group_id.clone(),
                DomainMetaGroup {
                    group_id,
                    role,
                    src,
                    members: vec![act.xry_name.clone()],
                },
            );
        }
    }

    let meta_groups = group_order
        .into_iter()
        .filter_map(|id| group_map.remove(&id))
        .collect();

    LoweredDomainBundle {
        decl,
        annotated_dsl: Some(annotated_lines.join("\n") + "\n"),
        domain_names: DomainNames {
            vars,
            actions: actions_meta,
        },
        meta_groups,
        origin_entries,
        source_name: source_name.to_string(),
    }
}

// ---------------------------------------------------------------------------
// Source-level mutant generator (`[Q7]`)
// ---------------------------------------------------------------------------

fn replace_line_span(source: &str, line_no: usize, col_start: usize, col_end: usize, repl: &str) -> Option<String> {
    let mut lines: Vec<String> = source.split('\n').map(str::to_string).collect();
    let idx = line_no.checked_sub(1)?;
    let line = lines.get_mut(idx)?;
    let cr = line.ends_with('\r');
    let body = if cr {
        line.strip_suffix('\r')?
    } else {
        line.as_str()
    };
    if col_end > body.len() || col_start > col_end {
        return None;
    }
    let mut next = String::with_capacity(body.len() + repl.len());
    next.push_str(&body[..col_start]);
    next.push_str(repl);
    next.push_str(&body[col_end..]);
    if cr {
        next.push('\r');
    }
    *line = next;
    Some(lines.join("\n"))
}

fn drop_token_from_line(source: &str, line_no: usize, col_start: usize, col_end: usize) -> Option<String> {
    let line = source.split('\n').nth(line_no.checked_sub(1)?)?;
    let body = line.strip_suffix('\r').unwrap_or(line);
    let bytes = body.as_bytes();
    let mut s = col_start;
    let mut e = col_end;
    if s > 0 && matches!(bytes.get(s - 1), Some(b' ' | b'\t')) {
        s -= 1;
    } else if matches!(bytes.get(e), Some(b' ' | b'\t')) {
        e += 1;
    }
    replace_line_span(source, line_no, s, e, "")
}

fn drop_assume_directive(source: &str, start: &SpanRef, end: &SpanRef) -> Option<String> {
    let mut lines: Vec<String> = source.split('\n').map(str::to_string).collect();
    let s_idx = start.line_no.checked_sub(1)?;
    let e_idx = end.line_no.checked_sub(1)?;
    if s_idx == e_idx {
        let line = lines.get(s_idx)?;
        let body = line.strip_suffix('\r').unwrap_or(line);
        let clean = strip_comment_preserve_len(body);
        let before_blank = body[..start.col_start].trim().is_empty();
        let after_clean = clean[end.col_end..].trim();
        if before_blank && after_clean.is_empty() {
            lines.remove(s_idx);
            return Some(lines.join("\n"));
        }
        let mut e = end.col_end;
        if after_clean.starts_with(';') {
            if let Some(rel) = clean[e..].find(';') {
                e += rel + 1;
            }
        }
        return replace_line_span(source, start.line_no, start.col_start, e, "");
    }
    if e_idx >= lines.len() || s_idx > e_idx {
        return None;
    }
    let start_line = lines.get(s_idx)?;
    let start_body = start_line.strip_suffix('\r').unwrap_or(start_line);
    let end_line = lines.get(e_idx)?;
    let end_cr = end_line.ends_with('\r');
    let end_body = if end_cr {
        end_line.strip_suffix('\r')?
    } else {
        end_line.as_str()
    };
    if start.col_start > start_body.len() || end.col_end > end_body.len() {
        return None;
    }
    let end_clean = strip_comment_preserve_len(end_body);
    let before_blank = start_body[..start.col_start].trim().is_empty();
    let after_clean = end_clean[end.col_end..].trim();
    if before_blank && after_clean.is_empty() {
        lines.drain(s_idx..=e_idx);
        return Some(lines.join("\n"));
    }
    let mut e = end.col_end;
    if after_clean.starts_with(';') {
        if let Some(rel) = end_clean[e..].find(';') {
            e += rel + 1;
        }
    }
    let mut merged = String::with_capacity(start.col_start + (end_body.len() - e));
    merged.push_str(&start_body[..start.col_start]);
    merged.push_str(&end_body[e..]);
    if end_cr {
        merged.push('\r');
    }
    lines[s_idx] = merged;
    lines.drain(s_idx + 1..=e_idx);
    Some(lines.join("\n"))
}

fn generate_mutants(source: &str, source_name: &str, meta: &SqlmMetadata) -> Vec<DomainMutant> {
    let mut keyed: Vec<(usize, String, String, DomainMutant)> = Vec::new();
    let mut seen_per_line: HashMap<(&str, usize), usize> = HashMap::new();

    for fs in &meta.flag_spans {
        let allowed = match fs.flag {
            "not_valid" | "concurrently" => meta.dialect == "postgres",
            "lock_none" => meta.dialect == "mysql",
            _ => false,
        };
        if !allowed {
            continue;
        }
        let Some(mutated_source) = drop_token_from_line(source, fs.line_no, fs.col_start, fs.col_end)
        else {
            continue;
        };
        if translator::translate(&mutated_source).is_err() {
            continue;
        }
        let count = seen_per_line.entry((fs.flag, fs.line_no)).or_insert(0);
        let id = if *count == 0 {
            format!("drop_{}_L{}", fs.flag, fs.line_no)
        } else {
            format!("drop_{}_L{}_{}", fs.flag, fs.line_no, *count)
        };
        *count += 1;
        let kind = "flag_drop".to_string();
        keyed.push((
            fs.line_no,
            kind.clone(),
            id.clone(),
            DomainMutant {
                id,
                kind,
                label: format!("drop `{}` on line {}", fs.flag, fs.line_no),
                role: MetaRole::User,
                group: Some(format!("mig:flag:{}", fs.line_no)),
                src: vec![format!("{source_name}:{}", fs.line_no)],
                mutated_source,
            },
        ));
    }

    if let Some(rb) = &meta.allow_rollback_span {
        if let Some(mutated_source) =
            drop_token_from_line(source, rb.line_no, rb.col_start, rb.col_end)
        {
            if translator::translate(&mutated_source).is_ok() {
                let id = "disable_allow_rollback".to_string();
                let kind = "flag_toggle".to_string();
                keyed.push((
                    rb.line_no,
                    kind.clone(),
                    id.clone(),
                    DomainMutant {
                        id,
                        kind,
                        label: format!("remove `allow_rollback` on line {}", rb.line_no),
                        role: MetaRole::User,
                        group: Some("migration:allow_rollback".to_string()),
                        src: vec![format!("{source_name}:{}", rb.line_no)],
                        mutated_source,
                    },
                ));
            }
        }
    } else if meta.has_migration && !meta.releases.is_empty() {
        if let Some(mig) = &meta.migration_kw_span {
            if let Some(mutated_source) = replace_line_span(
                source,
                mig.line_no,
                mig.col_end,
                mig.col_end,
                " allow_rollback",
            ) {
                if translator::translate(&mutated_source).is_ok() {
                    let id = "enable_allow_rollback".to_string();
                    let kind = "flag_toggle".to_string();
                    keyed.push((
                        mig.line_no,
                        kind.clone(),
                        id.clone(),
                        DomainMutant {
                            id,
                            kind,
                            label: format!("add `allow_rollback` on line {}", mig.line_no),
                            role: MetaRole::Synthetic,
                            group: Some("migration:allow_rollback".to_string()),
                            src: vec![format!("{source_name}:{}", mig.line_no)],
                            mutated_source,
                        },
                    ));
                }
            }
        }
    }

    let mut assume_per_line: HashMap<usize, usize> = HashMap::new();
    for (line_no, start, end) in &meta.assume_lines {
        let Some(mutated_source) = drop_assume_directive(source, start, end) else {
            continue;
        };
        if translator::translate(&mutated_source).is_err() {
            continue;
        }
        let count = assume_per_line.entry(*line_no).or_insert(0);
        let id = if *count == 0 {
            format!("drop_assume_L{line_no}")
        } else {
            format!("drop_assume_L{line_no}_{count}")
        };
        *count += 1;
        let kind = "assume_drop".to_string();
        keyed.push((
            *line_no,
            kind.clone(),
            id.clone(),
            DomainMutant {
                id,
                kind,
                label: format!("drop `assume` on line {line_no}"),
                role: MetaRole::User,
                group: Some(format!("assume:{line_no}")),
                src: vec![format!("{source_name}:{line_no}")],
                mutated_source,
            },
        ));
    }

    keyed.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)).then_with(|| a.2.cmp(&b.2)));
    keyed.into_iter().map(|(_, _, _, m)| m).collect()
}
