//! Standalone `.xry` parser lowering `.xry` source text directly into `cnf::Spec`.
//! Aligned with `xiryu-forge/bmc_compiler.py` (`parse_spec`, `_ExprParser`, `_lower_int_cmp`).

use std::collections::{HashMap, HashSet};

use crate::cnf::{ActionSpec, BoolAst, Decl, DeclKind, Mode, Spec, Val};

const MAX_DOMAIN_VALUES: usize = 1024;
const MAX_INT_CMP_PRODUCT: usize = 4096;
const MAX_XRY_DEPTH: usize = 256;

fn is_reserved(s: &str) -> bool {
    matches!(
        s,
        "not" | "and" | "or" | "next" | "unchanged" | "havoc" | "true" | "false"
    )
}

fn is_non_value_tok(s: &str) -> bool {
    matches!(
        s,
        "(" | ")" | "," | "->" | "<->" | "==" | "!=" | "<" | "<=" | ">" | ">=" | "+" | "-" | "and" | "or" | "not"
    )
}

fn is_name(s: &str) -> bool {
    let mut cs = s.chars();
    match cs.next() {
        Some(c) if c.is_ascii_alphabetic() || c == '_' => {}
        _ => return false,
    }
    cs.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn is_enum_val(s: &str) -> bool {
    !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn is_digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

#[derive(Debug, Clone, Copy)]
pub struct XryLine<'a> {
    pub text: &'a str,
    pub file: Option<&'a str>,
    pub line_no: usize,
}

#[derive(Debug, Clone, Copy)]
struct Loc<'a> {
    file: Option<&'a str>,
    line_no: usize,
}

fn spec_err(msg: impl Into<String>, loc: Option<Loc<'_>>) -> String {
    let m = msg.into();
    match loc {
        Some(l) => match l.file {
            Some(f) => format!("{f}:{}: {m}", l.line_no),
            None => format!("line {}: {m}", l.line_no),
        },
        None => m,
    }
}

fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == quote => {
                out.push('\\');
                out.push(quote);
            }
            c if c.is_control() => {
                let cp = c as u32;
                if cp <= 0xff {
                    out.push_str(&format!("\\x{cp:02x}"));
                } else {
                    out.push_str(&format!("\\u{cp:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn kind_str(kind: DeclKind) -> &'static str {
    match kind {
        DeclKind::Bool => "bool",
        DeclKind::Enum => "enum",
        DeclKind::Int => "int",
    }
}

fn strip_inline_comment(line: &str) -> &str {
    match line.find('#') {
        Some(idx) => &line[..idx],
        None => line,
    }
}

fn validate_resolved_lines(lines: &[XryLine<'_>]) -> Result<Vec<String>, String> {
    let mut out = Vec::with_capacity(lines.len());
    for xl in lines {
        let line = xl.text.strip_suffix('\r').unwrap_or(xl.text);
        for ch in line.chars() {
            let cp = ch as u32;
            if (cp < 32 && ch != '\t') || matches!(ch, '\x7f' | '\u{0085}' | '\u{2028}' | '\u{2029}') {
                return Err(spec_err(
                    format!("control or line-separator character U+{cp:04X} is not allowed"),
                    Some(Loc {
                        file: xl.file,
                        line_no: xl.line_no,
                    }),
                ));
            }
        }
        out.push(line.to_string());
    }
    Ok(out)
}

fn tokenize_expr(expr: &str, loc: Loc<'_>) -> Result<Vec<String>, String> {
    let mut tokens = Vec::new();
    let bytes = expr.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    while i < n {
        let ch = expr[i..].chars().next().unwrap();
        if ch.is_whitespace() {
            i += ch.len_utf8();
            continue;
        }
        let b = bytes[i];
        if b == b'#' {
            break;
        }
        if bytes[i..].starts_with(b"<->") {
            tokens.push("<->".to_string());
            i += 3;
            continue;
        }
        if i + 2 <= n && matches!(&bytes[i..i + 2], b"->" | b"==" | b"!=" | b"<=" | b">=") {
            tokens.push(std::str::from_utf8(&bytes[i..i + 2]).unwrap().to_string());
            i += 2;
            continue;
        }
        if matches!(b, b'(' | b')' | b',' | b'+' | b'-' | b'<' | b'>') {
            tokens.push((b as char).to_string());
            i += 1;
            continue;
        }
        if b.is_ascii_alphanumeric() || b == b'_' || b == b'.' {
            let start = i;
            while i < n {
                let c = expr[i..].chars().next().unwrap();
                if c.is_whitespace()
                    || matches!(c, '(' | ')' | ',' | '+' | '-' | '<' | '>' | '#')
                {
                    break;
                }
                if bytes[i..].starts_with(b"<->")
                    || (i + 2 <= n && matches!(&bytes[i..i + 2], b"->" | b"==" | b"!=" | b"<=" | b">="))
                {
                    break;
                }
                if c.is_ascii_alphanumeric() || c == '_' || c == '.' {
                    i += c.len_utf8();
                } else {
                    return Err(spec_err(
                        format!(
                            "Unexpected character {} in expression {}",
                            py_repr(&c.to_string()),
                            py_repr(expr)
                        ),
                        Some(loc),
                    ));
                }
            }
            tokens.push(expr[start..i].to_string());
            continue;
        }
        return Err(spec_err(
            format!(
                "Unexpected token starting at {} in {}",
                py_repr(&expr[i..]),
                py_repr(expr)
            ),
            Some(loc),
        ));
    }
    Ok(tokens)
}

#[derive(Debug, Clone)]
pub(crate) enum IntAst {
    Const(i128),
    Var { is_next: bool, name: String },
    Bin { op: char, lhs: Box<IntAst>, rhs: Box<IntAst> },
}

/// Internal expression AST during parsing before stripping top-level `Havoc` placeholders.
#[derive(Debug, Clone)]
enum RawBool {
    Ast(BoolAst),
    Havoc,
    Not(Box<RawBool>),
    And(Vec<RawBool>),
    Or(Vec<RawBool>),
    Imp(Box<RawBool>, Box<RawBool>),
    Iff { lhs: Box<RawBool>, rhs: Box<RawBool>, negated: bool },
}

fn contains_havoc(node: &RawBool) -> bool {
    match node {
        RawBool::Havoc => true,
        RawBool::Ast(_) => false,
        RawBool::Not(sub) => contains_havoc(sub),
        RawBool::And(items) | RawBool::Or(items) => items.iter().any(contains_havoc),
        RawBool::Imp(l, r) | RawBool::Iff { lhs: l, rhs: r, .. } => {
            contains_havoc(l) || contains_havoc(r)
        }
    }
}

fn neg_raw(node: RawBool) -> RawBool {
    match node {
        RawBool::Ast(BoolAst::Const(b)) => RawBool::Ast(BoolAst::Const(!b)),
        RawBool::Ast(BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        }) => RawBool::Ast(BoolAst::Lit {
            positive: !positive,
            is_next,
            atom_idx,
        }),
        RawBool::Ast(BoolAst::ActionTaken {
            positive,
            name,
            act_idx,
        }) => RawBool::Ast(BoolAst::ActionTaken {
            positive: !positive,
            name,
            act_idx,
        }),
        RawBool::Ast(BoolAst::Not(sub)) => RawBool::Ast(*sub),
        RawBool::Not(sub) => *sub,
        other => RawBool::Not(Box::new(other)),
    }
}

fn raw_to_bool_ast(node: RawBool) -> BoolAst {
    match node {
        RawBool::Ast(a) => a,
        RawBool::Havoc => unreachable!("Havoc stripped before conversion"),
        RawBool::Not(sub) => BoolAst::Not(Box::new(raw_to_bool_ast(*sub))),
        RawBool::And(items) => BoolAst::And(items.into_iter().map(raw_to_bool_ast).collect()),
        RawBool::Or(items) => BoolAst::Or(items.into_iter().map(raw_to_bool_ast).collect()),
        RawBool::Imp(l, r) => BoolAst::Imp(
            Box::new(raw_to_bool_ast(*l)),
            Box::new(raw_to_bool_ast(*r)),
        ),
        RawBool::Iff { lhs, rhs, negated } => BoolAst::Iff {
            lhs: Box::new(raw_to_bool_ast(*lhs)),
            rhs: Box::new(raw_to_bool_ast(*rhs)),
            negated,
        },
    }
}

fn strip_top_level_havoc(node: RawBool, top: bool, loc: Loc<'_>) -> Result<RawBool, String> {
    match node {
        RawBool::Havoc => {
            if top {
                Ok(RawBool::Ast(BoolAst::Const(true)))
            } else {
                Err(spec_err(
                    "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
                    Some(loc),
                ))
            }
        }
        RawBool::Ast(_) => Ok(node),
        RawBool::And(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(strip_top_level_havoc(it, top, loc)?);
            }
            Ok(RawBool::And(out))
        }
        RawBool::Not(sub) => Ok(RawBool::Not(Box::new(strip_top_level_havoc(
            *sub, false, loc,
        )?))),
        RawBool::Or(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(strip_top_level_havoc(it, false, loc)?);
            }
            Ok(RawBool::Or(out))
        }
        RawBool::Imp(l, r) => Ok(RawBool::Imp(
            Box::new(strip_top_level_havoc(*l, false, loc)?),
            Box::new(strip_top_level_havoc(*r, false, loc)?),
        )),
        RawBool::Iff { lhs, rhs, negated } => Ok(RawBool::Iff {
            lhs: Box::new(strip_top_level_havoc(*lhs, false, loc)?),
            rhs: Box::new(strip_top_level_havoc(*rhs, false, loc)?),
            negated,
        }),
    }
}

fn make_unchanged(names: &[String], decls: &[Decl], decl_by_name: &HashMap<String, usize>) -> RawBool {
    let mut parts = Vec::new();
    for name in names {
        let d = &decls[decl_by_name[name]];
        match d.kind {
            DeclKind::Bool => {
                let slot = d.atom_slots[0];
                parts.push(RawBool::Ast(BoolAst::Imp(
                    Box::new(BoolAst::Lit { positive: true, is_next: false, atom_idx: slot }),
                    Box::new(BoolAst::Lit { positive: true, is_next: true, atom_idx: slot }),
                )));
                parts.push(RawBool::Ast(BoolAst::Imp(
                    Box::new(BoolAst::Lit { positive: false, is_next: false, atom_idx: slot }),
                    Box::new(BoolAst::Lit { positive: false, is_next: true, atom_idx: slot }),
                )));
            }
            DeclKind::Enum | DeclKind::Int => {
                for &slot in &d.atom_slots {
                    parts.push(RawBool::Ast(BoolAst::Imp(
                        Box::new(BoolAst::Lit { positive: true, is_next: false, atom_idx: slot }),
                        Box::new(BoolAst::Lit { positive: true, is_next: true, atom_idx: slot }),
                    )));
                }
            }
        }
    }
    if parts.len() == 1 {
        parts.into_iter().next().unwrap()
    } else {
        RawBool::And(parts)
    }
}

fn make_unchanged_bool_ast(
    names: &[String],
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
) -> BoolAst {
    raw_to_bool_ast(make_unchanged(names, decls, decl_by_name))
}

fn collect_int_vars(expr: &IntAst, out: &mut Vec<(bool, String)>) {
    match expr {
        IntAst::Const(_) => {}
        IntAst::Var { is_next, name } => {
            let key = (*is_next, name.clone());
            if !out.contains(&key) {
                out.push(key);
            }
        }
        IntAst::Bin { lhs, rhs, .. } => {
            collect_int_vars(lhs, out);
            collect_int_vars(rhs, out);
        }
    }
}

fn eval_int(expr: &IntAst, env: &HashMap<(bool, String), i64>, loc: Loc<'_>) -> Result<i128, String> {
    match expr {
        IntAst::Const(v) => Ok(*v),
        IntAst::Var { is_next, name } => Ok(i128::from(env[&(*is_next, name.clone())])),
        IntAst::Bin { op, lhs, rhs } => {
            let lv = eval_int(lhs, env, loc)?;
            let rv = eval_int(rhs, env, loc)?;
            let res = if *op == '+' {
                lv.checked_add(rv)
            } else {
                lv.checked_sub(rv)
            };
            res.ok_or_else(|| spec_err("Integer arithmetic overflow", Some(loc)))
        }
    }
}

fn cmp_int(op: &str, a: i128, b: i128) -> bool {
    match op {
        "==" => a == b,
        "!=" => a != b,
        "<" => a < b,
        "<=" => a <= b,
        ">" => a > b,
        ">=" => a >= b,
        _ => unreachable!(),
    }
}

fn int_val_slot(d: &Decl, target: i128) -> Option<usize> {
    let t64 = i64::try_from(target).ok()?;
    d.values
        .iter()
        .position(|v| *v == Val::Int(t64))
        .map(|idx| d.atom_slots[idx])
}

fn single_var_pred(is_next: bool, d: &Decl, sat_indices: &[usize]) -> RawBool {
    let n = d.values.len();
    if sat_indices.is_empty() {
        return RawBool::Ast(BoolAst::Const(false));
    }
    if sat_indices.len() == n {
        return RawBool::Ast(BoolAst::Const(true));
    }
    if sat_indices.len() <= n - sat_indices.len() {
        let lits: Vec<RawBool> = sat_indices
            .iter()
            .map(|&vi| {
                RawBool::Ast(BoolAst::Lit {
                    positive: true,
                    is_next,
                    atom_idx: d.atom_slots[vi],
                })
            })
            .collect();
        return if lits.len() == 1 {
            lits.into_iter().next().unwrap()
        } else {
            RawBool::Or(lits)
        };
    }
    let sat_set: HashSet<usize> = sat_indices.iter().copied().collect();
    let lits: Vec<RawBool> = (0..n)
        .filter(|vi| !sat_set.contains(vi))
        .map(|vi| {
            RawBool::Ast(BoolAst::Lit {
                positive: false,
                is_next,
                atom_idx: d.atom_slots[vi],
            })
        })
        .collect();
    if lits.len() == 1 {
        lits.into_iter().next().unwrap()
    } else {
        RawBool::And(lits)
    }
}

fn lower_int_cmp(
    op: &str,
    lhs: &IntAst,
    rhs: &IntAst,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    loc: Loc<'_>,
) -> Result<RawBool, String> {
    let mut vars_list = Vec::new();
    collect_int_vars(lhs, &mut vars_list);
    collect_int_vars(rhs, &mut vars_list);

    if vars_list.is_empty() {
        let empty = HashMap::new();
        return Ok(RawBool::Ast(BoolAst::Const(cmp_int(
            op,
            eval_int(lhs, &empty, loc)?,
            eval_int(rhs, &empty, loc)?,
        ))));
    }

    if vars_list.len() == 1 {
        let (is_nxt, ref vname) = vars_list[0];
        let d = &decls[decl_by_name[vname]];
        let mut sat = Vec::new();
        let mut env = HashMap::new();
        for (vi, v) in d.values.iter().enumerate() {
            let Val::Int(iv) = *v else { unreachable!() };
            env.insert((is_nxt, vname.clone()), iv);
            if cmp_int(op, eval_int(lhs, &env, loc)?, eval_int(rhs, &env, loc)?) {
                sat.push(vi);
            }
        }
        return Ok(single_var_pred(is_nxt, d, &sat));
    }

    if (op == "==" || op == "!=") && vars_list.len() == 2 {
        let mut target_var: Option<(bool, String)> = None;
        let mut expr_side: Option<&IntAst> = None;
        let mut other_var: Option<(bool, String)> = None;
        if let IntAst::Var { is_next, ref name } = *lhs {
            let mut rv = Vec::new();
            collect_int_vars(rhs, &mut rv);
            if !rv.iter().any(|k| k.0 == is_next && k.1 == *name) && rv.len() == 1 {
                target_var = Some((is_next, name.clone()));
                expr_side = Some(rhs);
                other_var = Some(rv[0].clone());
            }
        }
        if target_var.is_none() {
            if let IntAst::Var { is_next, ref name } = *rhs {
                let mut lv = Vec::new();
                collect_int_vars(lhs, &mut lv);
                if !lv.iter().any(|k| k.0 == is_next && k.1 == *name) && lv.len() == 1 {
                    target_var = Some((is_next, name.clone()));
                    expr_side = Some(lhs);
                    other_var = Some(lv[0].clone());
                }
            }
        }
        if let (Some((t_next, t_name)), Some(eside), Some((o_next, o_name))) =
            (target_var, expr_side, other_var)
        {
            let td = &decls[decl_by_name[&t_name]];
            let od = &decls[decl_by_name[&o_name]];
            let mut clauses = Vec::new();
            let mut env = HashMap::new();
            for (oi, ov) in od.values.iter().enumerate() {
                let Val::Int(oiv) = *ov else { unreachable!() };
                env.insert((o_next, o_name.clone()), oiv);
                let tv = eval_int(eside, &env, loc)?;
                let o_slot = od.atom_slots[oi];
                let ant = RawBool::Ast(BoolAst::Lit {
                    positive: true,
                    is_next: o_next,
                    atom_idx: o_slot,
                });
                if op == "==" {
                    if let Some(t_slot) = int_val_slot(td, tv) {
                        clauses.push(RawBool::Imp(
                            Box::new(ant),
                            Box::new(RawBool::Ast(BoolAst::Lit {
                                positive: true,
                                is_next: t_next,
                                atom_idx: t_slot,
                            })),
                        ));
                    } else {
                        clauses.push(RawBool::Ast(BoolAst::Lit {
                            positive: false,
                            is_next: o_next,
                            atom_idx: o_slot,
                        }));
                    }
                } else if let Some(t_slot) = int_val_slot(td, tv) {
                    clauses.push(RawBool::Imp(
                        Box::new(ant),
                        Box::new(RawBool::Ast(BoolAst::Lit {
                            positive: false,
                            is_next: t_next,
                            atom_idx: t_slot,
                        })),
                    ));
                }
            }
            return Ok(if clauses.is_empty() {
                RawBool::Ast(BoolAst::Const(true))
            } else if clauses.len() == 1 {
                clauses.into_iter().next().unwrap()
            } else {
                RawBool::And(clauses)
            });
        }
    }

    let mut prod = 1usize;
    for (_, vname) in &vars_list {
        let len = decls[decl_by_name[vname]].values.len();
        prod = prod.saturating_mul(len);
        if prod > MAX_INT_CMP_PRODUCT {
            return Err(spec_err(
                format!("Integer arithmetic/comparison spans > {MAX_INT_CMP_PRODUCT} combinations"),
                Some(loc),
            ));
        }
    }

    let prefix_vars = &vars_list[..vars_list.len() - 1];
    let last_var = &vars_list[vars_list.len() - 1];
    let last_d = &decls[decl_by_name[&last_var.1]];

    let mut combos: Vec<Vec<(usize, i64)>> = vec![Vec::new()];
    for (_, vn) in prefix_vars {
        let pd = &decls[decl_by_name[vn]];
        let mut next_combos = Vec::with_capacity(combos.len() * pd.values.len());
        for c in &combos {
            for (vi, v) in pd.values.iter().enumerate() {
                let Val::Int(iv) = *v else { unreachable!() };
                let mut c2 = c.clone();
                c2.push((vi, iv));
                next_combos.push(c2);
            }
        }
        combos = next_combos;
    }

    let mut parts = Vec::new();
    for combo in combos {
        let mut env = HashMap::new();
        for ((is_nxt, vn), &(_, iv)) in prefix_vars.iter().zip(combo.iter()) {
            env.insert((*is_nxt, vn.clone()), iv);
        }
        let mut sat = Vec::new();
        for (lvi, lv) in last_d.values.iter().enumerate() {
            let Val::Int(liv) = *lv else { unreachable!() };
            env.insert((last_var.0, last_var.1.clone()), liv);
            if cmp_int(op, eval_int(lhs, &env, loc)?, eval_int(rhs, &env, loc)?) {
                sat.push(lvi);
            }
        }
        let conseq = single_var_pred(last_var.0, last_d, &sat);
        if matches!(conseq, RawBool::Ast(BoolAst::Const(true))) {
            continue;
        }
        let ant_lits: Vec<RawBool> = prefix_vars
            .iter()
            .zip(combo.iter())
            .map(|((is_nxt, vn), &(vi, _))| {
                let pd = &decls[decl_by_name[vn]];
                RawBool::Ast(BoolAst::Lit {
                    positive: true,
                    is_next: *is_nxt,
                    atom_idx: pd.atom_slots[vi],
                })
            })
            .collect();
        if matches!(conseq, RawBool::Ast(BoolAst::Const(false))) {
            if ant_lits.len() == 1 {
                parts.push(neg_raw(ant_lits.into_iter().next().unwrap()));
            } else {
                parts.push(RawBool::Not(Box::new(RawBool::And(ant_lits))));
            }
        } else {
            let ant = if ant_lits.len() == 1 {
                ant_lits.into_iter().next().unwrap()
            } else {
                RawBool::And(ant_lits)
            };
            parts.push(RawBool::Imp(Box::new(ant), Box::new(conseq)));
        }
    }

    Ok(if parts.is_empty() {
        RawBool::Ast(BoolAst::Const(true))
    } else if parts.len() == 1 {
        parts.into_iter().next().unwrap()
    } else {
        RawBool::And(parts)
    })
}

struct ExprParser<'a> {
    tokens: Vec<String>,
    pos: usize,
    depth: usize,
    decls: &'a [Decl],
    decl_by_name: &'a HashMap<String, usize>,
    allow_next: bool,
    allow_havoc: bool,
    next_ctx: &'a str,
    loc: Loc<'a>,
    next_vars: HashSet<String>,
    unchanged_vars: HashSet<String>,
    havoc_vars: HashSet<String>,
}

impl<'a> ExprParser<'a> {
    fn peek(&self) -> Option<&str> {
        self.tokens.get(self.pos).map(String::as_str)
    }

    fn take(&mut self, expected: Option<&str>) -> Result<String, String> {
        let Some(tok) = self.peek().map(str::to_string) else {
            let want = match expected {
                Some(e) => format!("`{e}`"),
                None => "expression".to_string(),
            };
            return Err(spec_err(
                format!("Expected {want}, got end of line"),
                Some(self.loc),
            ));
        };
        if let Some(exp) = expected {
            if tok != exp {
                return Err(spec_err(
                    format!("Expected `{exp}`, got {}", py_repr(&tok)),
                    Some(self.loc),
                ));
            }
        }
        self.pos += 1;
        Ok(tok)
    }

    fn parse(&mut self) -> Result<RawBool, String> {
        if self.peek().is_none() {
            return Err(spec_err("Empty expression", Some(self.loc)));
        }
        let mut node = self.parse_iff()?;
        if let Some(rem) = self.peek() {
            return Err(spec_err(
                format!("Unexpected trailing token {}", py_repr(rem)),
                Some(self.loc),
            ));
        }
        let mut conflict: Vec<&str> = self
            .unchanged_vars
            .intersection(&self.havoc_vars)
            .map(String::as_str)
            .collect();
        conflict.sort_unstable();
        if !conflict.is_empty() {
            return Err(spec_err(
                format!(
                    "Conflicting `unchanged` and `havoc` for variable {} in `{}`",
                    py_repr(conflict[0]),
                    self.next_ctx
                ),
                Some(self.loc),
            ));
        }
        if !self.havoc_vars.is_empty() {
            node = strip_top_level_havoc(node, true, self.loc)?;
        }
        Ok(node)
    }

    fn parse_iff(&mut self) -> Result<RawBool, String> {
        if self.depth >= MAX_XRY_DEPTH {
            return Err(spec_err(
                format!("Expression nesting exceeds maximum depth ({MAX_XRY_DEPTH})"),
                Some(self.loc),
            ));
        }
        self.depth += 1;
        let res = (|| {
            let mut lhs = self.parse_imp()?;
            while self.peek() == Some("<->") {
                let _ = self.take(None)?;
                let rhs = self.parse_imp()?;
                lhs = RawBool::Iff {
                    lhs: Box::new(lhs),
                    rhs: Box::new(rhs),
                    negated: false,
                };
            }
            Ok(lhs)
        })();
        self.depth -= 1;
        res
    }

    fn parse_imp(&mut self) -> Result<RawBool, String> {
        let lhs = self.parse_disj()?;
        if self.peek() == Some("->") {
            let _ = self.take(None)?;
            let rhs = self.parse_imp()?;
            return Ok(RawBool::Imp(Box::new(lhs), Box::new(rhs)));
        }
        Ok(lhs)
    }

    fn parse_disj(&mut self) -> Result<RawBool, String> {
        let mut items = vec![self.parse_conj()?];
        while self.peek() == Some("or") {
            let _ = self.take(None)?;
            items.push(self.parse_conj()?);
        }
        Ok(if items.len() == 1 {
            items.into_iter().next().unwrap()
        } else {
            RawBool::Or(items)
        })
    }

    fn parse_conj(&mut self) -> Result<RawBool, String> {
        let mut items = vec![self.parse_unary()?];
        while self.peek() == Some("and") {
            let _ = self.take(None)?;
            items.push(self.parse_unary()?);
        }
        Ok(if items.len() == 1 {
            items.into_iter().next().unwrap()
        } else {
            RawBool::And(items)
        })
    }

    fn parse_unary(&mut self) -> Result<RawBool, String> {
        if self.peek() == Some("not") {
            if self.depth >= MAX_XRY_DEPTH {
                return Err(spec_err(
                    format!("Expression nesting exceeds maximum depth ({MAX_XRY_DEPTH})"),
                    Some(self.loc),
                ));
            }
            self.depth += 1;
            let _ = self.take(None)?;
            let sub_res = self.parse_unary();
            self.depth -= 1;
            let sub = sub_res?;
            if !self.havoc_vars.is_empty() && contains_havoc(&sub) {
                return Ok(RawBool::Not(Box::new(sub)));
            }
            return Ok(neg_raw(sub));
        }
        self.parse_atom()
    }

    fn split_var_tok(&self, tok: &str) -> Result<(bool, String), String> {
        if tok == "next.not" || tok.starts_with("next.not.") {
            return Err(spec_err(
                format!("Invalid literal {} (`next.not x`): write `not next.x`", py_repr(tok)),
                Some(self.loc),
            ));
        }
        if let Some(name) = tok.strip_prefix("next.") {
            if name == "not" || name.is_empty() {
                return Err(spec_err(
                    format!("Invalid literal {} (`next.not x`): write `not next.x`", py_repr(tok)),
                    Some(self.loc),
                ));
            }
            if !self.allow_next {
                return Err(spec_err(
                    format!(
                        "`next.` is only allowed in `trans`, `action` effect, or fairness (not in `{}`)",
                        self.next_ctx
                    ),
                    Some(self.loc),
                ));
            }
            return Ok((true, name.to_string()));
        }
        Ok((false, tok.to_string()))
    }

    fn is_int_var_tok(&self, tok: Option<&str>) -> bool {
        let Some(t) = tok else {
            return false;
        };
        if is_non_value_tok(t) || is_reserved(t) {
            return false;
        }
        let name = t.strip_prefix("next.").unwrap_or(t);
        self.decl_by_name
            .get(name)
            .map(|&di| self.decls[di].kind == DeclKind::Int)
            .unwrap_or(false)
    }

    fn can_start_int_expr(&self, tok: Option<&str>) -> bool {
        let Some(t) = tok else {
            return false;
        };
        t == "-" || is_digits(t) || self.is_int_var_tok(Some(t))
    }

    fn parse_int_expr(&mut self) -> Result<IntAst, String> {
        let mut node = self.parse_int_term()?;
        while matches!(self.peek(), Some("+") | Some("-")) {
            let op = self.take(None)?.chars().next().unwrap();
            let rhs = self.parse_int_term()?;
            node = IntAst::Bin {
                op,
                lhs: Box::new(node),
                rhs: Box::new(rhs),
            };
        }
        Ok(node)
    }

    fn parse_int_term(&mut self) -> Result<IntAst, String> {
        if self.depth >= MAX_XRY_DEPTH {
            return Err(spec_err(
                format!("Expression nesting exceeds maximum depth ({MAX_XRY_DEPTH})"),
                Some(self.loc),
            ));
        }
        self.depth += 1;
        let res = self.parse_int_term_inner();
        self.depth -= 1;
        res
    }

    fn parse_int_term_inner(&mut self) -> Result<IntAst, String> {
        if self.peek() == Some("(") {
            let _ = self.take(Some("("))?;
            let inner = self.parse_int_expr()?;
            let _ = self.take(Some(")"))?;
            return Ok(inner);
        }
        if self.peek() == Some("-") {
            let _ = self.take(Some("-"))?;
            let sub = self.parse_int_term()?;
            return match sub {
                IntAst::Const(v) => Ok(IntAst::Const(
                    v.checked_neg()
                        .ok_or_else(|| spec_err("Integer literal overflow", Some(self.loc)))?,
                )),
                other => Ok(IntAst::Bin {
                    op: '-',
                    lhs: Box::new(IntAst::Const(0)),
                    rhs: Box::new(other),
                }),
            };
        }
        let tok = self.take(None)?;
        if is_digits(&tok) {
            let v: i128 = tok
                .parse()
                .map_err(|_| spec_err(format!("Integer literal overflow {}", py_repr(&tok)), Some(self.loc)))?;
            return Ok(IntAst::Const(v));
        }
        let (is_next, name) = self.split_var_tok(&tok)?;
        if is_reserved(&name) {
            return Err(spec_err(
                format!("Reserved word {} cannot be used as a variable in {}", py_repr(&name), py_repr(&tok)),
                Some(self.loc),
            ));
        }
        if !is_name(&name) {
            return Err(spec_err(
                format!("Unsupported integer expression token {}", py_repr(&tok)),
                Some(self.loc),
            ));
        }
        let Some(&di) = self.decl_by_name.get(&name) else {
            return Err(spec_err(
                format!("Undeclared variable '{}' in '{}'", name, tok),
                Some(self.loc),
            ));
        };
        let d = &self.decls[di];
        if d.kind != DeclKind::Int {
            return Err(spec_err(
                format!(
                    "Arithmetic/ordered comparison is only supported on `int` variables, not {} {}",
                    kind_str(d.kind),
                    py_repr(&name)
                ),
                Some(self.loc),
            ));
        }
        if is_next {
            self.next_vars.insert(name.clone());
        }
        Ok(IntAst::Var { is_next, name })
    }

    fn check_direct_int_bounds(&self, op: &str, lhs: &IntAst, rhs: &IntAst) -> Result<(), String> {
        let mut pair = None;
        if let (IntAst::Var { is_next, name }, IntAst::Const(c)) = (lhs, rhs) {
            pair = Some(((*is_next, name.as_str()), *c));
        } else if let (IntAst::Const(c), IntAst::Var { is_next, name }) = (lhs, rhs) {
            pair = Some(((*is_next, name.as_str()), *c));
        }
        if let Some(((_, vname), c)) = pair {
            let d = &self.decls[self.decl_by_name[vname]];
            let in_dom = i64::try_from(c)
                .ok()
                .map_or(false, |c64| d.values.iter().any(|v| *v == Val::Int(c64)));
            if !in_dom {
                let Val::Int(lo) = d.values[0] else { unreachable!() };
                let Val::Int(hi) = *d.values.last().unwrap() else { unreachable!() };
                let fmt_side = |s: &IntAst| -> String {
                    match s {
                        IntAst::Var { is_next: true, name } => format!("next.{name}"),
                        IntAst::Var { is_next: false, name } => name.clone(),
                        IntAst::Const(k) => k.to_string(),
                        _ => String::new(),
                    }
                };
                let orig = format!("{}{op}{}", fmt_side(lhs), fmt_side(rhs));
                return Err(spec_err(
                    format!(
                        "Out-of-range integer comparison {}: {} is not a declared value of int {} ({lo}..{hi})",
                        py_repr(&orig),
                        py_repr(&c.to_string()),
                        py_repr(vname),
                    ),
                    Some(self.loc),
                ));
            }
        }
        Ok(())
    }

    fn is_cmp_op(op: Option<&str>) -> bool {
        matches!(
            op,
            Some("==") | Some("!=") | Some("<") | Some("<=") | Some(">") | Some(">=")
        )
    }

    fn parse_int_comparison(&mut self, first_tok: Option<&str>) -> Result<RawBool, String> {
        let lhs = self.parse_int_expr()?;
        let op = self.peek().map(str::to_string);
        if !Self::is_cmp_op(op.as_deref()) {
            if let IntAst::Var { ref name, .. } = lhs {
                let ft = first_tok.unwrap_or("");
                return Err(spec_err(
                    format!(
                        "{} is an enum/int; compare it with a value (`{name}==v` / `{name}!=v`) in {}",
                        py_repr(name),
                        py_repr(ft)
                    ),
                    Some(self.loc),
                ));
            }
            let op_disp = match op.as_deref() {
                Some(o) => py_repr(o),
                None => "None".to_string(),
            };
            return Err(spec_err(
                format!("Expected comparison operator (`==`, `!=`, `<`, `<=`, `>`, `>=`) after integer expression, got {op_disp}"),
                Some(self.loc),
            ));
        }
        let op = self.take(None)?;
        if let IntAst::Var { ref name, .. } = lhs {
            if op == "==" || op == "!=" {
                if let Some(nxt) = self.peek().map(str::to_string) {
                    if !is_non_value_tok(&nxt) && nxt != "(" && !is_digits(&nxt) {
                        let (_, rname) = self.split_var_tok(&nxt)?;
                        if !self.decl_by_name.contains_key(&rname) {
                            let val_tok = self.take(None)?;
                            let orig = format!("{}{op}{val_tok}", first_tok.unwrap_or(""));
                            return Err(spec_err(
                                format!(
                                    "Unknown value or unsupported comparison in {}: {} is not a declared value of int {}",
                                    py_repr(&orig),
                                    py_repr(&val_tok),
                                    py_repr(name)
                                ),
                                Some(self.loc),
                            ));
                        }
                    }
                }
            }
        }
        let rhs = self.parse_int_expr()?;
        self.check_direct_int_bounds(&op, &lhs, &rhs)?;
        lower_int_cmp(&op, &lhs, &rhs, self.decls, self.decl_by_name, self.loc)
    }

    fn parse_atom(&mut self) -> Result<RawBool, String> {
        let tok = self.peek().map(str::to_string);
        if tok.as_deref() == Some("(") {
            let saved_pos = self.pos;
            let saved_next = self.next_vars.clone();
            if let Ok(cand) = self.parse_int_expr() {
                if Self::is_cmp_op(self.peek()) {
                    let op = self.take(None)?;
                    let rhs = self.parse_int_expr()?;
                    self.check_direct_int_bounds(&op, &cand, &rhs)?;
                    return lower_int_cmp(&op, &cand, &rhs, self.decls, self.decl_by_name, self.loc);
                }
            }
            self.pos = saved_pos;
            self.next_vars = saved_next;
            let _ = self.take(Some("("))?;
            let inner = self.parse_iff()?;
            let _ = self.take(Some(")"))?;
            return Ok(inner);
        }
        if tok.as_deref() == Some("true") {
            let _ = self.take(None)?;
            return Ok(RawBool::Ast(BoolAst::Const(true)));
        }
        if tok.as_deref() == Some("false") {
            let _ = self.take(None)?;
            return Ok(RawBool::Ast(BoolAst::Const(false)));
        }
        if tok.as_deref() == Some("unchanged") {
            return self.parse_unchanged();
        }
        if tok.as_deref() == Some("havoc") {
            return self.parse_havoc();
        }
        if self.can_start_int_expr(tok.as_deref()) {
            return self.parse_int_comparison(tok.as_deref());
        }
        self.parse_lit()
    }

    fn parse_var_list(&mut self, fn_name: &str) -> Result<Vec<String>, String> {
        let _ = self.take(Some("("))?;
        if self.peek() == Some(")") {
            return Err(spec_err(
                format!("`{fn_name}(...)` requires at least one variable name"),
                Some(self.loc),
            ));
        }
        let mut names = Vec::new();
        loop {
            let name_tok = self.take(None)?;
            if name_tok.starts_with("next.") {
                return Err(spec_err(
                    format!("Write variable name without `next.` inside `{fn_name}(...)`: {}", py_repr(&name_tok)),
                    Some(self.loc),
                ));
            }
            if is_reserved(&name_tok) || !is_name(&name_tok) {
                return Err(spec_err(
                    format!("Invalid variable name {} in `{fn_name}(...)`", py_repr(&name_tok)),
                    Some(self.loc),
                ));
            }
            if !self.decl_by_name.contains_key(&name_tok) {
                return Err(spec_err(
                    format!("Undeclared variable '{name_tok}' in `{fn_name}(...)`"),
                    Some(self.loc),
                ));
            }
            names.push(name_tok);
            if self.peek() == Some(",") {
                let _ = self.take(Some(","))?;
                if self.peek() == Some(")") {
                    return Err(spec_err(
                        format!("Trailing comma in `{fn_name}(...)`"),
                        Some(self.loc),
                    ));
                }
            } else {
                break;
            }
        }
        let _ = self.take(Some(")"))?;
        Ok(names)
    }

    fn parse_unchanged(&mut self) -> Result<RawBool, String> {
        let _ = self.take(Some("unchanged"))?;
        if !self.allow_next {
            return Err(spec_err(
                format!(
                    "`unchanged(...)` is only allowed in `trans`, `action` effect, or fairness (not in `{}`)",
                    self.next_ctx
                ),
                Some(self.loc),
            ));
        }
        let names = self.parse_var_list("unchanged")?;
        for n in &names {
            self.unchanged_vars.insert(n.clone());
            self.next_vars.insert(n.clone());
        }
        Ok(make_unchanged(&names, self.decls, self.decl_by_name))
    }

    fn parse_havoc(&mut self) -> Result<RawBool, String> {
        let _ = self.take(Some("havoc"))?;
        if !self.allow_havoc {
            return Err(spec_err(
                format!(
                    "`havoc(...)` is only allowed in an `action` effect (not in `{}`)",
                    self.next_ctx
                ),
                Some(self.loc),
            ));
        }
        let names = self.parse_var_list("havoc")?;
        for n in &names {
            self.havoc_vars.insert(n.clone());
            self.next_vars.insert(n.clone());
        }
        Ok(RawBool::Havoc)
    }

    fn parse_lit(&mut self) -> Result<RawBool, String> {
        let tok = self.take(None)?;
        if is_non_value_tok(&tok) {
            return Err(spec_err(
                format!("Unsupported literal or expression form {}", py_repr(&tok)),
                Some(self.loc),
            ));
        }
        let (is_next, name) = self.split_var_tok(&tok)?;
        if is_reserved(&name) {
            return Err(spec_err(
                format!("Reserved word {} cannot be used as a variable in {}", py_repr(&name), py_repr(&tok)),
                Some(self.loc),
            ));
        }
        if !is_name(&name) {
            return Err(spec_err(
                format!("Unsupported literal or expression form {}", py_repr(&tok)),
                Some(self.loc),
            ));
        }

        if matches!(self.peek(), Some("<") | Some("<=") | Some(">") | Some(">=")) {
            let op = self.peek().unwrap();
            let kind = self
                .decl_by_name
                .get(&name)
                .map(|&di| kind_str(self.decls[di].kind))
                .unwrap_or("undeclared");
            return Err(spec_err(
                format!("Ordered comparison `{op}` is only supported on `int` variables, not {kind} {}", py_repr(&name)),
                Some(self.loc),
            ));
        }

        if matches!(self.peek(), Some("==") | Some("!=")) {
            let op = self.take(None)?;
            let mut neg_val = false;
            if self.peek() == Some("-") {
                let _ = self.take(Some("-"))?;
                neg_val = true;
            }
            let Some(nxt) = self.peek().map(str::to_string) else {
                return Err(spec_err(
                    format!("Expected value after `{tok}{op}`"),
                    Some(self.loc),
                ));
            };
            if is_non_value_tok(&nxt) {
                return Err(spec_err(
                    format!("Expected value after `{tok}{op}`"),
                    Some(self.loc),
                ));
            }
            let mut val_tok = self.take(None)?;
            if neg_val {
                val_tok = format!("-{val_tok}");
            }
            let orig = format!("{tok}{op}{val_tok}");
            let Some(&di) = self.decl_by_name.get(&name) else {
                return Err(spec_err(
                    format!("Undeclared variable '{name}' in '{orig}'"),
                    Some(self.loc),
                ));
            };
            let decl = &self.decls[di];
            if decl.kind == DeclKind::Bool {
                if neg_val {
                    return Err(spec_err(
                        format!(
                            "Unknown value or unsupported comparison in {}: {} is not a boolean `var`",
                            py_repr(&orig),
                            py_repr(&val_tok)
                        ),
                        Some(self.loc),
                    ));
                }
                let (rhs_is_next, rhs_name) = self.split_var_tok(&val_tok)?;
                if is_reserved(&rhs_name) {
                    return Err(spec_err(
                        format!("Reserved word {} cannot be used as a variable in {}", py_repr(&rhs_name), py_repr(&orig)),
                        Some(self.loc),
                    ));
                }
                if !is_name(&rhs_name) {
                    return Err(spec_err(
                        format!(
                            "Unknown value or unsupported comparison in {}: {} is not a boolean `var`",
                            py_repr(&orig),
                            py_repr(&val_tok)
                        ),
                        Some(self.loc),
                    ));
                }
                let Some(&rdi) = self.decl_by_name.get(&rhs_name) else {
                    return Err(spec_err(
                        format!("Undeclared variable '{rhs_name}' in '{orig}'"),
                        Some(self.loc),
                    ));
                };
                let rdecl = &self.decls[rdi];
                if rdecl.kind != DeclKind::Bool {
                    return Err(spec_err(
                        format!(
                            "Cannot compare boolean `var` {} with {} {} in {}",
                            py_repr(&name),
                            kind_str(rdecl.kind),
                            py_repr(&rhs_name),
                            py_repr(&orig)
                        ),
                        Some(self.loc),
                    ));
                }
                if is_next {
                    self.next_vars.insert(name.clone());
                }
                if rhs_is_next {
                    self.next_vars.insert(rhs_name.clone());
                }
                let l_lit = RawBool::Ast(BoolAst::Lit {
                    positive: true,
                    is_next,
                    atom_idx: decl.atom_slots[0],
                });
                let r_lit = RawBool::Ast(BoolAst::Lit {
                    positive: true,
                    is_next: rhs_is_next,
                    atom_idx: rdecl.atom_slots[0],
                });
                let iff = RawBool::Iff {
                    lhs: Box::new(l_lit),
                    rhs: Box::new(r_lit),
                    negated: false,
                };
                return Ok(if op == "==" { iff } else { RawBool::Not(Box::new(iff)) });
            }

            // decl.kind == Enum
            let in_vals = decl
                .values
                .iter()
                .position(|v| matches!(v, Val::Enum(s) if s == &val_tok));
            if !neg_val && (val_tok.starts_with("next.") || in_vals.is_none()) {
                let (rhs_is_next, rhs_name) = self.split_var_tok(&val_tok)?;
                if is_reserved(&rhs_name) {
                    return Err(spec_err(
                        format!("Reserved word {} cannot be used as a variable in {}", py_repr(&rhs_name), py_repr(&orig)),
                        Some(self.loc),
                    ));
                }
                if is_name(&rhs_name) && (rhs_is_next || self.decl_by_name.contains_key(&rhs_name)) {
                    let Some(&rdi) = self.decl_by_name.get(&rhs_name) else {
                        return Err(spec_err(
                            format!("Undeclared variable '{rhs_name}' in '{orig}'"),
                            Some(self.loc),
                        ));
                    };
                    let rdecl = &self.decls[rdi];
                    if rdecl.kind != DeclKind::Enum {
                        return Err(spec_err(
                            format!(
                                "Cannot compare enum {} with {} {} in {}",
                                py_repr(&name),
                                kind_str(rdecl.kind),
                                py_repr(&rhs_name),
                                py_repr(&orig)
                            ),
                            Some(self.loc),
                        ));
                    }
                    if decl.values != rdecl.values {
                        return Err(spec_err(
                            format!("enum value sets do not match in {}", py_repr(&orig)),
                            Some(self.loc),
                        ));
                    }
                    if is_next {
                        self.next_vars.insert(name.clone());
                    }
                    if rhs_is_next {
                        self.next_vars.insert(rhs_name.clone());
                    }
                    let pairs: Vec<RawBool> = decl
                        .atom_slots
                        .iter()
                        .zip(rdecl.atom_slots.iter())
                        .map(|(&s1, &s2)| {
                            RawBool::And(vec![
                                RawBool::Ast(BoolAst::Lit {
                                    positive: true,
                                    is_next,
                                    atom_idx: s1,
                                }),
                                RawBool::Ast(BoolAst::Lit {
                                    positive: true,
                                    is_next: rhs_is_next,
                                    atom_idx: s2,
                                }),
                            ])
                        })
                        .collect();
                    let eq_ast = if pairs.len() == 1 {
                        pairs.into_iter().next().unwrap()
                    } else {
                        RawBool::Or(pairs)
                    };
                    return Ok(if op == "==" { eq_ast } else { RawBool::Not(Box::new(eq_ast)) });
                }
            }

            if neg_val || !is_enum_val(&val_tok) {
                return Err(spec_err(
                    format!(
                        "Unknown value or unsupported comparison in {}: {} is not a declared value of enum {}",
                        py_repr(&orig),
                        py_repr(&val_tok),
                        py_repr(&name)
                    ),
                    Some(self.loc),
                ));
            }
            let Some(vi) = in_vals else {
                return Err(spec_err(
                    format!(
                        "Unknown value or unsupported comparison in {}: {} is not a declared value of enum {}",
                        py_repr(&orig),
                        py_repr(&val_tok),
                        py_repr(&name)
                    ),
                    Some(self.loc),
                ));
            };
            if let Some(&vdi) = self.decl_by_name.get(&val_tok) {
                if self.decls[vdi].kind == DeclKind::Enum {
                    return Err(spec_err(
                        format!(
                            "Ambiguous identifier {} in {}: matches both an enum value of {} and declared enum variable {}",
                            py_repr(&val_tok),
                            py_repr(&orig),
                            py_repr(&name),
                            py_repr(&val_tok)
                        ),
                        Some(self.loc),
                    ));
                }
            }
            if is_next {
                self.next_vars.insert(name.clone());
            }
            return Ok(RawBool::Ast(BoolAst::Lit {
                positive: op == "==",
                is_next,
                atom_idx: decl.atom_slots[vi],
            }));
        }

        let Some(&di) = self.decl_by_name.get(&name) else {
            return Err(spec_err(
                format!("Undeclared variable '{name}' in '{tok}'"),
                Some(self.loc),
            ));
        };
        let decl = &self.decls[di];
        if decl.kind != DeclKind::Bool {
            return Err(spec_err(
                format!(
                    "{} is an enum/int; compare it with a value (`{name}==v` / `{name}!=v`) in {}",
                    py_repr(&name),
                    py_repr(&tok)
                ),
                Some(self.loc),
            ));
        }
        if is_next {
            self.next_vars.insert(name.clone());
        }
        Ok(RawBool::Ast(BoolAst::Lit {
            positive: true,
            is_next,
            atom_idx: decl.atom_slots[0],
        }))
    }
}

/// Expressions in a map or audit option use the same parser and domain limits as the specification.
pub(crate) struct StateExpr<'a> {
    decls: &'a [Decl],
    names: HashMap<String, usize>,
    context: &'a str,
    file: Option<&'a str>,
}
impl<'a> StateExpr<'a> {
    pub(crate) fn new(spec: &'a Spec, context: &'a str, file: Option<&'a str>) -> Self {
        Self {
            decls: &spec.decls,
            names: spec
                .decls
                .iter()
                .enumerate()
                .map(|(i, d)| (d.name.clone(), i))
                .collect(),
            context,
            file,
        }
    }
    pub(crate) fn boolean(&self, s: &str, line_no: usize) -> Result<BoolAst, String> {
        parse_expr(
            s,
            self.decls,
            &self.names,
            false,
            self.context,
            Loc {
                file: self.file,
                line_no,
            },
        )
    }
    pub(crate) fn integer(&self, s: &str, line_no: usize) -> Result<IntAst, String> {
        let loc = Loc {
            file: self.file,
            line_no,
        };
        let mut p = ExprParser {
            tokens: tokenize_expr(s, loc)?,
            pos: 0,
            depth: 0,
            decls: self.decls,
            decl_by_name: &self.names,
            allow_next: false,
            allow_havoc: false,
            next_ctx: self.context,
            loc,
            next_vars: HashSet::new(),
            unchanged_vars: HashSet::new(),
            havoc_vars: HashSet::new(),
        };
        let expr = p.parse_int_expr()?;
        if let Some(t) = p.peek() {
            return Err(spec_err(
                format!("Unexpected trailing token {}", py_repr(t)),
                Some(loc),
            ));
        }
        Ok(expr)
    }
    pub(crate) fn compare(
        &self,
        op: &str,
        x: &IntAst,
        y: &IntAst,
        line_no: usize,
    ) -> Result<BoolAst, String> {
        lower_int_cmp(
            op,
            x,
            y,
            self.decls,
            &self.names,
            Loc {
                file: self.file,
                line_no,
            },
        )
        .map(raw_to_bool_ast)
    }
    pub(crate) fn rank(&self, x: &IntAst) -> Result<(BoolAst, BoolAst), String> {
        let nonneg = self.compare(">=", x, &IntAst::Const(0), 1)?;
        let next = x.next();
        let mut vars = Vec::new();
        collect_int_vars(x, &mut vars);
        collect_int_vars(&next, &mut vars);
        let prod = vars.iter().fold(1usize, |n, (_, v)| {
            n.saturating_mul(self.decls[self.names[v]].values.len())
        });
        let decreases = if prod <= MAX_INT_CMP_PRODUCT {
            self.compare("<", &next, x, 1)?
        } else {
            let (lo, hi) = x.bounds(self)?;
            if hi.saturating_sub(lo) > 512 {
                return Err("Ranking expression value span > 512".into());
            }
            let mut terms = vec![];
            for v in lo..hi {
                terms.push(BoolAst::And(vec![
                    self.compare(">=", x, &IntAst::Const(v + 1), 1)?,
                    self.compare("<", &next, &IntAst::Const(v + 1), 1)?,
                ]));
            }
            crate::cnf::make_or(terms)
        };
        Ok((nonneg, decreases))
    }
}
impl IntAst {
    pub(crate) fn next(&self) -> Self {
        match self {
            Self::Const(_) => self.clone(),
            Self::Var { name, .. } => Self::Var {
                is_next: true,
                name: name.clone(),
            },
            Self::Bin { op, lhs, rhs } => Self::Bin {
                op: *op,
                lhs: Box::new(lhs.next()),
                rhs: Box::new(rhs.next()),
            },
        }
    }
    pub(crate) fn evaluate(&self, spec: &Spec, vals: &[Val]) -> Result<i128, String> {
        let env = spec
            .decls
            .iter()
            .zip(vals)
            .filter_map(|(d, v)| match v {
                Val::Int(n) => Some(((false, d.name.clone()), *n)),
                _ => None,
            })
            .collect();
        eval_int(
            self,
            &env,
            Loc {
                file: None,
                line_no: 1,
            },
        )
    }
    fn bounds(&self, p: &StateExpr) -> Result<(i128, i128), String> {
        match self {
            Self::Const(v) => Ok((*v, *v)),
            Self::Var { name, .. } => {
                let vs = p.decls[p.names[name]].values.iter().filter_map(|v| {
                    if let Val::Int(i) = v {
                        Some(i128::from(*i))
                    } else {
                        None
                    }
                });
                Ok((
                    vs.clone().min().ok_or("empty rank domain")?,
                    vs.max().ok_or("empty rank domain")?,
                ))
            }
            Self::Bin { op, lhs, rhs } => {
                let (l, h) = lhs.bounds(p)?;
                let (a, b) = rhs.bounds(p)?;
                let (lo, hi) = if *op == '+' {
                    (l.checked_add(a), h.checked_add(b))
                } else {
                    (l.checked_sub(b), h.checked_sub(a))
                };
                Ok((
                    lo.ok_or("Integer arithmetic overflow")?,
                    hi.ok_or("Integer arithmetic overflow")?,
                ))
            }
        }
    }
}

fn parse_expr_with_next(
    expr: &str,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    allow_next: bool,
    next_ctx: &str,
    loc: Loc<'_>,
    allow_havoc: bool,
) -> Result<(BoolAst, HashSet<String>), String> {
    let tokens = tokenize_expr(expr, loc)?;
    let mut parser = ExprParser {
        tokens,
        pos: 0,
        depth: 0,
        decls,
        decl_by_name,
        allow_next,
        allow_havoc,
        next_ctx,
        loc,
        next_vars: HashSet::new(),
        unchanged_vars: HashSet::new(),
        havoc_vars: HashSet::new(),
    };
    let raw = parser.parse()?;
    Ok((raw_to_bool_ast(raw), parser.next_vars))
}

fn parse_expr(
    expr: &str,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    allow_next: bool,
    next_ctx: &str,
    loc: Loc<'_>,
) -> Result<BoolAst, String> {
    Ok(parse_expr_with_next(expr, decls, decl_by_name, allow_next, next_ctx, loc, false)?.0)
}

fn neg_bool_ast(node: BoolAst) -> BoolAst {
    match node {
        BoolAst::Const(b) => BoolAst::Const(!b),
        BoolAst::Lit { positive, is_next, atom_idx } => BoolAst::Lit {
            positive: !positive,
            is_next,
            atom_idx,
        },
        BoolAst::ActionTaken { positive, name, act_idx } => BoolAst::ActionTaken {
            positive: !positive,
            name,
            act_idx,
        },
        BoolAst::Not(sub) => *sub,
        other => BoolAst::Not(Box::new(other)),
    }
}

fn exactly_one(d: &Decl) -> Vec<BoolAst> {
    let mut clauses = Vec::new();
    let pos_lits: Vec<BoolAst> = d
        .atom_slots
        .iter()
        .map(|&slot| BoolAst::Lit {
            positive: true,
            is_next: false,
            atom_idx: slot,
        })
        .collect();
    clauses.push(BoolAst::Or(pos_lits));
    for i in 0..d.atom_slots.len() {
        for j in (i + 1)..d.atom_slots.len() {
            clauses.push(BoolAst::Or(vec![
                BoolAst::Lit {
                    positive: false,
                    is_next: false,
                    atom_idx: d.atom_slots[i],
                },
                BoolAst::Lit {
                    positive: false,
                    is_next: false,
                    atom_idx: d.atom_slots[j],
                },
            ]));
        }
    }
    clauses
}

/// Parse `.xry` source text into `cnf::Spec` without invoking Python.
pub fn parse_xry_spec(xry_text: &str) -> Result<Spec, String> {
    let lines: Vec<XryLine<'_>> = xry_text
        .split('\n')
        .enumerate()
        .map(|(i, t)| XryLine {
            text: t,
            file: None,
            line_no: i + 1,
        })
        .collect();
    parse_xry_resolved(&lines)
}

/// Parse pre-resolved `.xry` lines (preserving original `file` and `line_no` across `include`)
/// into `cnf::Spec`.
pub fn parse_xry_resolved(resolved_lines: &[XryLine<'_>]) -> Result<Spec, String> {
    let lines = validate_resolved_lines(resolved_lines)?;
    let mut steps: usize = 0;
    let mut steps_loc: Option<Loc<'_>> = None;
    let mut mode = Mode::Bmc;
    let mut seen_mode = false;

    let mut decls: Vec<Decl> = Vec::new();
    let mut decl_by_name: HashMap<String, usize> = HashMap::new();
    let mut num_atoms: usize = 0;
    let mut one_hot: Vec<BoolAst> = Vec::new();

    struct ActionRaw<'a> {
        loc: Loc<'a>,
        name: String,
        guard_str: String,
        effect_str: String,
    }
    let mut actions_raw: Vec<ActionRaw<'_>> = Vec::new();
    let mut rules_raw: Vec<(Loc<'_>, &str, String)> = Vec::new();
    let mut safety_raw: Vec<(Loc<'_>, &str, String)> = Vec::new();
    let mut init_raw: Vec<(Loc<'_>, String)> = Vec::new();
    let mut trans_raw: Vec<(Loc<'_>, String)> = Vec::new();
    let mut ev_raw: Vec<(Loc<'_>, String)> = Vec::new();
    let mut ae_raw: Vec<(Loc<'_>, String)> = Vec::new();
    let mut fair_raw: Vec<(Loc<'_>, String)> = Vec::new();
    let mut wf_raw: Vec<(Loc<'_>, String)> = Vec::new();
    let mut sf_raw: Vec<(Loc<'_>, String)> = Vec::new();

    let check_decl_name = |raw_name: &str, line: &str, decl_by: &HashMap<String, usize>, loc: Loc<'_>| -> Result<String, String> {
        let name = raw_name.trim();
        if !is_name(name) {
            return Err(spec_err(
                format!("Invalid name {} in {} (use letters, digits and _)", py_repr(name), py_repr(line)),
                Some(loc),
            ));
        }
        if is_reserved(name) {
            return Err(spec_err(
                format!("{} is a reserved word and cannot be declared: {}", py_repr(name), py_repr(line)),
                Some(loc),
            ));
        }
        if decl_by.contains_key(name) {
            return Err(spec_err(
                format!(
                    "{} is already declared ({}); each var/enum/int name may be declared once",
                    py_repr(name),
                    py_repr(line)
                ),
                Some(loc),
            ));
        }
        Ok(name.to_string())
    };

    for (xl, raw_line) in resolved_lines.iter().zip(lines.iter()) {
        let loc = Loc {
            file: xl.file,
            line_no: xl.line_no,
        };
        let line = strip_inline_comment(raw_line).trim();
        if line.is_empty() {
            continue;
        }
        if let Some(rest) = line.strip_prefix("mode ") {
            if seen_mode {
                return Err(spec_err("Duplicate `mode` directive", Some(loc)));
            }
            seen_mode = true;
            let raw_mode = rest.trim();
            mode = Mode::parse(raw_mode).map_err(|_| {
                spec_err(
                    format!(
                        "Unknown mode {} (expected one of: bmc, induction, ltl, ltl_complete)",
                        py_repr(raw_mode)
                    ),
                    Some(loc),
                )
            })?;
        } else if let Some(rest) = line.strip_prefix("steps ") {
            let arg = rest.trim();
            if !is_digits(arg) {
                return Err(spec_err(
                    format!("`steps` needs a non-negative integer: {}", py_repr(line)),
                    Some(loc),
                ));
            }
            if steps_loc.is_some() {
                return Err(spec_err("Duplicate `steps` directive", Some(loc)));
            }
            steps = arg
                .parse()
                .map_err(|_| spec_err("`steps` integer overflow", Some(loc)))?;
            steps_loc = Some(loc);
        } else if let Some(rest) = line.strip_prefix("var ") {
            let name = check_decl_name(rest, line, &decl_by_name, loc)?;
            let di = decls.len();
            decl_by_name.insert(name.clone(), di);
            decls.push(Decl {
                name,
                kind: DeclKind::Bool,
                values: Vec::new(),
                atom_slots: vec![num_atoms],
            });
            num_atoms += 1;
        } else if let Some(rest) = line.strip_prefix("enum ") {
            let Some((lhs, rhs)) = rest.split_once('=') else {
                return Err(spec_err(
                    format!("`enum` needs the form `enum <name> = v1 | v2 ...`: {}", py_repr(line)),
                    Some(loc),
                ));
            };
            let name = check_decl_name(lhs, line, &decl_by_name, loc)?;
            let vals: Vec<String> = rhs.split('|').map(|v| v.trim().to_string()).collect();
            if vals.len() > MAX_DOMAIN_VALUES {
                return Err(spec_err(
                    format!(
                        "{} has {} values; an enum/int may have at most {MAX_DOMAIN_VALUES}",
                        py_repr(&name),
                        vals.len()
                    ),
                    Some(loc),
                ));
            }
            let mut seen_v = HashSet::new();
            for v in &vals {
                if !is_enum_val(v) {
                    return Err(spec_err(
                        format!("Invalid enum value {} in {}", py_repr(v), py_repr(line)),
                        Some(loc),
                    ));
                }
                if is_reserved(v) {
                    return Err(spec_err(
                        format!("{} is a reserved word and cannot be an enum value: {}", py_repr(v), py_repr(line)),
                        Some(loc),
                    ));
                }
                if !seen_v.insert(v.clone()) {
                    return Err(spec_err(
                        format!("duplicate value {} in enum {}: {}", py_repr(v), py_repr(&name), py_repr(line)),
                        Some(loc),
                    ));
                }
            }
            let mut atom_slots = Vec::with_capacity(vals.len());
            let mut val_objs = Vec::with_capacity(vals.len());
            for v in vals {
                atom_slots.push(num_atoms);
                num_atoms += 1;
                val_objs.push(Val::Enum(v));
            }
            let d = Decl {
                name: name.clone(),
                kind: DeclKind::Enum,
                values: val_objs,
                atom_slots,
            };
            one_hot.extend(exactly_one(&d));
            let di = decls.len();
            decl_by_name.insert(name, di);
            decls.push(d);
        } else if let Some(rest) = line.strip_prefix("int ") {
            let rtrim = rest.trim();
            let Some((raw_name, range_s)) = rtrim.split_once(char::is_whitespace) else {
                return Err(spec_err(
                    format!("`int` needs the form `int <name> lo..hi` with lo <= hi: {}", py_repr(line)),
                    Some(loc),
                ));
            };
            let Some((lo_s, hi_s)) = range_s.trim().split_once("..") else {
                return Err(spec_err(
                    format!("`int` needs the form `int <name> lo..hi` with lo <= hi: {}", py_repr(line)),
                    Some(loc),
                ));
            };
            let lo: i64 = lo_s.trim().parse().map_err(|_| {
                spec_err(
                    format!("`int` needs the form `int <name> lo..hi` with lo <= hi: {}", py_repr(line)),
                    Some(loc),
                )
            })?;
            let hi: i64 = hi_s.trim().parse().map_err(|_| {
                spec_err(
                    format!("`int` needs the form `int <name> lo..hi` with lo <= hi: {}", py_repr(line)),
                    Some(loc),
                )
            })?;
            if lo > hi {
                return Err(spec_err(
                    format!("`int` needs the form `int <name> lo..hi` with lo <= hi: {}", py_repr(line)),
                    Some(loc),
                ));
            }
            let name = check_decl_name(raw_name, line, &decl_by_name, loc)?;
            let width_i = (hi as i128) - (lo as i128) + 1;
            if width_i > MAX_DOMAIN_VALUES as i128 {
                return Err(spec_err(
                    format!(
                        "{} has too many values; an enum/int may have at most {MAX_DOMAIN_VALUES}",
                        py_repr(&name)
                    ),
                    Some(loc),
                ));
            }
            let width = width_i as usize;
            let mut atom_slots = Vec::with_capacity(width);
            let mut val_objs = Vec::with_capacity(width);
            for iv in lo..=hi {
                atom_slots.push(num_atoms);
                num_atoms += 1;
                val_objs.push(Val::Int(iv));
            }
            let d = Decl {
                name: name.clone(),
                kind: DeclKind::Int,
                values: val_objs,
                atom_slots,
            };
            one_hot.extend(exactly_one(&d));
            let di = decls.len();
            decl_by_name.insert(name, di);
            decls.push(d);
        } else if let Some(rest) = line.strip_prefix("action ") {
            let body = rest.trim();
            let Some((aname_raw, rhs)) = body.split_once(':') else {
                return Err(spec_err(
                    "`action` needs the form `action <name>: <guard> => <effect>`",
                    Some(loc),
                ));
            };
            let aname = aname_raw.trim();
            if !is_name(aname) {
                return Err(spec_err(
                    format!("Invalid action name {} in {}", py_repr(aname), py_repr(line)),
                    Some(loc),
                ));
            }
            if is_reserved(aname) {
                return Err(spec_err(
                    format!(
                        "{} is a reserved word and cannot be an action name: {}",
                        py_repr(aname),
                        py_repr(line)
                    ),
                    Some(loc),
                ));
            }
            let Some((g_str, e_str)) = rhs.split_once("=>") else {
                return Err(spec_err(
                    "`action` needs the form `action <name>: <guard> => <effect>` (use `=>` between guard and effect)",
                    Some(loc),
                ));
            };
            actions_raw.push(ActionRaw {
                loc,
                name: aname.to_string(),
                guard_str: g_str.trim().to_string(),
                effect_str: e_str.trim().to_string(),
            });
        } else if let Some(rest) = line.strip_prefix("rule ") {
            let expr_str = rest.trim();
            if expr_str.is_empty() {
                return Err(spec_err(format!("Unsupported syntax: {line}"), Some(loc)));
            }
            rules_raw.push((loc, "rule", expr_str.to_string()));
        } else if let Some(rest) = line.strip_prefix("assume ") {
            let expr_str = rest.trim();
            if expr_str.is_empty() {
                return Err(spec_err(format!("Unsupported syntax: {line}"), Some(loc)));
            }
            rules_raw.push((loc, "assume", expr_str.to_string()));
        } else if let Some(rest) = line.strip_prefix("forbid ") {
            let expr_str = rest.trim();
            if expr_str.is_empty() {
                return Err(spec_err(format!("Unsupported syntax: {line}"), Some(loc)));
            }
            safety_raw.push((loc, "forbid", expr_str.to_string()));
        } else if let Some(rest) = line.strip_prefix("invariant ") {
            let expr_str = rest.trim();
            if expr_str.is_empty() {
                return Err(spec_err(format!("Unsupported syntax: {line}"), Some(loc)));
            }
            safety_raw.push((loc, "invariant", expr_str.to_string()));
        } else if let Some(rest) = line.strip_prefix("init ") {
            init_raw.push((loc, rest.trim().to_string()));
        } else if let Some(rest) = line.strip_prefix("trans ") {
            trans_raw.push((loc, rest.trim().to_string()));
        } else if let Some(rest) = line.strip_prefix("eventually ") {
            ev_raw.push((loc, rest.trim().to_string()));
        } else if let Some(rest) = line.strip_prefix("always_eventually ") {
            ae_raw.push((loc, rest.trim().to_string()));
        } else if let Some(rest) = line.strip_prefix("fair ") {
            fair_raw.push((loc, rest.trim().to_string()));
        } else if let Some(rest) = line.strip_prefix("weak_fair ") {
            wf_raw.push((loc, rest.trim().to_string()));
        } else if let Some(rest) = line.strip_prefix("strong_fair ") {
            sf_raw.push((loc, rest.trim().to_string()));
        } else {
            return Err(spec_err(format!("Unsupported syntax: {line}"), Some(loc)));
        }
    }

    let mut seen_actions: HashSet<String> = HashSet::new();
    for ar in &actions_raw {
        if decl_by_name.contains_key(&ar.name) {
            return Err(spec_err(
                format!("Action name {} collides with a declared variable", py_repr(&ar.name)),
                Some(ar.loc),
            ));
        }
        if !seen_actions.insert(ar.name.clone()) {
            return Err(spec_err(
                format!("Action {} is already declared", py_repr(&ar.name)),
                Some(ar.loc),
            ));
        }
    }

    if matches!(mode, Mode::Bmc | Mode::Induction) {
        if let Some((loc, _)) = ev_raw.first() {
            return Err(spec_err(
                format!("`eventually` requires `mode ltl` or `mode ltl_complete` (mode is {})", mode.as_str()),
                Some(*loc),
            ));
        }
        if let Some((loc, _)) = ae_raw.first() {
            return Err(spec_err(
                format!("`always_eventually` requires `mode ltl` or `mode ltl_complete` (mode is {})", mode.as_str()),
                Some(*loc),
            ));
        }
        for (fkw, list) in [("fair", &fair_raw), ("weak_fair", &wf_raw), ("strong_fair", &sf_raw)] {
            if let Some((loc, _)) = list.first() {
                return Err(spec_err(
                    format!("`{fkw}` requires `mode ltl` or `mode ltl_complete` (mode is {})", mode.as_str()),
                    Some(*loc),
                ));
            }
        }
        if safety_raw.is_empty() {
            return Err(format!(
                "`mode {}` needs at least one `forbid` (or `invariant`) property; nothing to verify",
                mode.as_str()
            ));
        }
    } else {
        if let Some((s_loc, s_kw, _)) = safety_raw.first() {
            return Err(spec_err(
                format!("`{s_kw}` is a safety property; use `mode bmc` or `mode induction`"),
                Some(*s_loc),
            ));
        }
        if steps < 1 {
            return Err(spec_err(
                format!("`mode {}` requires `steps >= 1` for lasso loop detection.", mode.as_str()),
                steps_loc,
            ));
        }
        if ev_raw.is_empty() && ae_raw.is_empty() {
            return Err(format!(
                "`mode {}` requires at least one `eventually` or `always_eventually`.",
                mode.as_str()
            ));
        }
    }

    let mut inits = Vec::with_capacity(init_raw.len());
    for (loc, e) in &init_raw {
        inits.push(parse_expr(e, &decls, &decl_by_name, false, "init", *loc)?);
    }
    let mut rules = one_hot;
    for (loc, kw, e) in &rules_raw {
        rules.push(parse_expr(e, &decls, &decl_by_name, false, kw, *loc)?);
    }
    let mut transitions = Vec::with_capacity(trans_raw.len());
    for (loc, e) in &trans_raw {
        transitions.push(parse_expr(e, &decls, &decl_by_name, true, "trans", *loc)?);
    }
    let mut forbids = Vec::with_capacity(safety_raw.len());
    for (loc, kw, e) in &safety_raw {
        let ast = parse_expr(e, &decls, &decl_by_name, false, kw, *loc)?;
        forbids.push(if *kw == "forbid" { ast } else { neg_bool_ast(ast) });
    }
    let mut eventuallies = Vec::with_capacity(ev_raw.len());
    for (loc, e) in &ev_raw {
        eventuallies.push(parse_expr(e, &decls, &decl_by_name, false, "eventually", *loc)?);
    }
    let mut always_eventuallies = Vec::with_capacity(ae_raw.len());
    for (loc, e) in &ae_raw {
        let ast = parse_expr(e, &decls, &decl_by_name, false, "always_eventually", *loc)?;
        let BoolAst::Imp(lhs, rhs) = ast else {
            return Err(spec_err(
                format!("`always_eventually` needs the form `<trig> -> <goal>`: {}", py_repr(e)),
                Some(*loc),
            ));
        };
        always_eventuallies.push((*lhs, *rhs));
    }

    let all_decl_names: Vec<String> = decls.iter().map(|d| d.name.clone()).collect();
    let mut actions = Vec::with_capacity(actions_raw.len());
    let mut act_idx_by_name: HashMap<String, usize> = HashMap::with_capacity(actions_raw.len());
    for (ai, ar) in actions_raw.iter().enumerate() {
        let g_ctx = format!("action {} guard", ar.name);
        let e_ctx = format!("action {} effect", ar.name);
        let guard = parse_expr(&ar.guard_str, &decls, &decl_by_name, false, &g_ctx, ar.loc)?;
        let (mut effect, modified) =
            parse_expr_with_next(&ar.effect_str, &decls, &decl_by_name, true, &e_ctx, ar.loc, true)?;
        let frame_vars: Vec<String> = all_decl_names
            .iter()
            .filter(|v| !modified.contains(*v))
            .cloned()
            .collect();
        if !frame_vars.is_empty() {
            let frame_ast = make_unchanged_bool_ast(&frame_vars, &decls, &decl_by_name);
            effect = BoolAst::And(vec![effect, frame_ast]);
        }
        act_idx_by_name.insert(ar.name.clone(), ai);
        actions.push(ActionSpec {
            name: ar.name.clone(),
            guard,
            effect,
        });
    }

    let mut justices: Vec<BoolAst> = Vec::new();
    let mut compassions: Vec<(BoolAst, BoolAst)> = Vec::new();

    for (loc, arg) in &fair_raw {
        if is_name(arg) {
            if let Some(&ai) = act_idx_by_name.get(arg) {
                justices.push(BoolAst::ActionTaken {
                    positive: true,
                    name: arg.clone(),
                    act_idx: ai,
                });
                continue;
            }
        }
        justices.push(parse_expr(arg, &decls, &decl_by_name, true, "fair", *loc)?);
    }

    for (loc, arg) in &wf_raw {
        if is_name(arg) && !is_reserved(arg) {
            if let Some(&ai) = act_idx_by_name.get(arg) {
                let guard = actions[ai].guard.clone();
                justices.push(BoolAst::Or(vec![
                    neg_bool_ast(guard),
                    BoolAst::ActionTaken {
                        positive: true,
                        name: arg.clone(),
                        act_idx: ai,
                    },
                ]));
                continue;
            }
            if !decl_by_name.contains_key(arg) {
                return Err(spec_err(
                    format!("Unknown action {} in `weak_fair` (expected an `action` name or `<enabled> -> <taken>`)", py_repr(arg)),
                    Some(*loc),
                ));
            }
            return Err(spec_err(
                "`weak_fair` needs an action name or `<enabled> -> <taken>`",
                Some(*loc),
            ));
        }
        let ast = parse_expr(arg, &decls, &decl_by_name, true, "weak_fair", *loc)?;
        let BoolAst::Imp(lhs, rhs) = ast else {
            return Err(spec_err(
                "`weak_fair` needs an action name or `<enabled> -> <taken>`",
                Some(*loc),
            ));
        };
        justices.push(BoolAst::Or(vec![neg_bool_ast(*lhs), *rhs]));
    }

    for (loc, arg) in &sf_raw {
        if is_name(arg) && !is_reserved(arg) {
            if let Some(&ai) = act_idx_by_name.get(arg) {
                let guard = actions[ai].guard.clone();
                compassions.push((
                    guard,
                    BoolAst::ActionTaken {
                        positive: true,
                        name: arg.clone(),
                        act_idx: ai,
                    },
                ));
                continue;
            }
            if !decl_by_name.contains_key(arg) {
                return Err(spec_err(
                    format!("Unknown action {} in `strong_fair` (expected an `action` name or `<enabled> -> <taken>`)", py_repr(arg)),
                    Some(*loc),
                ));
            }
            return Err(spec_err(
                "`strong_fair` needs an action name or `<enabled> -> <taken>`",
                Some(*loc),
            ));
        }
        let ast = parse_expr(arg, &decls, &decl_by_name, true, "strong_fair", *loc)?;
        let BoolAst::Imp(lhs, rhs) = ast else {
            return Err(spec_err(
                "`strong_fair` needs an action name or `<enabled> -> <taken>`",
                Some(*loc),
            ));
        };
        compassions.push((*lhs, *rhs));
    }

    Ok(Spec {
        mode,
        steps,
        decls,
        num_atoms,
        inits,
        rules,
        transitions,
        actions,
        forbids,
        eventuallies,
        always_eventuallies,
        justices,
        compassions,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;
    use xiryu_decl_ir::templates::BUILTIN_TEMPLATES;

    use crate::json::parse_json;
    use crate::solver::SolverConfig;
    use crate::tv::{validate_translation, BSemantics};

    #[test]
    fn parses_every_non_error_builtin_example_via_path_a_and_path_b() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
        let tdir = repo_root.join("xiryu-forge/declarative_templates");
        let cad_bin = format!("cadical{}", std::env::consts::EXE_SUFFIX);
        let ker_bin = format!("xiryu-kernel{}", std::env::consts::EXE_SUFFIX);
        let cadical = std::env::var_os("XIRYU_CADICAL")
            .map(std::path::PathBuf::from)
            .filter(|p| p.is_file())
            .or_else(|| {
                std::env::var_os("PATH").and_then(|pv| {
                    std::env::split_paths(&pv)
                        .map(|d| d.join(&cad_bin))
                        .find(|p| p.is_file())
                })
            });
        let kernel = [
            repo_root.join(format!("xiryu-kernel/target/release/{ker_bin}")),
            repo_root.join(format!("xiryu-kernel/target/debug/{ker_bin}")),
        ]
        .into_iter()
        .find(|p| p.is_file());
        let cfg = match (cadical, kernel) {
            (Some(c), Some(k)) => Some(SolverConfig {
                cadical: c,
                kernel: k,
                threads: 2,
                skip_protocol_check: false,
                cancel: None,
                parent_cancel: None,
            }),
            _ => None,
        };

        for (i, (name, _)) in BUILTIN_TEMPLATES.iter().enumerate() {
            let schema = load_declarative_schema_from_source(name, None, Some(&tdir)).unwrap();
            for (j, ex) in schema.examples.iter().enumerate() {
                if ex.expect == "SPEC ERROR" {
                    continue;
                }
                let sname = format!("{name}#example:{}", ex.name);
                let opts = ParseOptions {
                    source_name: Some(&sname),
                    ..Default::default()
                };
                let decl_spec = parse_declarative_spec(&schema, &ex.spec, &opts).unwrap();

                // Path A -> xry_parser
                let xry = xiryu_decl_xry::emit_xry(&decl_spec);
                let spec_a = parse_xry_spec(&xry)
                    .unwrap_or_else(|e| panic!("{sname}: Path A parse_xry_spec failed: {e}\n{xry}"));

                // Path B -> tv::BSemantics
                let sem_obj = xiryu_decl_semantics::build_semantics(&decl_spec).unwrap();
                let tv_j = parse_json(&sem_obj.to_tv_json()).unwrap();
                let sem_b = BSemantics::from_json(&tv_j)
                    .unwrap_or_else(|e| panic!("{sname}: Path B BSemantics::from_json failed: {e}"));

                assert_eq!(spec_a.mode, sem_b.mode, "{sname}: mode mismatch");
                assert_eq!(spec_a.steps, sem_b.horizon, "{sname}: horizon mismatch");
                assert_eq!(spec_a.decls.len(), sem_b.vars.len(), "{sname}: var count mismatch");

                // When CaDiCaL + xiryu-kernel are present, run 1-step DRAT TV on all examples.
                if let Some(ref scfg) = cfg {
                    let _ = (i, j);
                    let tv_res = validate_translation(scfg, &sem_b, &spec_a).unwrap();
                    assert_eq!(
                        tv_res.status, "PASS",
                        "{sname}: 1-step TV failed: {}",
                        tv_res.reason
                    );
                }
            }
        }
    }

    #[test]
    fn handles_non_ascii_large_int_and_depth_without_panic() {
        // Non-ASCII operator / token returns clean Err, never slices inside UTF-8 codepoint
        assert!(parse_xry_spec("mode bmc\nsteps 1\nvar a\nforbid aα\n").is_err());
        assert!(parse_xry_spec("mode bmc\nsteps 1\nvar a\nforbid α\n").is_err());

        // B3: v + i64::MAX > 1 where v in 2..2 must evaluate true (Const(true)), never wrap to negative
        let xry_ovf = "mode bmc\nsteps 1\nint v 2..2\ninit true\ntrans true\nforbid (v + 9223372036854775807) > 1\n";
        let sp = parse_xry_spec(xry_ovf).unwrap();
        assert_eq!(sp.forbids.len(), 1);
        assert!(matches!(sp.forbids[0], BoolAst::Const(true)));

        // Excessive nesting returns clean Err instead of stack overflow
        let deep = format!("{}true{}", "(".repeat(300), ")".repeat(300));
        assert!(parse_xry_spec(&format!("mode bmc\nsteps 1\nvar a\nforbid {deep}\n")).is_err());
    }
}
