//! Standalone `.xry` parser lowering `.xry` source text directly into `cnf::Spec`.
//! Also serves Python callers through the forge worker.

use std::collections::{BTreeMap, HashMap, HashSet};

use crate::cnf::{
    find_internal_name, publicize_text, ActionOrigin, ActionSpec, BoolAst, Decl, DeclKind, InitOrigin, MapInfo, MapKey, Mode, Spec,
    Val,
};

const MAX_DOMAIN_VALUES: usize = 1024;
const MAX_INT_CMP_PRODUCT: usize = 4096;
/// Cartesian product cap on distinct symbolic index variables in one atomic expression (Issue #119 Phase 3).
const MAX_SYM_INDEX_PRODUCT: usize = 4096;
const MAX_XRY_DEPTH: usize = 256;
/// Largest nesting depth of one expression (`expr_depth`, Issue #126; `bmc_compiler.MAX_EXPR_DEPTH`),
/// checked on the tokens before any recursive parsing. It also bounds the parser's own `depth`
/// counter far below `MAX_XRY_DEPTH`, which is no longer reachable from an expression.
pub(crate) const MAX_EXPR_DEPTH: usize = xiryu_decl_ir::depth::EXPR_NESTING_LIMIT;
// Finite maps / sets (Issue #119, Phase 1). Map keys and int endpoints of
// map declarations must fit in an i64.
/// Value-exclusivity clauses of one map (|K| * C(|V|, 2)) may not exceed one 1024-value enum.
const MAX_MAP_EXCLUSIVITY: u128 = (MAX_DOMAIN_VALUES as u128) * (MAX_DOMAIN_VALUES as u128 - 1) / 2;
/// Indexed-action instances in total.
const MAX_ACTION_INSTANCES: usize = 4096;
/// Estimated clauses per transition (S + F + A + B); only specs that declare a map or set are checked.
/// Calibrated in #128 (design §6): a spec at the limit, steps 2, checks in about 3 minutes.
pub(crate) const MAX_CLAUSES_PER_TRANSITION: u64 = 250_000;
/// Estimated clauses (`raw_cost`, every quantifier expanded) of one property: `init`, `forbid`,
/// `invariant`, `eventually`, `always_eventually`, fairness, and the expressions of `structure` and
/// `refine` options (Issue #136). These are outside the transition estimate; without a bound a `count`
/// over large lowered bodies exhausted memory. Calibrated on Linux: a property at about 3M clauses
/// checks in about 0.3 GiB RSS and 1 s per step; the largest property in the test corpus is about 2M.
pub(crate) const MAX_PROPERTY_CLAUSES: u64 = 4_000_000;
/// Aggregate expansion limits (#141). Keep a full-size property at steps 1 within budget.
const MAX_SPEC_PROPERTY_CLAUSES: u64 = 16_000_000;
const MAX_OPTION_CLAUSES: u64 = 8_000_000;
const MAX_GENERATED_CLAUSES: u64 = 8_000_000;
const MAX_MAP_CELLS: usize = 250_000;

/// Expression nodes (`RawBool` / `BoolAst` values) the expression parser may build for one
/// specification, all of its formulas together (Issue #136). Every node is charged before it is built,
/// where it is built: literals and connectives, lowered comparisons (an `int` equality is one
/// implication per value), `unchanged(...)`, quantifier joins, `count` terms and their references to the
/// shared copies, and the copies a `count` folds away. Parsing therefore stops before memory fills,
/// however the nodes are spread over formulas and copies. The budget covers parsing only: the expansion
/// of shared `count` copies, one-hot and frame constraints and map cells have separate estimates.
/// The process memory cap (`mem_cap`) also covers the resulting CNF. A `StateExpr` (`structure` / `refine`
/// options, a mapping file) has a budget of its own. Calibrated on Linux (release build): specs stopped at
/// the budget peak at 136 to 413 MiB RSS over six input shapes (about 50 bytes per node at most); the
/// largest spec of the `--fast` suite builds 29,795 nodes.
pub(crate) const MAX_SPEC_NODES: u64 = 8_000_000;

/// Whether `msg` is one of the size limits of Issue #136 (`structure --monotone` reports it rather
/// than the integer parser's error).
pub(crate) fn is_formula_size_error(msg: &str) -> bool {
    msg.contains("the limit for one property") || msg.contains("the limit for one specification")
}

/// The `MAX_SPEC_NODES` budget of one specification (or of one `StateExpr`), shared by every
/// `ExprParser` built for it, the quantifier copies' parsers included.
pub(crate) struct NodeBudget {
    used: std::cell::Cell<u64>,
    limit: u64,
    used_havoc_or_unchanged: std::cell::Cell<bool>,
}

impl NodeBudget {
    pub(crate) fn new() -> Self {
        Self::with_limit(MAX_SPEC_NODES)
    }

    fn with_limit(limit: u64) -> Self {
        Self {
            used: std::cell::Cell::new(0),
            limit,
            used_havoc_or_unchanged: std::cell::Cell::new(false),
        }
    }

    /// Charges `n` nodes that are about to be built for `ctx`; over the limit is a SPEC ERROR, and
    /// the nodes are not built.
    fn charge(&self, n: u64, ctx: &str, loc: Loc<'_>) -> Result<(), String> {
        let used = self.used.get().saturating_add(n);
        self.used.set(used);
        if used > self.limit {
            return Err(spec_err(
                format!(
                    "`{ctx}` takes the expressions over {} expression nodes (formulas before it included; \
                     quantifier copies, `count` terms and lowered comparisons counted as built), the limit for one \
                     specification; use smaller maps or domains, or fewer quantified formulas",
                    self.limit
                ),
                Some(loc),
            ));
        }
        Ok(())
    }
}

// Quantifiers over a map's keys (Issue #119, Phase 1b).
const QUANT_KWS: [&str; 3] = ["forall", "exists", "count"];
/// Nested quantifiers: product of the key counts along one nesting chain.
const MAX_QUANT_PRODUCT: usize = 4096;
/// `count(...)`: terms of one combinatorial expansion (as DSFL).
const MAX_COUNT_TERMS: u64 = 50_000;
/// Size of an expression with every quantifier expanded, in tokens.
/// Checked before each copy and each `count` expansion is built.
const MAX_QUANT_EXPANSION: u64 = 4_000_000;
/// Quantifiers nested inside one another (checked before the body is parsed).
const MAX_QUANT_DEPTH: usize = 16;

/// The keyword of `tok` if it is `forall` / `exists` / `count`.
fn quant_kw(tok: &str) -> Option<&'static str> {
    QUANT_KWS.iter().copied().find(|k| *k == tok)
}

/// Whether a `:` after `tokens` (plus `last`, if any) ends a quantifier header `forall ( k in m`
/// (`_quant_colon`). Anywhere else `:` stays an unexpected character, as before.
fn quant_colon(tokens: &[String], last: Option<&str>) -> bool {
    let mut t: Vec<&str> = tokens.iter().rev().take(5).map(String::as_str).collect();
    t.reverse();
    if let Some(l) = last {
        if !t.is_empty() && t.len() == 5 {
            t.remove(0);
        }
        t.push(l);
    }
    t.len() == 5 && quant_kw(t[0]).is_some() && t[1] == "(" && is_name(t[2]) && t[3] == "in" && is_name(t[4])
}

/// C(n, m), or any value above `cap` once it exceeds `cap`.
fn comb_capped(n: usize, m: usize, cap: u64) -> u64 {
    let m = m.min(n - m);
    let mut c: u128 = 1;
    for i in 0..m {
        c = c * (n - i) as u128 / (i + 1) as u128;
        if c > u128::from(cap) {
            return cap + 1;
        }
    }
    c as u64
}

/// If a quantifier header `forall ( k in m :` starts at `tokens[i]`, the index after its closing `)`
/// (or `tokens.len()` when it is unclosed); else `None` (`_quant_span_end`).
fn quant_span_end(tokens: &[String], i: usize) -> Option<usize> {
    if !(quant_kw(&tokens[i]).is_some()
        && i + 5 < tokens.len()
        && tokens[i + 5] == ":"
        && tokens[i + 1] == "("
        && tokens[i + 3] == "in")
    {
        return None;
    }
    let mut depth = 0usize;
    for (j, t) in tokens.iter().enumerate().skip(i + 6) {
        if t == "(" {
            depth += 1;
        } else if t == ")" {
            if depth == 0 {
                return Some(j + 1);
            }
            depth -= 1;
        }
    }
    Some(tokens.len())
}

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

use crate::py_text::py_repr;

fn kind_str(kind: DeclKind) -> &'static str {
    match kind {
        DeclKind::Bool => "bool",
        DeclKind::Enum => "enum",
        DeclKind::Int => "int",
    }
}

pub(crate) fn strip_inline_comment(line: &str) -> &str {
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

/// A character of a name token in a `.xry` expression: ASCII letters and digits, `_` and `.`
/// (`bmc_compiler._is_name_char`, Issue #127). Any other character ends the token.
fn is_name_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_' || c == '.'
}

fn tokenize_expr(expr: &str, loc: Loc<'_>) -> Result<Vec<String>, String> {
    let mut tokens = Vec::new();
    let bytes = expr.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    while i < n {
        let ch = expr[i..].chars().next().unwrap();
        if crate::py_text::py_isspace(ch) {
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
        if b == b':' && quant_colon(&tokens, None) {
            tokens.push(":".to_string());
            i += 1;
            continue;
        }
        if is_name_char(ch) {
            let start = i;
            let mut token: Option<String> = None;
            while i < n {
                let c = expr[i..].chars().next().unwrap();
                if crate::py_text::py_isspace(c)
                    || matches!(c, '(' | ')' | ',' | '+' | '-' | '<' | '>' | '#')
                {
                    break;
                }
                if c == ':' && quant_colon(&tokens, Some(&expr[start..i])) {
                    break;
                }
                if bytes[i..].starts_with(b"<->")
                    || (i + 2 <= n && matches!(&bytes[i..i + 2], b"->" | b"==" | b"!=" | b"<=" | b">="))
                {
                    break;
                }
                if is_name_char(c) {
                    i += c.len_utf8();
                } else if c == '[' {
                    if !expr[start..i].is_ascii() {
                        return Err(spec_err(
                            format!(
                                "Unexpected token starting at {} in {}",
                                py_repr(&expr[start..]),
                                py_repr(expr)
                            ),
                            Some(loc),
                        ));
                    }
                    // Map cell `m[k]` / `m[k1,k2]` / `next.m[k1,k2]` (Issue #119): one token with
                    // spaces inside the brackets dropped around keys and commas. Resolved by
                    // `resolve_map_tokens`.
                    let close = expr[i..].find(']').map(|k| i + k);
                    let parsed_keys: Option<Vec<&str>> = close.and_then(|c| {
                        let inner = &expr[i + 1..c];
                        let parts: Vec<&str> = inner.split(',').map(crate::py_text::py_strip).collect();
                        (!parts.is_empty() && parts.iter().all(|k| is_map_key_token(k))).then_some(parts)
                    });
                    let Some(keys) = parsed_keys else {
                        let shown = match close {
                            Some(c) => &expr[start..=c],
                            None => &expr[start..],
                        };
                        return Err(spec_err(
                            format!(
                                "Invalid map key in {}: write `m[k]` (or `m[k1,k2]`) with constant keys or bound parameters",
                                py_repr(shown)
                            ),
                            Some(loc),
                        ));
                    };
                    let tok = format!("{}[{}]", &expr[start..i], keys.join(","));
                    i = close.unwrap() + 1;
                    if let Some(nc) = expr[i..].chars().next() {
                        if is_name_char(nc) || nc == '[' {
                            return Err(spec_err(
                                format!(
                                    "Unexpected character {} after {} in expression {}",
                                    py_repr(&nc.to_string()),
                                    py_repr(&tok),
                                    py_repr(expr)
                                ),
                                Some(loc),
                            ));
                        }
                    }
                    token = Some(tok);
                    break;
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
            tokens.push(token.unwrap_or_else(|| expr[start..i].to_string()));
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

/// `[+-]?[A-Za-z0-9_]+` (`_MAP_KEY_TOKEN_RE`).
fn is_map_key_token(s: &str) -> bool {
    let body = s.strip_prefix(['+', '-']).unwrap_or(s);
    is_enum_val(body)
}

/// `[+-]?\d+` with ASCII digits.
fn is_signed_digits(s: &str) -> bool {
    is_digits(s.strip_prefix(['+', '-']).unwrap_or(s))
}

/// The maps of one spec, by name (`maps` in declaration order).
#[derive(Clone, Copy)]
struct Maps<'a> {
    list: &'a [MapInfo],
    by_name: &'a HashMap<String, usize>,
}

impl<'a> Maps<'a> {
    fn get(&self, name: &str) -> Option<&'a MapInfo> {
        self.by_name.get(name).map(|&i| &self.list[i])
    }
    fn contains(&self, name: &str) -> bool {
        self.by_name.contains_key(name)
    }
}

/// The parameters of the indexed-action instance being parsed: `(param, map, key index)`.
type ActionBindings<'a> = &'a [(&'a str, &'a MapInfo, usize)];
/// The bound keys in scope: the action parameters and the enclosing quantifiers' variables.
type Bound<'a> = Vec<(String, &'a MapInfo, usize)>;

fn bound_of<'a>(bindings: ActionBindings<'a>) -> Bound<'a> {
    bindings.iter().map(|&(p, mi, j)| (p.to_string(), mi, j)).collect()
}

/// One resolved key axis of a map cell reference: either a concrete key index on that axis
/// (constant or bound action/quantifier variable) or a symbolic index variable (Issue #119 Phase 3).
#[derive(Debug, Clone)]
enum AxisKey {
    Const(usize),
    Sym {
        var_name: String,
        decl_idx: usize,
        /// For each value index `vi` in `decls[decl_idx].values`, the key index on this axis.
        val_to_key_idx: Vec<usize>,
    },
}

/// A symbolic map read `m[...]` where at least one axis is indexed by a state variable.
#[derive(Debug, Clone)]
struct SymMapRef {
    map_idx: usize,
    axes: Vec<AxisKey>,
    shown: String,
}

fn parse_sym_tok(tok: &str) -> Option<usize> {
    tok.strip_prefix("@s").and_then(|rest| rest.parse::<usize>().ok())
}

fn format_enum_vals(vals: &[Val]) -> String {
    vals.iter()
        .map(|v| match v {
            Val::Enum(s) => s.as_str(),
            _ => "",
        })
        .collect::<Vec<_>>()
        .join(" | ")
}

fn format_label_dom(dom: &[MapKey]) -> String {
    dom.iter()
        .map(|k| match k {
            MapKey::Label(l) => l.as_str(),
            _ => "",
        })
        .collect::<Vec<_>>()
        .join(" | ")
}

/// Resolve one axis of `mi` to a concrete key index or (when `allow_sym` is true and `decls` /
/// `names` are provided) a validated symbolic index variable.
fn resolve_axis_key_sym(
    mi: &MapInfo,
    axis: usize,
    key: &str,
    bindings: &[(String, &MapInfo, usize)],
    decls: Option<&[Decl]>,
    names: Option<(&HashMap<String, usize>, Maps<'_>)>,
    allow_sym: bool,
    shown: &str,
    loc: Loc<'_>,
    what: &str,
) -> Result<AxisKey, String> {
    let dom = &mi.key_domains[axis];
    if let Some((_, bmi, idx)) = bindings.iter().find(|(p, _, _)| p == key) {
        let (bmi, idx) = (*bmi, *idx);
        if &bmi.key_domains[0] != dom {
            return Err(spec_err(
                format!(
                    "{what} {} ranges over the keys of map {}; map {} has different keys, so {} is not allowed",
                    py_repr(key),
                    py_repr(&bmi.name),
                    py_repr(&mi.name),
                    py_repr(shown)
                ),
                Some(loc),
            ));
        }
        return Ok(AxisKey::Const(idx));
    }
    if mi.axis_int_keys(axis) {
        let (MapKey::Int(lo), MapKey::Int(hi)) = (&dom[0], &dom[dom.len() - 1]) else {
            unreachable!("int map with label keys")
        };
        if is_signed_digits(key) {
            // `_norm_int`: no parse of unbounded text; more than 19 digits never fits in an i64.
            let value = norm_int_text(key).1.filter(|v| (*lo..=*hi).contains(v));
            let Some(value) = value else {
                return Err(spec_err(
                    format!(
                        "Key {} in {} is out of range for map {} ({lo}..{hi})",
                        py_repr(key),
                        py_repr(shown),
                        py_repr(&mi.name)
                    ),
                    Some(loc),
                ));
            };
            return Ok(AxisKey::Const((i128::from(value) - i128::from(*lo)) as usize));
        }
        if let (Some(decls), Some((decl_by_name, maps))) = (decls, names) {
            if let Some(&di) = decl_by_name.get(key) {
                if !allow_sym {
                    return Err(spec_err(
                        format!(
                            "Symbolic key {} in {} is not allowed here",
                            py_repr(key),
                            py_repr(shown)
                        ),
                        Some(loc),
                    ));
                }
                let d = &decls[di];
                if d.kind == DeclKind::Int {
                    let Val::Int(x_lo) = d.values[0] else { unreachable!() };
                    let Val::Int(x_hi) = *d.values.last().unwrap() else { unreachable!() };
                    if x_lo < *lo || x_hi > *hi {
                        return Err(spec_err(
                            format!(
                                "Symbolic index {} ({x_lo}..{x_hi}) in {} is out of range for map {} ({lo}..{hi})",
                                py_repr(key),
                                py_repr(shown),
                                py_repr(&mi.name)
                            ),
                            Some(loc),
                        ));
                    }
                    let val_to_key_idx: Vec<usize> = d
                        .values
                        .iter()
                        .map(|v| {
                            let Val::Int(iv) = *v else { unreachable!() };
                            (i128::from(iv) - i128::from(*lo)) as usize
                        })
                        .collect();
                    return Ok(AxisKey::Sym {
                        var_name: key.to_string(),
                        decl_idx: di,
                        val_to_key_idx,
                    });
                }
                return Err(spec_err(
                    format!(
                        "Symbolic index {} in {} is a `{}` variable, but map {} has integer keys ({lo}..{hi}); use an `int` variable",
                        py_repr(key),
                        py_repr(shown),
                        kind_str(d.kind),
                        py_repr(&mi.name)
                    ),
                    Some(loc),
                ));
            }
            if maps.contains(key) {
                return Err(spec_err(
                    format!(
                        "Map {} cannot be used as a symbolic index in {}",
                        py_repr(key),
                        py_repr(shown)
                    ),
                    Some(loc),
                ));
            }
            if let Some(stripped) = key.strip_prefix(['+', '-']) {
                if decl_by_name.contains_key(stripped) {
                    return Err(spec_err(
                        format!(
                            "Arithmetic or unary sign in symbolic key {} of {} is not supported; use a plain variable name",
                            py_repr(key),
                            py_repr(shown)
                        ),
                        Some(loc),
                    ));
                }
            }
        }
        return Err(spec_err(
            format!(
                "Key {} in {} is not an integer key of map {}",
                py_repr(key),
                py_repr(shown),
                py_repr(&mi.name)
            ),
            Some(loc),
        ));
    }
    let label_pos = dom.iter().position(|k| matches!(k, MapKey::Label(l) if l == key));
    if let Some(pos) = label_pos {
        if let Some((decl_by_name, maps)) = names {
            if decl_by_name.contains_key(key) || maps.contains(key) {
                return Err(spec_err(
                    format!(
                        "Ambiguous key {} in {}: it is a key of map {} and also a declared name",
                        py_repr(key),
                        py_repr(shown),
                        py_repr(&mi.name)
                    ),
                    Some(loc),
                ));
            }
        }
        return Ok(AxisKey::Const(pos));
    }
    if let (Some(decls), Some((decl_by_name, maps))) = (decls, names) {
        if let Some(&di) = decl_by_name.get(key) {
            if !allow_sym {
                return Err(spec_err(
                    format!(
                        "Symbolic key {} in {} is not allowed here",
                        py_repr(key),
                        py_repr(shown)
                    ),
                    Some(loc),
                ));
            }
            let d = &decls[di];
            if d.kind == DeclKind::Enum {
                let matches_dom = d.values.len() == dom.len()
                    && d.values.iter().zip(dom.iter()).all(|(v, k)| {
                        matches!((v, k), (Val::Enum(ev), MapKey::Label(kl)) if ev == kl)
                    });
                if !matches_dom {
                    return Err(spec_err(
                        format!(
                            "Symbolic index {} in {} has enum values ({}) which do not match map {} key domain ({})",
                            py_repr(key),
                            py_repr(shown),
                            format_enum_vals(&d.values),
                            py_repr(&mi.name),
                            format_label_dom(dom),
                        ),
                        Some(loc),
                    ));
                }
                return Ok(AxisKey::Sym {
                    var_name: key.to_string(),
                    decl_idx: di,
                    val_to_key_idx: (0..dom.len()).collect(),
                });
            }
            return Err(spec_err(
                format!(
                    "Symbolic index {} in {} is a `{}` variable, but map {} has label keys; use an `enum` variable with matching labels",
                    py_repr(key),
                    py_repr(shown),
                    kind_str(d.kind),
                    py_repr(&mi.name)
                ),
                Some(loc),
            ));
        }
        if maps.contains(key) {
            return Err(spec_err(
                format!(
                    "Map {} cannot be used as a symbolic index in {}",
                    py_repr(key),
                    py_repr(shown)
                ),
                Some(loc),
            ));
        }
        if let Some(stripped) = key.strip_prefix(['+', '-']) {
            if decl_by_name.contains_key(stripped) {
                return Err(spec_err(
                    format!(
                        "Arithmetic or unary sign in symbolic key {} of {} is not supported; use a plain variable name",
                        py_repr(key),
                        py_repr(shown)
                    ),
                    Some(loc),
                ));
            }
        }
    }
    Err(spec_err(
        format!(
            "Key {} in {} is not a key of map {}",
            py_repr(key),
            py_repr(shown),
            py_repr(&mi.name)
        ),
        Some(loc),
    ))
}

/// Index of a key on axis `axis` of `mi`, named by the key text `key` (a constant or a bound
/// parameter/variable). `names` is `(declared variables, maps)` for the label-key ambiguity check;
/// `None` skips it (`set` defaults and `fair a(k)` instance names).
fn resolve_axis_key(
    mi: &MapInfo,
    axis: usize,
    key: &str,
    bindings: &[(String, &MapInfo, usize)],
    names: Option<(&HashMap<String, usize>, Maps<'_>)>,
    shown: &str,
    loc: Loc<'_>,
    what: &str,
) -> Result<usize, String> {
    match resolve_axis_key_sym(mi, axis, key, bindings, None, names, false, shown, loc, what)? {
        AxisKey::Const(idx) => Ok(idx),
        AxisKey::Sym { .. } => unreachable!("allow_sym is false"),
    }
}

/// Replace each constant/bound `m[k]` / `m[k1,k2]` / `next.m[...]` token by its internal cell name.
/// When `allow_sym` is true, symbolic read tokens `m[x]` / `m[k1,x]` / `m[x,y]` are validated and
/// recorded in the returned `Vec<SymMapRef>` with synthetic placeholder tokens `@s0`, `@s1`, ...
/// Symbolic writes (`next.m[x]`) are always rejected (reads-first per Issue #119 Phase 3).
/// Quantifier bodies are kept as written (the parser resolves them once per key); bare bound
/// variables stay as tokens so `ExprParser` can handle `u == v` / `u != v` and reject other uses.
fn resolve_map_tokens_with_sym(
    tokens: Vec<String>,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    maps: Maps<'_>,
    bindings: &[(String, &MapInfo, usize)],
    qvars: &[(String, &'static str)],
    allow_sym: bool,
    loc: Loc<'_>,
) -> Result<(Vec<String>, Vec<SymMapRef>), String> {
    let mut out = Vec::with_capacity(tokens.len());
    let mut sym_refs = Vec::new();
    let mut i = 0usize;
    while i < tokens.len() {
        if let Some(end) = quant_span_end(&tokens, i) {
            out.extend(tokens[i..end].iter().cloned());
            i = end;
            continue;
        }
        let tok = tokens[i].clone();
        i += 1;
        if !tok.ends_with(']') || !tok.contains('[') {
            out.push(tok);
            continue;
        }
        let prefix = if tok.starts_with("next.") { "next." } else { "" };
        let (name, keys_str) = tok[prefix.len()..tok.len() - 1].split_once('[').unwrap();
        let Some(&map_idx) = maps.by_name.get(name) else {
            if decl_by_name.contains_key(name) {
                return Err(spec_err(
                    format!("{} is not a map, so {} cannot index it", py_repr(name), py_repr(&tok)),
                    Some(loc),
                ));
            }
            return Err(spec_err(
                format!("Undeclared map {} in {}", py_repr(name), py_repr(&tok)),
                Some(loc),
            ));
        };
        let mi = &maps.list[map_idx];
        let key_parts: Vec<&str> = keys_str.split(',').collect();
        if key_parts.len() != mi.arity() {
            return Err(spec_err(
                format!(
                    "Map {} expects {} key(s), got {} in {}",
                    py_repr(name),
                    mi.arity(),
                    key_parts.len(),
                    py_repr(&tok)
                ),
                Some(loc),
            ));
        }
        let mut axes = Vec::with_capacity(mi.arity());
        let mut has_sym = false;
        for (axis, key) in key_parts.iter().enumerate() {
            let what = if qvars.iter().any(|(v, _)| v == key) { "Bound variable" } else { "Parameter" };
            let ax = resolve_axis_key_sym(
                mi,
                axis,
                key,
                bindings,
                Some(decls),
                Some((decl_by_name, maps)),
                allow_sym,
                &tok,
                loc,
                what,
            )?;
            if matches!(ax, AxisKey::Sym { .. }) {
                has_sym = true;
            }
            axes.push(ax);
        }
        if has_sym {
            if !prefix.is_empty() {
                return Err(spec_err(
                    format!(
                        "Symbolic write {} is not supported; symbolic indexing is read-only (use constant keys or indexed actions for writes)",
                        py_repr(&tok)
                    ),
                    Some(loc),
                ));
            }
            let sidx = sym_refs.len();
            sym_refs.push(SymMapRef {
                map_idx,
                axes,
                shown: tok,
            });
            out.push(format!("@s{sidx}"));
        } else {
            let indices: Vec<usize> = axes
                .into_iter()
                .map(|ax| match ax {
                    AxisKey::Const(j) => j,
                    AxisKey::Sym { .. } => unreachable!(),
                })
                .collect();
            let flat = mi.cell_index(&indices);
            out.push(format!("{prefix}{}", mi.cells[flat]));
        }
    }
    Ok((out, sym_refs))
}

fn resolve_map_tokens(
    tokens: Vec<String>,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    maps: Maps<'_>,
    bindings: &[(String, &MapInfo, usize)],
    qvars: &[(String, &'static str)],
    loc: Loc<'_>,
) -> Result<Vec<String>, String> {
    Ok(resolve_map_tokens_with_sym(tokens, decls, decl_by_name, maps, bindings, qvars, false, loc)?.0)
}

#[derive(Debug, Clone)]
pub(crate) enum IntAst {
    Const(i128),
    Var { is_next: bool, name: String },
    Bin { op: char, lhs: Box<IntAst>, rhs: Box<IntAst> },
}

/// Internal integer AST during expression parsing that may contain symbolic `int`-map reads `m[x]`
/// before atomic-formula lowering removes them into concrete `IntAst` instances.
#[derive(Debug, Clone)]
enum SymIntAst {
    Const(i128),
    Var { is_next: bool, name: String },
    SymRead(usize),
    Bin { op: char, lhs: Box<SymIntAst>, rhs: Box<SymIntAst> },
}

impl SymIntAst {
    fn has_sym(&self) -> bool {
        match self {
            Self::Const(_) | Self::Var { .. } => false,
            Self::SymRead(_) => true,
            Self::Bin { lhs, rhs, .. } => lhs.has_sym() || rhs.has_sym(),
        }
    }

    fn to_concrete(&self) -> IntAst {
        match self {
            Self::Const(v) => IntAst::Const(*v),
            Self::Var { is_next, name } => IntAst::Var {
                is_next: *is_next,
                name: name.clone(),
            },
            Self::SymRead(_) => unreachable!("SymRead present in concrete conversion"),
            Self::Bin { op, lhs, rhs } => IntAst::Bin {
                op: *op,
                lhs: Box::new(lhs.to_concrete()),
                rhs: Box::new(rhs.to_concrete()),
            },
        }
    }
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
    /// A body copy shared by the terms of a `count(...)` expansion (`at_least`).
    /// It is expanded only by `raw_to_bool_ast`, after
    /// the clause estimate (`raw_cost`) has accepted the expression.
    Shared(std::rc::Rc<RawBool>),
}

/// Nodes of `node` (a guard cloned for `weak_fair` / `strong_fair`, charged to the `NodeBudget`).
fn ast_nodes(node: &BoolAst) -> u64 {
    let mut n = 0u64;
    let mut stack = vec![node];
    while let Some(a) = stack.pop() {
        n += 1;
        match a {
            BoolAst::Not(sub) => stack.push(sub),
            BoolAst::And(items) | BoolAst::Or(items) => stack.extend(items.iter()),
            BoolAst::Imp(l, r) | BoolAst::Iff { lhs: l, rhs: r, .. } => {
                stack.push(l);
                stack.push(r);
            }
            _ => {}
        }
    }
    n
}

fn contains_havoc(node: &RawBool) -> bool {
    match node {
        RawBool::Havoc => true,
        RawBool::Ast(_) => false,
        RawBool::Shared(sub) => contains_havoc(sub),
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

/// Nodes `neg_raw(node)` adds: a `Not`, unless it flips a literal or removes a negation.
fn neg_adds(node: &RawBool) -> u64 {
    match node {
        RawBool::Ast(BoolAst::Const(_) | BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } | BoolAst::Not(_))
        | RawBool::Not(_) => 0,
        _ => 1,
    }
}

fn raw_to_bool_ast(node: RawBool) -> BoolAst {
    match node {
        RawBool::Ast(a) => a,
        RawBool::Havoc => unreachable!("Havoc stripped before conversion"),
        RawBool::Shared(sub) => raw_to_bool_ast(std::rc::Rc::unwrap_or_clone(sub)),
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
        RawBool::Shared(ref sub) if !contains_havoc(sub) => Ok(node),
        RawBool::Shared(sub) => strip_top_level_havoc(std::rc::Rc::unwrap_or_clone(sub), top, loc),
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

/// Charges the nodes of one `NodeBudget` before they are built (`ExprParser::charge`).
type Charge<'c> = &'c dyn Fn(u64) -> Result<(), String>;

/// `unchanged(names)`: one implication (3 nodes) per value of each enum / int, two per boolean,
/// charged one variable at a time before its implications are built.
fn make_unchanged(
    names: &[String],
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    charge: Charge<'_>,
) -> Result<RawBool, String> {
    #[cfg(test)]
    UNCHANGED_CALLS.with(|c| c.set(c.get() + 1));
    let mut parts = Vec::new();
    for name in names {
        let d = &decls[decl_by_name[name]];
        charge(3 * if d.kind == DeclKind::Bool { 2 } else { d.atom_slots.len() as u64 })?;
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
        return Ok(parts.into_iter().next().unwrap());
    }
    charge(1)?;
    Ok(RawBool::And(parts))
}

/// Automatic frames are estimated before construction, separately from the parser node budget.
fn make_unchanged_bool_ast(
    names: &[String],
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
) -> BoolAst {
    let free: Charge<'_> = &|_| Ok(());
    raw_to_bool_ast(make_unchanged(names, decls, decl_by_name, free).expect("an uncharged frame"))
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

/// `d` has one of the values `sat_indices`: a disjunction of positive literals or a conjunction of
/// negative ones, whichever is smaller (charged before it is built).
fn single_var_pred(is_next: bool, d: &Decl, sat_indices: &[usize], charge: Charge<'_>) -> Result<RawBool, String> {
    let n = d.values.len();
    if sat_indices.is_empty() {
        charge(1)?;
        return Ok(RawBool::Ast(BoolAst::Const(false)));
    }
    if sat_indices.len() == n {
        charge(1)?;
        return Ok(RawBool::Ast(BoolAst::Const(true)));
    }
    let lits = sat_indices.len().min(n - sat_indices.len()) as u64;
    charge(if lits == 1 { 1 } else { lits + 1 })?;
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
        return Ok(if lits.len() == 1 {
            lits.into_iter().next().unwrap()
        } else {
            RawBool::Or(lits)
        });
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
    Ok(if lits.len() == 1 {
        lits.into_iter().next().unwrap()
    } else {
        RawBool::And(lits)
    })
}

/// An integer comparison as clauses over the value literals (`_lower_int_cmp`), charged clause by
/// clause before each is built, so one large comparison stops part-way.
fn lower_int_cmp(
    op: &str,
    lhs: &IntAst,
    rhs: &IntAst,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    loc: Loc<'_>,
    charge: Charge<'_>,
) -> Result<RawBool, String> {
    let mut vars_list = Vec::new();
    collect_int_vars(lhs, &mut vars_list);
    collect_int_vars(rhs, &mut vars_list);

    if vars_list.is_empty() {
        let empty = HashMap::new();
        charge(1)?;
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
        return single_var_pred(is_nxt, d, &sat, charge);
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
                let t_slot = int_val_slot(td, tv);
                charge(match (op == "==", t_slot.is_some()) {
                    (_, true) => 3,
                    (true, false) => 1,
                    (false, false) => 0,
                })?;
                let ant = || {
                    RawBool::Ast(BoolAst::Lit {
                        positive: true,
                        is_next: o_next,
                        atom_idx: o_slot,
                    })
                };
                if op == "==" {
                    if let Some(t_slot) = t_slot {
                        clauses.push(RawBool::Imp(
                            Box::new(ant()),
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
                } else if let Some(t_slot) = t_slot {
                    clauses.push(RawBool::Imp(
                        Box::new(ant()),
                        Box::new(RawBool::Ast(BoolAst::Lit {
                            positive: false,
                            is_next: t_next,
                            atom_idx: t_slot,
                        })),
                    ));
                }
            }
            if clauses.len() != 1 {
                charge(1)?;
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
        // Every value of the last variable satisfies it: no clause (nothing is built).
        if sat.len() == last_d.values.len() {
            continue;
        }
        // The antecedent's literals, their conjunction (two or more), and the implication or, when no
        // value satisfies it, the negation (none when a single literal is flipped).
        let lits = prefix_vars.len() as u64;
        let falsified = sat.is_empty();
        charge(lits + u64::from(lits > 1) + u64::from(!(falsified && lits == 1)))?;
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
        if falsified {
            if ant_lits.len() == 1 {
                parts.push(neg_raw(ant_lits.into_iter().next().unwrap()));
            } else {
                parts.push(RawBool::Not(Box::new(RawBool::And(ant_lits))));
            }
        } else {
            let conseq = single_var_pred(last_var.0, last_d, &sat, charge)?;
            let ant = if ant_lits.len() == 1 {
                ant_lits.into_iter().next().unwrap()
            } else {
                RawBool::And(ant_lits)
            };
            parts.push(RawBool::Imp(Box::new(ant), Box::new(conseq)));
        }
    }

    if parts.len() != 1 {
        charge(1)?;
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
    maps: Maps<'a>,
    allow_next: bool,
    allow_havoc: bool,
    next_ctx: &'a str,
    loc: Loc<'a>,
    next_vars: HashSet<String>,
    unchanged_vars: HashSet<String>,
    havoc_vars: HashSet<String>,
    // Quantifiers (Issue #119, Phase 1b): bound keys in scope, enclosing quantifiers' variables,
    // the product of their key counts, the innermost keyword, how many quantifiers enclose this
    // parser, and `quant_extra`: the expanded size of `tokens` is len(tokens) + quant_extra.
    // `quant_work` is the same for the expansion work: a quantifier that folds to a constant is
    // still charged the work of its copies.
    bindings: Bound<'a>,
    qvars: Vec<(String, &'static str)>,
    quant_product: usize,
    quant_kw: Option<&'static str>,
    quant_depth: usize,
    quant_extra: i128,
    quant_work: i128,
    quant_seen: bool,
    // Issue #136: the node budget of the whole specification, charged before each node is built.
    nodes: &'a NodeBudget,
    // Issue #119 Phase 3: symbolic map reads `@s0`, `@s1`, ... in `tokens`.
    sym_refs: Vec<SymMapRef>,
}

impl<'a> ExprParser<'a> {
    fn get_sym_ref(&self, tok: &str) -> Option<&SymMapRef> {
        parse_sym_tok(tok).and_then(|idx| self.sym_refs.get(idx))
    }

    fn is_sym_tok(&self, tok: &str) -> bool {
        self.get_sym_ref(tok).is_some()
    }

    fn display_tok(&self, tok: &str) -> String {
        if let Some(sym) = self.get_sym_ref(tok) {
            return sym.shown.clone();
        }
        if let Some(rest) = tok.strip_prefix('-') {
            if let Some(sym) = self.get_sym_ref(rest) {
                return format!("-{}", sym.shown);
            }
        }
        tok.to_string()
    }

    fn collect_sym_vars_from_ref(&self, sym: &SymMapRef, out: &mut Vec<(String, usize)>) {
        for ax in &sym.axes {
            if let AxisKey::Sym { var_name, decl_idx, .. } = ax {
                if !out.iter().any(|(_, di)| di == decl_idx) {
                    out.push((var_name.clone(), *decl_idx));
                }
            }
        }
    }

    fn collect_sym_vars_from_int(&self, expr: &SymIntAst, out: &mut Vec<(String, usize)>) {
        match expr {
            SymIntAst::Const(_) | SymIntAst::Var { .. } => {}
            SymIntAst::SymRead(sidx) => {
                let sym = self.sym_refs[*sidx].clone();
                self.collect_sym_vars_from_ref(&sym, out);
            }
            SymIntAst::Bin { lhs, rhs, .. } => {
                self.collect_sym_vars_from_int(lhs, out);
                self.collect_sym_vars_from_int(rhs, out);
            }
        }
    }

    fn resolve_sym_ref_cell(&self, sym: &SymMapRef, env: &HashMap<usize, usize>) -> String {
        let mi = &self.maps.list[sym.map_idx];
        let indices: Vec<usize> = sym
            .axes
            .iter()
            .map(|ax| match ax {
                AxisKey::Const(j) => *j,
                AxisKey::Sym { decl_idx, val_to_key_idx, .. } => val_to_key_idx[env[decl_idx]],
            })
            .collect();
        mi.cells[mi.cell_index(&indices)].clone()
    }

    fn instantiate_sym_int(&self, expr: &SymIntAst, env: &HashMap<usize, usize>) -> IntAst {
        match expr {
            SymIntAst::Const(v) => IntAst::Const(*v),
            SymIntAst::Var { is_next, name } => IntAst::Var {
                is_next: *is_next,
                name: name.clone(),
            },
            SymIntAst::SymRead(sidx) => IntAst::Var {
                is_next: false,
                name: self.resolve_sym_ref_cell(&self.sym_refs[*sidx], env),
            },
            SymIntAst::Bin { op, lhs, rhs } => IntAst::Bin {
                op: *op,
                lhs: Box::new(self.instantiate_sym_int(lhs, env)),
                rhs: Box::new(self.instantiate_sym_int(rhs, env)),
            },
        }
    }

    /// Lower an atomic formula over the Cartesian product of its distinct symbolic index variables:
    /// `⋁_{(k1, ..., kr) in dom(x1) x ... x dom(xr)} (⋀_i (x_i == k_i) ∧ body(k1, ..., kr))`.
    /// Enforces `MAX_SYM_INDEX_PRODUCT` and charges `NodeBudget` before allocating branches.
    fn expand_symbolic_atom<F>(
        &mut self,
        sym_vars: &[(String, usize)],
        mut build_branch: F,
    ) -> Result<RawBool, String>
    where
        F: FnMut(&mut Self, &HashMap<usize, usize>) -> Result<RawBool, String>,
    {
        let mut prod: usize = 1;
        for &(_, di) in sym_vars {
            let n = self.decls[di].values.len();
            prod = prod.saturating_mul(n);
            if prod > MAX_SYM_INDEX_PRODUCT {
                return Err(spec_err(
                    format!(
                        "Symbolic map indexing in one atomic expression spans more than {MAX_SYM_INDEX_PRODUCT} index combinations; split the formula or use smaller index domains"
                    ),
                    Some(self.loc),
                ));
            }
        }
        let r = sym_vars.len();
        let mut idxs = vec![0usize; r];
        let mut branches = Vec::with_capacity(prod);
        let mut env: HashMap<usize, usize> = HashMap::with_capacity(r);
        loop {
            env.clear();
            for (p, &(_, di)) in sym_vars.iter().enumerate() {
                env.insert(di, idxs[p]);
            }
            self.charge(r as u64 + 1)?;
            let body = build_branch(self, &env)?;
            match body {
                RawBool::Ast(BoolAst::Const(false)) => {}
                RawBool::Ast(BoolAst::Const(true)) => {
                    let mut lits: Vec<RawBool> = sym_vars
                        .iter()
                        .enumerate()
                        .map(|(p, &(_, di))| {
                            RawBool::Ast(BoolAst::Lit {
                                positive: true,
                                is_next: false,
                                atom_idx: self.decls[di].atom_slots[idxs[p]],
                            })
                        })
                        .collect();
                    if lits.len() == 1 {
                        branches.push(lits.pop().unwrap());
                    } else {
                        branches.push(RawBool::And(lits));
                    }
                }
                other => {
                    let mut items: Vec<RawBool> = Vec::with_capacity(r + 1);
                    for (p, &(_, di)) in sym_vars.iter().enumerate() {
                        items.push(RawBool::Ast(BoolAst::Lit {
                            positive: true,
                            is_next: false,
                            atom_idx: self.decls[di].atom_slots[idxs[p]],
                        }));
                    }
                    items.push(other);
                    branches.push(RawBool::And(items));
                }
            }
            let mut pos = r;
            while pos > 0 {
                pos -= 1;
                idxs[pos] += 1;
                if idxs[pos] < self.decls[sym_vars[pos].1].values.len() {
                    break;
                }
                idxs[pos] = 0;
                if pos == 0 {
                    pos = usize::MAX;
                    break;
                }
            }
            if pos == usize::MAX {
                break;
            }
        }
        if branches.is_empty() {
            self.charge(1)?;
            Ok(RawBool::Ast(BoolAst::Const(false)))
        } else if branches.len() == 1 {
            Ok(branches.into_iter().next().unwrap())
        } else {
            self.charge(1)?;
            Ok(RawBool::Or(branches))
        }
    }
    /// A user identifier, or the internal name of a declared map cell (`_is_ident`).
    fn is_ident(&self, name: &str) -> bool {
        is_name(name) || (name.starts_with('@') && self.decl_by_name.contains_key(name))
    }

    fn reject_bare_map(&self, name: &str, shown: &str) -> Result<(), String> {
        if self.maps.contains(name) {
            return Err(spec_err(
                format!("Map {} needs a key here: write `{name}[k]` (in {})", py_repr(name), py_repr(shown)),
                Some(self.loc),
            ));
        }
        Ok(())
    }

    fn find_bound(&self, name: &str) -> Option<(&'a MapInfo, usize)> {
        self.bindings.iter().find(|(p, _, _)| p == name).map(|(_, mi, idx)| (*mi, *idx))
    }

    fn bound_err(&self, bare: &str) -> String {
        if let Some((_, kw)) = self.qvars.iter().find(|(v, _)| v == bare) {
            spec_err(
                format!(
                    "Bound variable {} of `{kw}` can only be used as a map key (`m[{bare}]`) or compared with `==` / `!=` against another bound variable",
                    py_repr(bare)
                ),
                Some(self.loc),
            )
        } else {
            spec_err(
                format!(
                    "Parameter {} can only be used as a map key (`m[{bare}]`) or compared with `==` / `!=` against another bound variable",
                    py_repr(bare)
                ),
                Some(self.loc),
            )
        }
    }

    /// Lower `m == n` / `m != n` (including `next.m` / `next.n`) into a per-cell conjunction
    /// (negated for `!=`). Both maps must have identical key domains and value domains.
    fn parse_whole_map_cmp(
        &mut self,
        is_next: bool,
        lmap: &'a MapInfo,
        op: &str,
        rhs_is_next: bool,
        rmap: &'a MapInfo,
        orig: &str,
    ) -> Result<RawBool, String> {
        if lmap.key_domains != rmap.key_domains {
            return Err(spec_err(
                format!(
                    "Cannot compare map {} with map {}: key domains do not match in {}",
                    py_repr(&lmap.name),
                    py_repr(&rmap.name),
                    py_repr(orig)
                ),
                Some(self.loc),
            ));
        }
        if lmap.value_kind != rmap.value_kind || lmap.values != rmap.values {
            return Err(spec_err(
                format!(
                    "Cannot compare map {} with map {}: value domains do not match in {}",
                    py_repr(&lmap.name),
                    py_repr(&rmap.name),
                    py_repr(orig)
                ),
                Some(self.loc),
            ));
        }
        if is_next {
            for c in &lmap.cells {
                self.next_vars.insert(c.clone());
            }
        }
        if rhs_is_next {
            for c in &rmap.cells {
                self.next_vars.insert(c.clone());
            }
        }
        let mut cell_eqs = Vec::with_capacity(lmap.cells.len());
        for (lc, rc) in lmap.cells.iter().zip(&rmap.cells) {
            let ldecl = &self.decls[self.decl_by_name[lc]];
            let rdecl = &self.decls[self.decl_by_name[rc]];
            let eq = match ldecl.kind {
                DeclKind::Bool => {
                    self.charge(3)?;
                    RawBool::Iff {
                        lhs: Box::new(RawBool::Ast(BoolAst::Lit {
                            positive: true,
                            is_next,
                            atom_idx: ldecl.atom_slots[0],
                        })),
                        rhs: Box::new(RawBool::Ast(BoolAst::Lit {
                            positive: true,
                            is_next: rhs_is_next,
                            atom_idx: rdecl.atom_slots[0],
                        })),
                        negated: false,
                    }
                }
                DeclKind::Enum | DeclKind::Int => {
                    let k = ldecl.atom_slots.len() as u64;
                    self.charge(3 * k + u64::from(k > 1))?;
                    let imps: Vec<RawBool> = ldecl
                        .atom_slots
                        .iter()
                        .zip(&rdecl.atom_slots)
                        .map(|(&s1, &s2)| {
                            RawBool::Imp(
                                Box::new(RawBool::Ast(BoolAst::Lit {
                                    positive: true,
                                    is_next,
                                    atom_idx: s1,
                                })),
                                Box::new(RawBool::Ast(BoolAst::Lit {
                                    positive: true,
                                    is_next: rhs_is_next,
                                    atom_idx: s2,
                                })),
                            )
                        })
                        .collect();
                    if imps.len() == 1 {
                        imps.into_iter().next().unwrap()
                    } else {
                        RawBool::And(imps)
                    }
                }
            };
            cell_eqs.push(eq);
        }
        let eq_ast = if cell_eqs.len() == 1 {
            cell_eqs.into_iter().next().unwrap()
        } else {
            self.charge(1)?;
            RawBool::And(cell_eqs)
        };
        if op == "==" {
            Ok(eq_ast)
        } else {
            self.charge(1)?;
            Ok(RawBool::Not(Box::new(eq_ast)))
        }
    }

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
        if self.quant_seen {
            // The whole expression's expansion work (order-independent; prefixes were checked as
            // each quantifier was built).
            self.check_expansion(self.tokens.len() as i128 + self.quant_work)?;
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
                self.charge(1)?;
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
            self.charge(1)?;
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
        if items.len() == 1 {
            return Ok(items.into_iter().next().unwrap());
        }
        self.charge(1)?;
        Ok(RawBool::Or(items))
    }

    fn parse_conj(&mut self) -> Result<RawBool, String> {
        let mut items = vec![self.parse_unary()?];
        while self.peek() == Some("and") {
            let _ = self.take(None)?;
            items.push(self.parse_unary()?);
        }
        if items.len() == 1 {
            return Ok(items.into_iter().next().unwrap());
        }
        self.charge(1)?;
        Ok(RawBool::And(items))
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
                self.charge(1)?;
                return Ok(RawBool::Not(Box::new(sub)));
            }
            self.charge(neg_adds(&sub))?;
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
        if let Some(sym) = self.get_sym_ref(t) {
            return self.maps.list[sym.map_idx].value_kind == DeclKind::Int;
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

    fn parse_sym_int_expr(&mut self) -> Result<SymIntAst, String> {
        let mut node = self.parse_sym_int_term()?;
        while matches!(self.peek(), Some("+") | Some("-")) {
            let op = self.take(None)?.chars().next().unwrap();
            let rhs = self.parse_sym_int_term()?;
            node = SymIntAst::Bin {
                op,
                lhs: Box::new(node),
                rhs: Box::new(rhs),
            };
        }
        Ok(node)
    }

    fn parse_sym_int_term(&mut self) -> Result<SymIntAst, String> {
        if self.depth >= MAX_XRY_DEPTH {
            return Err(spec_err(
                format!("Expression nesting exceeds maximum depth ({MAX_XRY_DEPTH})"),
                Some(self.loc),
            ));
        }
        self.depth += 1;
        let res = self.parse_sym_int_term_inner();
        self.depth -= 1;
        res
    }

    fn parse_sym_int_term_inner(&mut self) -> Result<SymIntAst, String> {
        if self.peek() == Some("(") {
            let _ = self.take(Some("("))?;
            let inner = self.parse_sym_int_expr()?;
            let _ = self.take(Some(")"))?;
            return Ok(inner);
        }
        if self.peek() == Some("-") {
            let _ = self.take(Some("-"))?;
            let sub = self.parse_sym_int_term()?;
            return match sub {
                SymIntAst::Const(v) => Ok(SymIntAst::Const(
                    v.checked_neg()
                        .ok_or_else(|| spec_err("Integer literal overflow", Some(self.loc)))?,
                )),
                other => Ok(SymIntAst::Bin {
                    op: '-',
                    lhs: Box::new(SymIntAst::Const(0)),
                    rhs: Box::new(other),
                }),
            };
        }
        if let Some(kw) = self.peek().and_then(quant_kw) {
            if quant_span_end(&self.tokens, self.pos).is_some() {
                return Err(spec_err(
                    format!(
                        "`{kw}(...)` cannot be used in an integer expression; compare it as `count(k in m: ...) <op> <integer>`"
                    ),
                    Some(self.loc),
                ));
            }
        }
        let tok = self.take(None)?;
        if is_digits(&tok) {
            let v: i128 = tok
                .parse()
                .map_err(|_| spec_err(format!("Integer literal overflow {}", py_repr(&tok)), Some(self.loc)))?;
            return Ok(SymIntAst::Const(v));
        }
        if let Some(sidx) = parse_sym_tok(&tok) {
            let sym = &self.sym_refs[sidx];
            let mi = &self.maps.list[sym.map_idx];
            if mi.value_kind != DeclKind::Int {
                return Err(spec_err(
                    format!(
                        "Arithmetic/ordered comparison is only supported on `int` variables, not {} {}",
                        kind_str(mi.value_kind),
                        py_repr(&sym.shown)
                    ),
                    Some(self.loc),
                ));
            }
            return Ok(SymIntAst::SymRead(sidx));
        }
        let (is_next, name) = self.split_var_tok(&tok)?;
        if is_reserved(&name) {
            return Err(spec_err(
                format!("Reserved word {} cannot be used as a variable in {}", py_repr(&name), py_repr(&tok)),
                Some(self.loc),
            ));
        }
        if !self.is_ident(&name) {
            return Err(spec_err(
                format!("Unsupported integer expression token {}", py_repr(&tok)),
                Some(self.loc),
            ));
        }
        let Some(&di) = self.decl_by_name.get(&name) else {
            if self.find_bound(&name).is_some() {
                return Err(self.bound_err(&name));
            }
            self.reject_bare_map(&name, &tok)?;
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
        Ok(SymIntAst::Var { is_next, name })
    }

    fn parse_int_expr(&mut self) -> Result<IntAst, String> {
        let sym = self.parse_sym_int_expr()?;
        Ok(sym.to_concrete())
    }

    fn check_direct_sym_int_bounds(&self, op: &str, lhs: &SymIntAst, rhs: &SymIntAst) -> Result<(), String> {
        let mut sym_pair: Option<(usize, i128)> = None;
        if let (SymIntAst::SymRead(sidx), SymIntAst::Const(c)) = (lhs, rhs) {
            sym_pair = Some((*sidx, *c));
        } else if let (SymIntAst::Const(c), SymIntAst::SymRead(sidx)) = (lhs, rhs) {
            sym_pair = Some((*sidx, *c));
        }
        if let Some((sidx, c)) = sym_pair {
            let sym = &self.sym_refs[sidx];
            let mi = &self.maps.list[sym.map_idx];
            let in_dom = i64::try_from(c)
                .ok()
                .map_or(false, |c64| mi.values.iter().any(|v| *v == Val::Int(c64)));
            if !in_dom {
                let Val::Int(lo) = mi.values[0] else { unreachable!() };
                let Val::Int(hi) = *mi.values.last().unwrap() else { unreachable!() };
                let fmt_side = |s: &SymIntAst| -> String {
                    match s {
                        SymIntAst::SymRead(i) => self.sym_refs[*i].shown.clone(),
                        SymIntAst::Const(k) => k.to_string(),
                        _ => String::new(),
                    }
                };
                let orig = format!("{}{op}{}", fmt_side(lhs), fmt_side(rhs));
                return Err(spec_err(
                    format!(
                        "Out-of-range integer comparison {}: {} is not a declared value of int {} ({lo}..{hi})",
                        py_repr(&orig),
                        py_repr(&c.to_string()),
                        py_repr(&sym.shown),
                    ),
                    Some(self.loc),
                ));
            }
            return Ok(());
        }
        if !lhs.has_sym() && !rhs.has_sym() {
            return self.check_direct_int_bounds(op, &lhs.to_concrete(), &rhs.to_concrete());
        }
        Ok(())
    }

    fn lower_sym_int_cmp(&mut self, op: &str, lhs: &SymIntAst, rhs: &SymIntAst) -> Result<RawBool, String> {
        self.check_direct_sym_int_bounds(op, lhs, rhs)?;
        if !lhs.has_sym() && !rhs.has_sym() {
            let cl = lhs.to_concrete();
            let cr = rhs.to_concrete();
            return lower_int_cmp(op, &cl, &cr, self.decls, self.decl_by_name, self.loc, &|n| self.charge(n));
        }
        let mut sym_vars = Vec::new();
        self.collect_sym_vars_from_int(lhs, &mut sym_vars);
        self.collect_sym_vars_from_int(rhs, &mut sym_vars);
        let op_owned = op.to_string();
        self.expand_symbolic_atom(&sym_vars, |p, env| {
            let cl = p.instantiate_sym_int(lhs, env);
            let cr = p.instantiate_sym_int(rhs, env);
            lower_int_cmp(&op_owned, &cl, &cr, p.decls, p.decl_by_name, p.loc, &|n| p.charge(n))
        })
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
        let lhs = self.parse_sym_int_expr()?;
        let op = self.peek().map(str::to_string);
        if !Self::is_cmp_op(op.as_deref()) {
            match lhs {
                SymIntAst::Var { ref name, .. } => {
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
                SymIntAst::SymRead(sidx) => {
                    let shown = &self.sym_refs[sidx].shown;
                    return Err(spec_err(
                        format!(
                            "{} is an enum/int; compare it with a value (`{shown}==v` / `{shown}!=v`) in {}",
                            py_repr(shown),
                            py_repr(shown)
                        ),
                        Some(self.loc),
                    ));
                }
                _ => {}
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
        let lhs_info: Option<(String, String)> = match &lhs {
            SymIntAst::Var { name, .. } => Some((name.clone(), first_tok.unwrap_or("").to_string())),
            SymIntAst::SymRead(sidx) => {
                let sh = self.sym_refs[*sidx].shown.clone();
                Some((sh.clone(), sh))
            }
            _ => None,
        };
        if let Some((lname, lshown)) = lhs_info {
            if op == "==" || op == "!=" {
                if let Some(nxt) = self.peek().map(str::to_string) {
                    if !is_non_value_tok(&nxt)
                        && nxt != "("
                        && !is_digits(&nxt)
                        && quant_span_end(&self.tokens, self.pos).is_none()
                        && !self.is_sym_tok(&nxt)
                    {
                        let (_, rname) = self.split_var_tok(&nxt)?;
                        if !self.decl_by_name.contains_key(&rname) {
                            let val_tok = self.take(None)?;
                            let orig = format!("{lshown}{op}{val_tok}");
                            return Err(spec_err(
                                format!(
                                    "Unknown value or unsupported comparison in {}: {} is not a declared value of int {}",
                                    py_repr(&orig),
                                    py_repr(&val_tok),
                                    py_repr(&lname)
                                ),
                                Some(self.loc),
                            ));
                        }
                    }
                }
            }
        }
        let rhs = self.parse_sym_int_expr()?;
        self.lower_sym_int_cmp(&op, &lhs, &rhs)
    }

    fn parse_atom(&mut self) -> Result<RawBool, String> {
        let tok = self.peek().map(str::to_string);
        if tok.as_deref().is_some_and(|t| quant_kw(t).is_some()) && quant_span_end(&self.tokens, self.pos).is_some() {
            return self.parse_quantifier();
        }
        if tok.as_deref() == Some("(") {
            let saved_pos = self.pos;
            let saved_next = self.next_vars.clone();
            if let Ok(cand) = self.parse_sym_int_expr() {
                if Self::is_cmp_op(self.peek()) {
                    let op = self.take(None)?;
                    let rhs = self.parse_sym_int_expr()?;
                    return self.lower_sym_int_cmp(&op, &cand, &rhs);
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
            self.charge(1)?;
            return Ok(RawBool::Ast(BoolAst::Const(true)));
        }
        if tok.as_deref() == Some("false") {
            let _ = self.take(None)?;
            self.charge(1)?;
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
            if let Some(sym) = self.get_sym_ref(&name_tok) {
                return Err(spec_err(
                    format!(
                        "Symbolic index {} is not allowed in `{fn_name}(...)` (symbolic indexing is read-only)",
                        py_repr(&sym.shown)
                    ),
                    Some(self.loc),
                ));
            }
            let bare_check = name_tok.strip_prefix("next.").unwrap_or(&name_tok);
            if self.find_bound(bare_check).is_some() {
                return Err(self.bound_err(bare_check));
            }
            if name_tok.starts_with("next.") {
                return Err(spec_err(
                    format!("Write variable name without `next.` inside `{fn_name}(...)`: {}", py_repr(&name_tok)),
                    Some(self.loc),
                ));
            }
            if is_reserved(&name_tok) || !self.is_ident(&name_tok) {
                return Err(spec_err(
                    format!("Invalid variable name {} in `{fn_name}(...)`", py_repr(&name_tok)),
                    Some(self.loc),
                ));
            }
            if let Some(mi) = self.maps.get(&name_tok) {
                for c in &mi.cells {
                    if !names.contains(c) {
                        names.push(c.clone());
                    }
                }
            } else if !self.decl_by_name.contains_key(&name_tok) {
                return Err(spec_err(
                    format!("Undeclared variable '{name_tok}' in `{fn_name}(...)`"),
                    Some(self.loc),
                ));
            } else if !names.contains(&name_tok) {
                names.push(name_tok);
            }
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
        self.nodes.used_havoc_or_unchanged.set(true);
        for n in &names {
            self.unchanged_vars.insert(n.clone());
            self.next_vars.insert(n.clone());
        }
        make_unchanged(&names, self.decls, self.decl_by_name, &|n| self.charge(n))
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
        if let Some(kw) = self.quant_kw {
            return Err(spec_err(
                format!("`havoc(...)` is not allowed inside `{kw}(...)`; write it outside the quantifier"),
                Some(self.loc),
            ));
        }
        let names = self.parse_var_list("havoc")?;
        self.nodes.used_havoc_or_unchanged.set(true);
        for n in &names {
            self.havoc_vars.insert(n.clone());
            self.next_vars.insert(n.clone());
        }
        self.charge(1)?;
        Ok(RawBool::Havoc)
    }

    /// Charges `n` nodes about to be built to the specification's `NodeBudget`.
    fn charge(&self, n: u64) -> Result<(), String> {
        self.nodes.charge(n, self.next_ctx, self.loc)
    }

    /// The copies of a `count` as `RawBool::Shared` (when there are several), so that the terms and
    /// both thresholds of `==` refer to them instead of cloning them; one node each. A single copy
    /// stays as it is: its negation must flip a literal as before.
    fn share(&self, copies: Vec<RawBool>) -> Result<Vec<RawBool>, String> {
        if copies.len() <= 1 {
            return Ok(copies);
        }
        self.charge(copies.len() as u64)?;
        Ok(copies.into_iter().map(|b| RawBool::Shared(std::rc::Rc::new(b))).collect())
    }

    fn check_expansion(&self, n: i128) -> Result<(), String> {
        if n > MAX_QUANT_EXPANSION as i128 {
            return Err(spec_err(
                format!(
                    "Quantifiers in `{}` expand to more than {MAX_QUANT_EXPANSION} terms; use smaller maps or split the formula",
                    self.next_ctx
                ),
                Some(self.loc),
            ));
        }
        Ok(())
    }

    /// `forall(k in m: body)` / `exists(...)` / `count(k in m: body) <op> <int>` (`_parse_quantifier`):
    /// the body is resolved and parsed once per key of `m`, so the `next.` / `unchanged` / `havoc`
    /// sets are collected from every copy before `count` drops constant terms (design §3.4 rule 1).
    fn parse_quantifier(&mut self) -> Result<RawBool, String> {
        let first = self.pos;
        let kw_tok = self.take(None)?;
        let kw = quant_kw(&kw_tok).expect("quantifier keyword");
        let _ = self.take(Some("("))?;
        let var = self.take(None)?;
        let _ = self.take(Some("in"))?;
        let mname = self.take(None)?;
        let _ = self.take(Some(":"))?;
        let shown = format!("{kw}({var} in {mname}: ...)");
        let Some(mi) = self.maps.get(&mname) else {
            return Err(spec_err(
                format!("`{shown}` ranges over {}, which is not a declared map or set", py_repr(&mname)),
                Some(self.loc),
            ));
        };
        if mi.arity() != 1 {
            return Err(spec_err(
                format!(
                    "`{shown}` ranges over multi-argument map {} ({} key domains); quantify over a 1-key map or set for each axis",
                    py_repr(&mname),
                    mi.arity()
                ),
                Some(self.loc),
            ));
        }
        let clash = if is_reserved(&var) {
            Some("a reserved word".to_string())
        } else if self.decl_by_name.contains_key(&var) || self.maps.contains(&var) {
            Some("a declared variable or map".to_string())
        } else if mi.single_keys().iter().any(|k| matches!(k, MapKey::Label(l) if *l == var)) {
            Some(format!("a key of map {}", py_repr(&mname)))
        } else if self
            .decls
            .iter()
            .any(|d| d.kind == DeclKind::Enum && d.values.iter().any(|v| matches!(v, Val::Enum(e) if *e == var)))
        {
            Some("an enum value".to_string())
        } else if self.bindings.iter().any(|(p, _, _)| *p == var) {
            Some("already bound by an enclosing quantifier or the action's parameter".to_string())
        } else {
            None
        };
        if let Some(clash) = clash {
            return Err(spec_err(
                format!("Bound variable {} of `{kw}` is {clash}; choose another name", py_repr(&var)),
                Some(self.loc),
            ));
        }
        let start = self.pos;
        let mut close = start;
        let mut depth = 0i64;
        while close < self.tokens.len() && (self.tokens[close] != ")" || depth > 0) {
            match self.tokens[close].as_str() {
                "(" => depth += 1,
                ")" => depth -= 1,
                _ => {}
            }
            close += 1;
        }
        if close == self.tokens.len() {
            return Err(spec_err("Expected `)`, got end of line", Some(self.loc)));
        }
        let body: Vec<String> = self.tokens[start..close].to_vec();
        self.pos = close + 1;
        if self.quant_depth >= MAX_QUANT_DEPTH {
            return Err(spec_err(
                format!("Quantifiers are nested more than {MAX_QUANT_DEPTH} deep (at `{shown}`)"),
                Some(self.loc),
            ));
        }
        let n_keys = mi.single_keys().len();
        let product = self.quant_product.saturating_mul(n_keys);
        if product > MAX_QUANT_PRODUCT {
            return Err(spec_err(
                format!("Nested quantifiers range over more than {MAX_QUANT_PRODUCT} key combinations (at `{shown}`)"),
                Some(self.loc),
            ));
        }
        let mut count_cmp: Option<(String, i128)> = None;
        if kw == "count" {
            let op = self.peek().map(str::to_string);
            let mut c_tok: Option<String> = None;
            let mut neg = false;
            if Self::is_cmp_op(op.as_deref()) {
                let _ = self.take(None)?;
                neg = self.peek() == Some("-");
                if neg {
                    let _ = self.take(None)?;
                }
                c_tok = self.peek().filter(|t| is_digits(t)).map(str::to_string);
            }
            let Some(c_tok) = c_tok else {
                return Err(spec_err(
                    format!("`{shown}` must be compared with an integer constant (`count(...) >= 1`; ==, !=, <, <=, >, >=)"),
                    Some(self.loc),
                ));
            };
            let _ = self.take(None)?;
            // Only the position relative to 0..|keys| matters; very long literals are clamped.
            let digits = c_tok.trim_start_matches('0');
            let mut target: i128 = if digits.len() > 18 {
                1_000_000_000_000_000_000
            } else if digits.is_empty() {
                0
            } else {
                digits.parse().expect("digits")
            };
            if neg {
                target = -target;
            }
            count_cmp = Some((op.unwrap(), target));
        }
        let mut qvars = self.qvars.clone();
        qvars.push((var.clone(), kw));
        let mut bodies: Vec<RawBool> = Vec::with_capacity(n_keys);
        let mut sizes: Vec<i128> = Vec::with_capacity(n_keys);
        let mut works: Vec<i128> = Vec::with_capacity(n_keys);
        for j in 0..n_keys {
            let mut bindings = self.bindings.clone();
            bindings.push((var.clone(), mi, j));
            let (toks, sub_sym_refs) = resolve_map_tokens_with_sym(
                body.clone(),
                self.decls,
                self.decl_by_name,
                self.maps,
                &bindings,
                &qvars,
                true,
                self.loc,
            )?;
            let mut sub = ExprParser {
                tokens: toks,
                pos: 0,
                depth: self.depth,
                decls: self.decls,
                decl_by_name: self.decl_by_name,
                maps: self.maps,
                allow_next: self.allow_next,
                allow_havoc: self.allow_havoc,
                next_ctx: self.next_ctx,
                loc: self.loc,
                next_vars: HashSet::new(),
                unchanged_vars: HashSet::new(),
                havoc_vars: HashSet::new(),
                bindings,
                qvars: qvars.clone(),
                quant_product: product,
                quant_kw: Some(kw),
                quant_depth: self.quant_depth + 1,
                quant_extra: 0,
                quant_work: 0,
                quant_seen: false,
                nodes: self.nodes,
                sym_refs: sub_sym_refs,
            };
            let node = sub.parse()?;
            sizes.push(sub.tokens.len() as i128 + sub.quant_extra);
            works.push(sub.tokens.len() as i128 + sub.quant_work);
            self.check_expansion(works.iter().sum())?;
            self.next_vars.extend(sub.next_vars);
            self.unchanged_vars.extend(sub.unchanged_vars);
            self.havoc_vars.extend(sub.havoc_vars);
            bodies.push(node);
        }
        let total: i128 = sizes.iter().sum();
        if kw != "count" && bodies.len() != 1 {
            self.charge(1)?;
        }
        let (node, size) = match kw {
            "forall" => (if bodies.len() == 1 { bodies.pop().unwrap() } else { RawBool::And(bodies) }, total),
            "exists" => (if bodies.len() == 1 { bodies.pop().unwrap() } else { RawBool::Or(bodies) }, total),
            _ => {
                let (op, target) = count_cmp.expect("count comparison");
                self.desugar_count(bodies, sizes, &op, target)?
            }
        };
        // Work done: the copies (even when the result folds to a constant) or the expansion built.
        let work = size.max(works.iter().sum());
        self.check_expansion(work)?;
        self.quant_extra += size - (self.pos - first) as i128;
        self.quant_work += work - (self.pos - first) as i128;
        self.quant_seen = true;
        // The expression parsed so far (a prefix's work is never larger than the whole's).
        self.check_expansion(self.pos as i128 + self.quant_work)?;
        Ok(node)
    }

    /// At least `m` of `bs` hold (`_at_least`), and its expanded size (`ws`: the sizes of `bs`).
    /// Every node is charged before it is built: a term is `m` references to the shared copies and
    /// their conjunction.
    fn at_least(&mut self, bs: Vec<RawBool>, ws: &[i128], m: i128) -> Result<(RawBool, i128), String> {
        #[cfg(test)]
        THRESHOLDS.with(|c| c.borrow_mut().push(m));
        let n = bs.len() as i128;
        let sum: i128 = ws.iter().sum();
        if m <= 0 {
            self.charge(1)?;
            return Ok((RawBool::Ast(BoolAst::Const(true)), 1));
        }
        if m > n {
            self.charge(1)?;
            return Ok((RawBool::Ast(BoolAst::Const(false)), 1));
        }
        if m == 1 || m == n {
            let mut bs = bs;
            if bs.len() == 1 {
                return Ok((bs.pop().unwrap(), sum));
            }
            self.charge(1)?;
            return Ok((if m == 1 { RawBool::Or(bs) } else { RawBool::And(bs) }, sum));
        }
        let m = m as usize;
        // Checked before any term is built.
        let size = self.at_least_size(ws, m)?;
        self.check_expansion(size)?;
        // Every term refers to the same copies (`share`: not clones of them): a lowered body such as
        // `unchanged(m[k])` can be large, and the clause estimate must see it before it is expanded.
        let mut terms = Vec::with_capacity(comb_capped(bs.len(), m, MAX_COUNT_TERMS) as usize);
        let mut idx: Vec<usize> = (0..m).collect();
        loop {
            self.charge(m as u64 + 1)?;
            terms.push(RawBool::And(idx.iter().map(|&i| bs[i].clone()).collect()));
            // Next combination in lexicographic order (`itertools.combinations`).
            let Some(p) = (0..m).rev().find(|&p| idx[p] != p + bs.len() - m) else {
                break;
            };
            idx[p] += 1;
            for q in p + 1..m {
                idx[q] = idx[q - 1] + 1;
            }
        }
        self.charge(1)?;
        Ok((RawBool::Or(terms), size))
    }

    /// Expanded size of `at_least(bs, ws, m)` for 1 < m < ws.len(), without building it
    /// (`_at_least_size`); a term count over MAX_COUNT_TERMS is a SPEC ERROR.
    fn at_least_size(&self, ws: &[i128], m: usize) -> Result<i128, String> {
        let n = ws.len();
        if comb_capped(n, m, MAX_COUNT_TERMS) > MAX_COUNT_TERMS {
            return Err(spec_err(
                format!(
                    "`count(...)` threshold {m} of {n} exceeds the combinatorial expansion limit ({MAX_COUNT_TERMS} terms)"
                ),
                Some(self.loc),
            ));
        }
        // Each of the C(n, m) terms holds m copies: every copy is in C(n - 1, m - 1) terms.
        Ok(comb_capped(n - 1, m - 1, MAX_COUNT_TERMS) as i128 * ws.iter().sum::<i128>())
    }

    /// `count(...) <op> target` over the body copies of sizes `ws` (`_desugar_count`), and its
    /// expanded size.
    fn desugar_count(
        &mut self,
        conds: Vec<RawBool>,
        ws: Vec<i128>,
        op: &str,
        target: i128,
    ) -> Result<(RawBool, i128), String> {
        let true_cnt = conds.iter().filter(|c| matches!(c, RawBool::Ast(BoolAst::Const(true)))).count() as i128;
        let (rem, rw): (Vec<RawBool>, Vec<i128>) =
            conds.into_iter().zip(ws).filter(|(c, _)| !matches!(c, RawBool::Ast(BoolAst::Const(_)))).unzip();
        let k = target - true_cnt;
        let n = rem.len() as i128;
        let sum: i128 = rw.iter().sum();
        let konst = |p: &Self, b: bool| {
            p.charge(1)?;
            Ok((RawBool::Ast(BoolAst::Const(b)), 1))
        };
        // The negations of the copies and their conjunction.
        let nots = |p: &Self, rem: Vec<RawBool>| -> Result<RawBool, String> {
            p.charge(rem.iter().map(neg_adds).sum::<u64>() + u64::from(rem.len() > 1))?;
            let mut v: Vec<RawBool> = rem.into_iter().map(neg_raw).collect();
            Ok(if v.len() == 1 { v.pop().unwrap() } else { RawBool::And(v) })
        };
        if n == 0 {
            return konst(self, cmp_int(op, 0, k));
        }
        match op {
            ">=" => {
                let rem = self.share(rem)?;
                self.at_least(rem, &rw, k)
            }
            ">" => {
                let rem = self.share(rem)?;
                self.at_least(rem, &rw, k + 1)
            }
            "<=" => {
                if k < 0 {
                    konst(self, false)
                } else if k >= n {
                    konst(self, true)
                } else if k == 0 {
                    Ok((nots(self, rem)?, sum))
                } else {
                    let rem = self.share(rem)?;
                    let (node, size) = self.at_least(rem, &rw, k + 1)?;
                    self.charge(neg_adds(&node))?;
                    Ok((neg_raw(node), size))
                }
            }
            "<" => self.desugar_count(rem, rw, "<=", k - 1),
            "==" => {
                if k < 0 || k > n {
                    konst(self, false)
                } else if k == 0 {
                    Ok((nots(self, rem)?, sum))
                } else if k == n {
                    if rem.len() != 1 {
                        self.charge(1)?;
                    }
                    Ok((if rem.len() == 1 { rem.into_iter().next().unwrap() } else { RawBool::And(rem) }, sum))
                } else {
                    // Both threshold expansions together are checked before either is built.
                    let mut both = 0i128;
                    for t in [k, k + 1] {
                        both += if 1 < t && t < n { self.at_least_size(&rw, t as usize)? } else { sum };
                    }
                    self.check_expansion(both)?;
                    let rem = self.share(rem)?;
                    // The second threshold's references to the copies.
                    self.charge(rem.len() as u64)?;
                    let (lo, w_lo) = self.at_least(rem.clone(), &rw, k)?;
                    let (hi, w_hi) = self.at_least(rem, &rw, k + 1)?;
                    self.charge(1 + neg_adds(&hi))?;
                    Ok((RawBool::And(vec![lo, neg_raw(hi)]), w_lo + w_hi))
                }
            }
            _ => {
                if k < 0 || k > n {
                    konst(self, true)
                } else {
                    let (node, size) = self.desugar_count(rem, rw, "==", k)?;
                    self.charge(neg_adds(&node))?;
                    Ok((neg_raw(node), size))
                }
            }
        }
    }

    fn lower_concrete_lit_cmp(
        &mut self,
        is_next: bool,
        name: &str,
        op: &str,
        neg_val: bool,
        val_tok: &str,
        orig: &str,
    ) -> Result<RawBool, String> {
        let Some(&di) = self.decl_by_name.get(name) else {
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
                        py_repr(orig),
                        py_repr(val_tok)
                    ),
                    Some(self.loc),
                ));
            }
            let (rhs_is_next, rhs_name) = self.split_var_tok(val_tok)?;
            if is_reserved(&rhs_name) {
                return Err(spec_err(
                    format!("Reserved word {} cannot be used as a variable in {}", py_repr(&rhs_name), py_repr(orig)),
                    Some(self.loc),
                ));
            }
            if !self.is_ident(&rhs_name) {
                return Err(spec_err(
                    format!(
                        "Unknown value or unsupported comparison in {}: {} is not a boolean `var`",
                        py_repr(orig),
                        py_repr(val_tok)
                    ),
                    Some(self.loc),
                ));
            }
            let Some(&rdi) = self.decl_by_name.get(&rhs_name) else {
                self.reject_bare_map(&rhs_name, orig)?;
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
                        py_repr(name),
                        kind_str(rdecl.kind),
                        py_repr(&rhs_name),
                        py_repr(orig)
                    ),
                    Some(self.loc),
                ));
            }
            if is_next {
                self.next_vars.insert(name.to_string());
            }
            if rhs_is_next {
                self.next_vars.insert(rhs_name.clone());
            }
            // Two literals, their equivalence, and its negation for `!=`.
            self.charge(3 + u64::from(op == "!="))?;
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
            .position(|v| matches!(v, Val::Enum(s) if s == val_tok));
        if !neg_val && (val_tok.starts_with("next.") || in_vals.is_none()) {
            let (rhs_is_next, rhs_name) = self.split_var_tok(val_tok)?;
            if is_reserved(&rhs_name) {
                return Err(spec_err(
                    format!("Reserved word {} cannot be used as a variable in {}", py_repr(&rhs_name), py_repr(orig)),
                    Some(self.loc),
                ));
            }
            if self.is_ident(&rhs_name) && (rhs_is_next || self.decl_by_name.contains_key(&rhs_name)) {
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
                            py_repr(name),
                            kind_str(rdecl.kind),
                            py_repr(&rhs_name),
                            py_repr(orig)
                        ),
                        Some(self.loc),
                    ));
                }
                if decl.values != rdecl.values {
                    let join = |d: &Decl| {
                        d.values
                            .iter()
                            .map(|v| match v {
                                Val::Enum(s) => s.clone(),
                                other => format!("{other:?}"),
                            })
                            .collect::<Vec<_>>()
                            .join(" | ")
                    };
                    return Err(spec_err(
                        format!(
                            "Cannot compare enum {} ({}) with enum {} ({}): enum value sets do not match in {}",
                            py_repr(name),
                            join(decl),
                            py_repr(&rhs_name),
                            join(rdecl),
                            py_repr(orig)
                        ),
                        Some(self.loc),
                    ));
                }
                if is_next {
                    self.next_vars.insert(name.to_string());
                }
                if rhs_is_next {
                    self.next_vars.insert(rhs_name.clone());
                }
                // A conjunction of two literals per value, their disjunction (two or more values), and its
                // negation for `!=`.
                let k = decl.atom_slots.len() as u64;
                self.charge(3 * k + u64::from(k > 1) + u64::from(op == "!="))?;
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

        if neg_val || !is_enum_val(val_tok) {
            return Err(spec_err(
                format!(
                    "Unknown value or unsupported comparison in {}: {} is not a declared value of enum {}",
                    py_repr(orig),
                    py_repr(val_tok),
                    py_repr(name)
                ),
                Some(self.loc),
            ));
        }
        let Some(vi) = in_vals else {
            return Err(spec_err(
                format!(
                    "Unknown value or unsupported comparison in {}: {} is not a declared value of enum {}",
                    py_repr(orig),
                    py_repr(val_tok),
                    py_repr(name)
                ),
                Some(self.loc),
            ));
        };
        if self.maps.contains(val_tok) {
            return Err(spec_err(
                format!(
                    "Ambiguous identifier {} in {}: matches both an enum value of {} and declared map {}",
                    py_repr(val_tok),
                    py_repr(orig),
                    py_repr(name),
                    py_repr(val_tok)
                ),
                Some(self.loc),
            ));
        }
        if let Some(&vdi) = self.decl_by_name.get(val_tok) {
            if self.decls[vdi].kind == DeclKind::Enum {
                return Err(spec_err(
                    format!(
                        "Ambiguous identifier {} in {}: matches both an enum value of {} and declared enum variable {}",
                        py_repr(val_tok),
                        py_repr(orig),
                        py_repr(name),
                        py_repr(val_tok)
                    ),
                    Some(self.loc),
                ));
            }
        }
        if is_next {
            self.next_vars.insert(name.to_string());
        }
        self.charge(1)?;
        Ok(RawBool::Ast(BoolAst::Lit {
            positive: op == "==",
            is_next,
            atom_idx: decl.atom_slots[vi],
        }))
    }

    fn parse_lit(&mut self) -> Result<RawBool, String> {
        let tok = self.take(None)?;
        if is_non_value_tok(&tok) {
            return Err(spec_err(
                format!("Unsupported literal or expression form {}", py_repr(&tok)),
                Some(self.loc),
            ));
        }
        if let Some(lsym) = self.get_sym_ref(&tok).cloned() {
            let lmap = &self.maps.list[lsym.map_idx];
            if matches!(self.peek(), Some("<") | Some("<=") | Some(">") | Some(">=")) {
                let op = self.peek().unwrap();
                return Err(spec_err(
                    format!(
                        "Ordered comparison `{op}` is only supported on `int` variables, not {} {}",
                        kind_str(lmap.value_kind),
                        py_repr(&lsym.shown)
                    ),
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
                        format!("Expected value after `{}{op}`", lsym.shown),
                        Some(self.loc),
                    ));
                };
                if is_non_value_tok(&nxt) {
                    return Err(spec_err(
                        format!("Expected value after `{}{op}`", lsym.shown),
                        Some(self.loc),
                    ));
                }
                let mut val_tok = self.take(None)?;
                if neg_val {
                    val_tok = format!("-{val_tok}");
                }
                let disp_rhs = self.display_tok(&val_tok);
                let orig = format!("{}{op}{disp_rhs}", lsym.shown);
                if !neg_val {
                    let rhs_bare = val_tok.strip_prefix("next.").unwrap_or(&val_tok);
                    if self.find_bound(rhs_bare).is_some() {
                        return Err(self.bound_err(rhs_bare));
                    }
                }
                let rsym_opt = (!neg_val).then(|| self.get_sym_ref(&val_tok).cloned()).flatten();
                let mut sym_vars = Vec::new();
                self.collect_sym_vars_from_ref(&lsym, &mut sym_vars);
                if let Some(ref rsym) = rsym_opt {
                    self.collect_sym_vars_from_ref(rsym, &mut sym_vars);
                }
                let rhs_raw = if neg_val { disp_rhs } else { val_tok };
                return self.expand_symbolic_atom(&sym_vars, |p, env| {
                    let lcell = p.resolve_sym_ref_cell(&lsym, env);
                    let r_tok = if let Some(ref rsym) = rsym_opt {
                        p.resolve_sym_ref_cell(rsym, env)
                    } else {
                        rhs_raw.clone()
                    };
                    p.lower_concrete_lit_cmp(false, &lcell, &op, neg_val, &r_tok, &orig)
                });
            }
            if lmap.value_kind != DeclKind::Bool {
                return Err(spec_err(
                    format!(
                        "{} is an enum/int; compare it with a value (`{}==v` / `{}!=v`) in {}",
                        py_repr(&lsym.shown),
                        lsym.shown,
                        lsym.shown,
                        py_repr(&lsym.shown)
                    ),
                    Some(self.loc),
                ));
            }
            let mut sym_vars = Vec::new();
            self.collect_sym_vars_from_ref(&lsym, &mut sym_vars);
            return self.expand_symbolic_atom(&sym_vars, |p, env| {
                let cell = p.resolve_sym_ref_cell(&lsym, env);
                let decl = &p.decls[p.decl_by_name[&cell]];
                p.charge(1)?;
                Ok(RawBool::Ast(BoolAst::Lit {
                    positive: true,
                    is_next: false,
                    atom_idx: decl.atom_slots[0],
                }))
            });
        }
        let (is_next, name) = if let Some(bare) = tok.strip_prefix("next.") {
            if self.find_bound(bare).is_some() {
                return Err(self.bound_err(bare));
            }
            self.split_var_tok(&tok)?
        } else {
            self.split_var_tok(&tok)?
        };
        if let Some((mi_l, idx_l)) = self.find_bound(&name) {
            if is_next {
                return Err(self.bound_err(&name));
            }
            if matches!(self.peek(), Some("==") | Some("!=")) {
                let op = self.take(None)?;
                let Some(nxt) = self.peek().map(str::to_string) else {
                    return Err(spec_err(
                        format!("Expected value after `{tok}{op}`"),
                        Some(self.loc),
                    ));
                };
                if nxt == "-" || is_non_value_tok(&nxt) {
                    return Err(self.bound_err(&name));
                }
                let rhs_tok = self.take(None)?;
                if let Some(bare) = rhs_tok.strip_prefix("next.") {
                    if self.find_bound(bare).is_some() {
                        return Err(self.bound_err(bare));
                    }
                    return Err(self.bound_err(&name));
                }
                let Some((mi_r, idx_r)) = self.find_bound(&rhs_tok) else {
                    return Err(self.bound_err(&name));
                };
                if mi_l.key_domains[0] != mi_r.key_domains[0] {
                    return Err(spec_err(
                        format!(
                            "Cannot compare bound variables {} (keys of map {}) and {} (keys of map {}): key domains do not match",
                            py_repr(&name),
                            py_repr(&mi_l.name),
                            py_repr(&rhs_tok),
                            py_repr(&mi_r.name)
                        ),
                        Some(self.loc),
                    ));
                }
                self.charge(1)?;
                let eq = idx_l == idx_r;
                return Ok(RawBool::Ast(BoolAst::Const(if op == "==" { eq } else { !eq })));
            }
            return Err(self.bound_err(&name));
        }
        if is_reserved(&name) {
            return Err(spec_err(
                format!("Reserved word {} cannot be used as a variable in {}", py_repr(&name), py_repr(&tok)),
                Some(self.loc),
            ));
        }
        if !self.is_ident(&name) {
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
                .unwrap_or(if self.maps.contains(&name) { "map" } else { "undeclared" });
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
            let disp_rhs = self.display_tok(&val_tok);
            let orig = format!("{tok}{op}{disp_rhs}");
            if !neg_val {
                let rhs_bare = val_tok.strip_prefix("next.").unwrap_or(&val_tok);
                if self.find_bound(rhs_bare).is_some() {
                    return Err(self.bound_err(rhs_bare));
                }
            }
            if let Some(lmap) = self.maps.get(&name) {
                if neg_val || self.is_sym_tok(&val_tok) {
                    return Err(spec_err(
                        format!(
                            "Cannot compare map {} with {} in {}: whole-map comparison requires another map with matching keys and values",
                            py_repr(&name),
                            py_repr(&disp_rhs),
                            py_repr(&orig)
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
                if let Some(rmap) = self.maps.get(&rhs_name) {
                    return self.parse_whole_map_cmp(is_next, lmap, &op, rhs_is_next, rmap, &orig);
                }
                if let Some(&rdi) = self.decl_by_name.get(&rhs_name) {
                    return Err(spec_err(
                        format!(
                            "Cannot compare map {} with {} {} in {}",
                            py_repr(&name),
                            kind_str(self.decls[rdi].kind),
                            py_repr(&rhs_name),
                            py_repr(&orig)
                        ),
                        Some(self.loc),
                    ));
                }
                return Err(spec_err(
                    format!(
                        "Cannot compare map {} with {} in {}: whole-map comparison requires another map with matching keys and values",
                        py_repr(&name),
                        py_repr(&disp_rhs),
                        py_repr(&orig)
                    ),
                    Some(self.loc),
                ));
            }
            if !neg_val {
                if let Some(rsym) = self.get_sym_ref(&val_tok).cloned() {
                    let mut sym_vars = Vec::new();
                    self.collect_sym_vars_from_ref(&rsym, &mut sym_vars);
                    return self.expand_symbolic_atom(&sym_vars, |p, env| {
                        let rcell = p.resolve_sym_ref_cell(&rsym, env);
                        p.lower_concrete_lit_cmp(is_next, &name, &op, false, &rcell, &orig)
                    });
                }
            }
            let rhs_raw = if neg_val { disp_rhs } else { val_tok };
            return self.lower_concrete_lit_cmp(is_next, &name, &op, neg_val, &rhs_raw, &orig);
        }

        let Some(&di) = self.decl_by_name.get(&name) else {
            self.reject_bare_map(&name, &tok)?;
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
        self.charge(1)?;
        Ok(RawBool::Ast(BoolAst::Lit {
            positive: true,
            is_next,
            atom_idx: decl.atom_slots[0],
        }))
    }
}

/// The tokens of a CLI expression (`bmc_compiler._tokenize_expr(expr, 1, None)`), for callers that
/// decide from tokens rather than from an error message.
pub(crate) fn tokenize_cli_expr(expr: &str) -> Result<Vec<String>, String> {
    tokenize_expr(
        expr,
        Loc {
            file: None,
            line_no: 1,
        },
    )
}

/// Expressions in a map or audit option use the same parser and domain limits as the specification.
pub(crate) struct StateExpr<'a> {
    decls: &'a [Decl],
    names: HashMap<String, usize>,
    maps: &'a [MapInfo],
    map_names: HashMap<String, usize>,
    context: &'a str,
    file: Option<&'a str>,
    /// The `MAX_SPEC_NODES` budget of the expressions this parser builds.
    nodes: NodeBudget,
    properties: PropertyBudget,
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
            maps: &spec.maps,
            map_names: spec.maps.iter().enumerate().map(|(i, m)| (m.name.clone(), i)).collect(),
            context,
            file,
            nodes: NodeBudget::new(),
            properties: PropertyBudget::new(1, MAX_OPTION_CLAUSES),
        }
    }
    /// Both a replay recipe and an atom predicate retain each Boolean mapping condition.
    pub(crate) fn mapping_rhs(spec: &'a Spec, file: &'a str) -> Self {
        let mut parser = Self::new(spec, "mapping", Some(file));
        parser.properties.copies = 2;
        parser
    }

    fn scope(&self) -> Scope<'_> {
        Scope {
            decls: self.decls,
            decl_by_name: &self.names,
            maps: Maps {
                list: self.maps,
                by_name: &self.map_names,
            },
            bindings: &[],
            properties: &self.properties,
            nodes: &self.nodes,
        }
    }
    pub(crate) fn boolean(&self, s: &str, line_no: usize) -> Result<BoolAst, String> {
        let loc = Loc {
            file: self.file,
            line_no,
        };
        let raw = parse_property(s, self.scope(), false, self.context, loc)?;
        Ok(raw_to_bool_ast(raw))
    }
    /// The internal name of the map cell `m[k]` written alone (a refinement-mapping left side),
    /// resolved with the spec's own key rules (`m[007]` is `m[7]` for integer keys); `None` if `s`
    /// is not a single `m[k]` token. An unknown map or key is a spec error (`refine._resolve_map_cell`).
    pub(crate) fn map_cell(&self, s: &str, line_no: usize) -> Result<Option<String>, String> {
        let loc = Loc {
            file: self.file,
            line_no,
        };
        let tokens = tokenize_expr(s, loc)?;
        if tokens.len() != 1 || !tokens[0].ends_with(']') || tokens[0].starts_with("next.") {
            return Ok(None);
        }
        let scope = self.scope();
        let mut cells = resolve_map_tokens(tokens, scope.decls, scope.decl_by_name, scope.maps, &[], &[], loc)?;
        Ok(cells.pop())
    }
    pub(crate) fn integer(&self, s: &str, line_no: usize) -> Result<IntAst, String> {
        let (expr, rest) = self.integer_prefix(s, line_no)?;
        if let Some(t) = rest {
            return Err(spec_err(
                format!("Unexpected trailing token {}", py_repr(&t)),
                Some(Loc {
                    file: self.file,
                    line_no,
                }),
            ));
        }
        Ok(expr)
    }
    /// The integer expression at the start of `s` and the first token after it, if any.
    pub(crate) fn integer_prefix(&self, s: &str, line_no: usize) -> Result<(IntAst, Option<String>), String> {
        let loc = Loc {
            file: self.file,
            line_no,
        };
        let scope = self.scope();
        let mut p = ExprParser {
            tokens: scope.tokens(s, loc)?,
            pos: 0,
            depth: 0,
            decls: self.decls,
            decl_by_name: &self.names,
            maps: scope.maps,
            allow_next: false,
            allow_havoc: false,
            next_ctx: self.context,
            loc,
            next_vars: HashSet::new(),
            unchanged_vars: HashSet::new(),
            havoc_vars: HashSet::new(),
            bindings: Vec::new(),
            qvars: Vec::new(),
            quant_product: 1,
            quant_kw: None,
            quant_depth: 0,
            quant_extra: 0,
            quant_work: 0,
            quant_seen: false,
            nodes: &self.nodes,
            sym_refs: Vec::new(),
        };
        let expr = p.parse_int_expr()?;
        Ok((expr, p.peek().map(str::to_owned)))
    }
    pub(crate) fn compare(
        &self,
        op: &str,
        x: &IntAst,
        y: &IntAst,
        line_no: usize,
    ) -> Result<BoolAst, String> {
        let loc = Loc {
            file: self.file,
            line_no,
        };
        lower_int_cmp(op, x, y, self.decls, &self.names, loc, &|n| self.nodes.charge(n, self.context, loc))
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

/// What an expression can name: the declared variables, the maps, and (inside an indexed-action
/// instance) the bound parameters.
#[derive(Clone, Copy)]
struct Scope<'a> {
    decls: &'a [Decl],
    decl_by_name: &'a HashMap<String, usize>,
    maps: Maps<'a>,
    bindings: ActionBindings<'a>,
    properties: &'a PropertyBudget,
    nodes: &'a NodeBudget,
}

impl<'a> Scope<'a> {
    /// Tokens of `expr` with every `m[k]` / `m[k1,k2]` replaced by its cell (constant/bound keys
    /// only), checked against `MAX_EXPR_DEPTH`.
    fn tokens(&self, expr: &str, loc: Loc<'_>) -> Result<Vec<String>, String> {
        let mut tokens = tokenize_expr(expr, loc)?;
        if tokens.iter().any(|t| t.ends_with(']')) {
            tokens = resolve_map_tokens(
                tokens,
                self.decls,
                self.decl_by_name,
                self.maps,
                &bound_of(self.bindings),
                &[],
                loc,
            )?;
        }
        let depth = expr_depth(&tokens);
        if depth > MAX_EXPR_DEPTH {
            return Err(spec_err(xiryu_decl_ir::depth::nesting_message(depth), Some(loc)));
        }
        Ok(tokens)
    }

    /// Tokens of `expr` with constant/bound cells resolved and symbolic reads `m[x]` collected into
    /// `SymMapRef`s, checked against `MAX_EXPR_DEPTH`.
    fn tokens_with_sym(&self, expr: &str, loc: Loc<'_>) -> Result<(Vec<String>, Vec<SymMapRef>), String> {
        let mut tokens = tokenize_expr(expr, loc)?;
        let mut sym_refs = Vec::new();
        if tokens.iter().any(|t| t.ends_with(']')) {
            let (resolved, refs) = resolve_map_tokens_with_sym(
                tokens,
                self.decls,
                self.decl_by_name,
                self.maps,
                &bound_of(self.bindings),
                &[],
                true,
                loc,
            )?;
            tokens = resolved;
            sym_refs = refs;
        }
        let depth = expr_depth(&tokens);
        if depth > MAX_EXPR_DEPTH {
            return Err(spec_err(xiryu_decl_ir::depth::nesting_message(depth), Some(loc)));
        }
        Ok((tokens, sym_refs))
    }
}

/// Nesting depth of an expression, from its tokens (`bmc_compiler._expr_depth`, Issue #126; the
/// rule is `xiryu_decl_ir::depth::expr_nesting_depth`, shared with the DSFL parser).
pub(crate) fn expr_depth(tokens: &[String]) -> usize {
    xiryu_decl_ir::depth::expr_nesting_depth(tokens.iter().map(String::as_str))
}

/// An expression before `raw_to_bool_ast`: an expression in the clause estimate is
/// expanded only after the estimate accepts it (`ClauseBudget::add_raw`).
fn parse_raw_with_next(
    expr: &str,
    scope: Scope<'_>,
    allow_next: bool,
    next_ctx: &str,
    loc: Loc<'_>,
    allow_havoc: bool,
) -> Result<(RawBool, HashSet<String>), String> {
    let (tokens, sym_refs) = scope.tokens_with_sym(expr, loc)?;
    let mut parser = ExprParser {
        tokens,
        pos: 0,
        depth: 0,
        decls: scope.decls,
        decl_by_name: scope.decl_by_name,
        maps: scope.maps,
        allow_next,
        allow_havoc,
        next_ctx,
        loc,
        next_vars: HashSet::new(),
        unchanged_vars: HashSet::new(),
        havoc_vars: HashSet::new(),
        bindings: bound_of(scope.bindings),
        qvars: Vec::new(),
        quant_product: 1,
        quant_kw: None,
        quant_depth: 0,
        quant_extra: 0,
        quant_work: 0,
        quant_seen: false,
        nodes: scope.nodes,
        sym_refs,
    };
    let raw = parser.parse()?;
    Ok((raw, parser.next_vars))
}

/// Delay `raw_to_bool_ast` until the whole spec has parsed so later spec errors are
/// reported before building a large `count(...)` expansion.
enum Deferred {
    Ast(BoolAst),
    Raw(RawBool),
    /// `neg_bool_ast` of the expression.
    Neg(RawBool),
    /// `neg_bool_ast(lhs) or rhs` (`weak_fair <enabled> -> <taken>`).
    OrNeg(RawBool, RawBool),
}

impl Deferred {
    fn finish(self) -> BoolAst {
        match self {
            Deferred::Ast(a) => a,
            Deferred::Raw(r) => raw_to_bool_ast(r),
            Deferred::Neg(r) => neg_bool_ast(raw_to_bool_ast(r)),
            Deferred::OrNeg(l, r) => BoolAst::Or(vec![neg_bool_ast(raw_to_bool_ast(l)), raw_to_bool_ast(r)]),
        }
    }
}

fn finish_all(items: Vec<Deferred>) -> Vec<BoolAst> {
    items.into_iter().map(Deferred::finish).collect()
}

/// `lhs -> rhs` of a parsed expression whose `raw_to_bool_ast` is a `BoolAst::Imp`.
fn split_imp(raw: RawBool) -> Option<(RawBool, RawBool)> {
    match raw {
        RawBool::Imp(l, r) => Some((*l, *r)),
        RawBool::Ast(BoolAst::Imp(l, r)) => Some((RawBool::Ast(*l), RawBool::Ast(*r))),
        _ => None,
    }
}

/// A boolean expression with the expansion deferred (`Deferred`).
fn parse_deferred(
    expr: &str,
    scope: Scope<'_>,
    allow_next: bool,
    next_ctx: &str,
    loc: Loc<'_>,
) -> Result<RawBool, String> {
    Ok(parse_raw_with_next(expr, scope, allow_next, next_ctx, loc, false)?.0)
}

/// Charge init once and state properties at every declared state, including step zero.
/// Option expressions are counted once, Boolean mapping conditions twice.
struct PropertyBudget {
    used: std::cell::Cell<u64>,
    copies: u64,
    limit: u64,
}

impl PropertyBudget {
    fn new(copies: u64, limit: u64) -> Self {
        Self { used: std::cell::Cell::new(0), copies, limit }
    }

    fn charge(&self, cost: u64, ctx: &str, loc: Loc<'_>) -> Result<(), String> {
        let copies = if ctx == "init" { 1 } else { self.copies };
        let total = self.used.get().saturating_add(cost.saturating_mul(copies));
        if total > self.limit {
            return Err(spec_err(
                format!(
                    "`{ctx}` takes the total over {} estimated CNF clauses (expression cost {cost} x {copies}), \
                     the limit for one specification or expression group",
                    self.limit
                ),
                Some(loc),
            ));
        }
        self.used.set(total);
        Ok(())
    }
}

/// `parse_deferred` of a property, checked against `MAX_PROPERTY_CLAUSES` before it is expanded.
fn parse_property(
    expr: &str,
    scope: Scope<'_>,
    allow_next: bool,
    next_ctx: &str,
    loc: Loc<'_>,
) -> Result<RawBool, String> {
    let raw = parse_deferred(expr, scope, allow_next, next_ctx, loc)?;
    let cost = raw_cost(&raw, MAX_PROPERTY_CLAUSES);
    if cost > MAX_PROPERTY_CLAUSES {
        return Err(spec_err(
            format!(
                "`{next_ctx}` needs more than {MAX_PROPERTY_CLAUSES} CNF clauses with every quantifier expanded, the \
                 limit for one property; use smaller maps or split the formula"
            ),
            Some(loc),
        ));
    }
    scope.properties.charge(cost, next_ctx, loc)?;
    Ok(raw)
}

/// Nodes `neg_bool_ast(node)` adds: a `Not`, unless it flips a literal or removes a negation.
fn neg_ast_adds(node: &BoolAst) -> u64 {
    match node {
        BoolAst::Const(_) | BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } | BoolAst::Not(_) => 0,
        _ => 1,
    }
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
    #[cfg(test)]
    ONE_HOT_CALLS.with(|c| c.set(c.get() + 1));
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

/// Parse resolved `.xry` lines into `(cnf::Spec, action_frames)` preserving each action's
/// declared automatic-frame variable list from `ActionMetadata.frame` (Issue #457 Step 3).
pub fn parse_xry_resolved_with_frames(lines: &[XryLine<'_>]) -> Result<(Spec, Vec<Vec<String>>), String> {
    let mut meta: Vec<ActionMetadata> = Vec::new();
    let spec = parse_with_metadata(lines, MAX_CLAUSES_PER_TRANSITION, Some(&mut meta))?;
    let frames = meta.into_iter().map(|m| m.frame).collect();
    Ok((spec, frames))
}

/// Parse `.xry` source text into `(cnf::Spec, action_frames)` preserving each action's declared
/// automatic-frame variable list from `ActionMetadata.frame` (Issue #457 Step 3).
pub fn parse_xry_spec_with_frames(xry_text: &str) -> Result<(Spec, Vec<Vec<String>>), String> {
    let lines: Vec<XryLine<'_>> = xry_text
        .split('\n')
        .enumerate()
        .map(|(i, t)| XryLine {
            text: t,
            file: None,
            line_no: i + 1,
        })
        .collect();
    parse_xry_resolved_with_frames(&lines)
}

/// Maximum decimal digits allowed in an `int` declaration endpoint, matching Python's default
/// `sys.get_int_max_str_digits()` (Issue #134).
const MAX_INT_DECL_DIGITS: usize = 4300;

fn truncate_for_err(s: &str) -> String {
    if s.chars().count() <= 80 {
        s.to_owned()
    } else {
        s.chars().take(77).collect::<String>() + "..."
    }
}

/// `bmc_compiler._check_width`: at most `MAX_DOMAIN_VALUES` values (`None`: at least 10**30).
fn check_width(name: &str, width: Option<u128>, line: &str, loc: Loc<'_>) -> Result<(), String> {
    if width.is_some_and(|w| w <= MAX_DOMAIN_VALUES as u128) {
        return Ok(());
    }
    let shown = truncate_for_err(line);
    let count = match width {
        Some(w) if w < 10u128.pow(15) => w.to_string(),
        _ => "too many".to_owned(),
    };
    Err(spec_err(
        format!(
            "{} has {count} values; an enum/int may have at most {MAX_DOMAIN_VALUES}: {}",
            py_repr(name),
            py_repr(&shown)
        ),
        Some(loc),
    ))
}

fn check_decl_name(
    raw_name: &str,
    line: &str,
    decl_by: &HashMap<String, usize>,
    maps: &HashMap<String, usize>,
    loc: Loc<'_>,
) -> Result<String, String> {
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
    if maps.contains_key(name) {
        return Err(spec_err(
            format!("{} is already declared as a map or set ({})", py_repr(name), py_repr(line)),
            Some(loc),
        ));
    }
    Ok(name.to_string())
}

/// `(-?\d+)\.\.(-?\d+)` (fullmatch; no spaces around `..`, like `int`) on an all-ASCII text:
/// `_MAP_RANGE_RE` plus the `isascii` check of `_parse_int_range`.
/// Returns `((negative, digits), (negative, digits))`.
fn match_int_range(text: &str) -> Option<((bool, &str), (bool, &str))> {
    if !text.is_ascii() {
        return None;
    }
    let b = text.as_bytes();
    let num = |i: &mut usize| -> Option<(bool, &str)> {
        let neg = b.get(*i) == Some(&b'-');
        if neg {
            *i += 1;
        }
        let s = *i;
        while *i < b.len() && b[*i].is_ascii_digit() {
            *i += 1;
        }
        (*i > s).then(|| (neg, &text[s..*i]))
    };
    let mut i = 0usize;
    let lo = num(&mut i)?;
    if !text[i..].starts_with("..") {
        return None;
    }
    i += 2;
    let hi = num(&mut i)?;
    (i == b.len()).then_some((lo, hi))
}

/// Python `int()` of a matched `-?\d+`: its normalized spelling and the value if it fits in an i64.
fn norm_int(neg: bool, digits: &str) -> (String, Option<i64>) {
    let d = digits.trim_start_matches('0');
    let shown = if d.is_empty() {
        "0".to_string()
    } else if neg {
        format!("-{d}")
    } else {
        d.to_string()
    };
    let v = shown.parse::<i64>().ok();
    (shown, v)
}

/// `_norm_int` of a matched `[+-]?[0-9]+`.
fn norm_int_text(text: &str) -> (String, Option<i64>) {
    norm_int(text.starts_with('-'), text.trim_start_matches(['+', '-']))
}

fn parse_int_range(text: &str, what: &str, line: &str, loc: Loc<'_>) -> Result<Vec<i64>, String> {
    let Some(((ln, ld), (hn, hd))) = match_int_range(text) else {
        return Err(spec_err(
            format!("Invalid {what} {} in {}", py_repr(text), py_repr(line)),
            Some(loc),
        ));
    };
    let mut ends = [0i64; 2];
    for (slot, (neg, digits)) in [(ln, ld), (hn, hd)].into_iter().enumerate() {
        let (shown, v) = norm_int(neg, digits);
        let Some(v) = v else {
            return Err(spec_err(
                format!(
                    "{what} endpoint {shown} does not fit in a signed 64-bit integer: {}",
                    py_repr(line)
                ),
                Some(loc),
            ));
        };
        ends[slot] = v;
    }
    let [lo, hi] = ends;
    let width = i128::from(hi) - i128::from(lo) + 1;
    if width < 1 {
        return Err(spec_err(
            format!("{what} {} is empty (lo > hi): {}", py_repr(text), py_repr(line)),
            Some(loc),
        ));
    }
    if width > MAX_DOMAIN_VALUES as i128 {
        return Err(spec_err(
            format!(
                "{what} {} has {width} values; at most {MAX_DOMAIN_VALUES} are allowed: {}",
                py_repr(text),
                py_repr(line)
            ),
            Some(loc),
        ));
    }
    Ok((lo..=hi).collect())
}

fn parse_labels(text: &str, what: &str, line: &str, loc: Loc<'_>) -> Result<Vec<String>, String> {
    let vals: Vec<&str> = text.split('|').map(str::trim).collect();
    if vals.len() > MAX_DOMAIN_VALUES {
        return Err(spec_err(
            format!(
                "{what} has {} values; at most {MAX_DOMAIN_VALUES} are allowed: {}",
                vals.len(),
                py_repr(line)
            ),
            Some(loc),
        ));
    }
    for (i, v) in vals.iter().enumerate() {
        if !is_enum_val(v) {
            return Err(spec_err(
                format!("Invalid {what} {} in {}", py_repr(v), py_repr(line)),
                Some(loc),
            ));
        }
        if is_reserved(v) {
            return Err(spec_err(
                format!("{} is a reserved word and cannot be a {what}: {}", py_repr(v), py_repr(line)),
                Some(loc),
            ));
        }
        if vals[..i].contains(v) {
            return Err(spec_err(
                format!("duplicate {what} {}: {}", py_repr(v), py_repr(line)),
                Some(loc),
            ));
        }
    }
    Ok(vals.into_iter().map(str::to_string).collect())
}

/// Count before copying a map's value table into every cell. Boolean sets need a
/// cell limit too: they contribute no one-hot clauses, even with a default.
#[derive(Default)]
struct GeneratedBudget {
    cells: usize,
    clauses: u64,
}

impl GeneratedBudget {
    fn add(&mut self, cost: u64, loc: Loc<'_>) -> Result<(), String> {
        self.clauses = self.clauses.saturating_add(cost);
        if self.clauses > MAX_GENERATED_CLAUSES {
            return Err(spec_err(
                format!("one-hot constraints and automatic frames exceed {MAX_GENERATED_CLAUSES} estimated CNF clauses"),
                Some(loc),
            ));
        }
        Ok(())
    }
}

/// Parse `map <name> : <keys> -> <values> [= <default>]`, `set <name> : <keys> [= {..}]`, or
/// `rel <name> : <keys> [= true|false]` (Issue #119 Phase 1 + 1c). Returns the map and its default text.
fn parse_map_decl(
    line: &str,
    kw: &str,
    decl_index: usize,
    generated: &mut GeneratedBudget,
    decl_by_name: &HashMap<String, usize>,
    map_by_name: &HashMap<String, usize>,
    loc: Loc<'_>,
) -> Result<(MapInfo, Option<String>), String> {
    let body = &line[kw.len() + 1..];
    let form = match kw {
        "map" => "`map` needs the form `map <name> : <keys> -> <values> [= <default>]`",
        "set" => "`set` needs the form `set <name> : <keys> [= {k1, k2}]`",
        _ => "`rel` needs the form `rel <name> : <k1>, <k2>, ... [= true|false]`",
    };
    let form_err = || spec_err(format!("{form}: {}", py_repr(line)), Some(loc));
    let Some((name_raw, rest)) = body.split_once(':') else {
        return Err(form_err());
    };
    let name = check_decl_name(name_raw, line, decl_by_name, map_by_name, loc)?;
    let (rest, default) = match rest.split_once('=') {
        Some((r, d)) => {
            let d = d.trim();
            if d.is_empty() {
                return Err(form_err());
            }
            (r, Some(d.to_string()))
        }
        None => (rest, None),
    };
    let (keys_text, vals_text) = if kw == "map" {
        let Some((k, v)) = rest.split_once("->") else {
            return Err(form_err());
        };
        (k.trim(), v.trim())
    } else {
        if rest.contains("->") {
            return Err(form_err());
        }
        (rest.trim(), "bool")
    };
    if keys_text.is_empty() || vals_text.is_empty() {
        return Err(form_err());
    }
    let axis_texts: Vec<&str> = keys_text.split(',').map(str::trim).collect();
    if kw == "set" && axis_texts.len() != 1 {
        return Err(spec_err(
            format!(
                "`set` takes a single key domain; use `rel` or `map` for multi-argument keys: {}",
                py_repr(line)
            ),
            Some(loc),
        ));
    }
    let mut key_domains: Vec<Vec<MapKey>> = Vec::with_capacity(axis_texts.len());
    let mut total_cells: u128 = 1;
    for axis_text in &axis_texts {
        if axis_text.is_empty() {
            return Err(form_err());
        }
        let axis_keys: Vec<MapKey> = if axis_text.contains("..") {
            parse_int_range(axis_text, "key range", line, loc)?
                .into_iter()
                .map(MapKey::Int)
                .collect()
        } else {
            parse_labels(axis_text, "key", line, loc)?
                .into_iter()
                .map(MapKey::Label)
                .collect()
        };
        total_cells = total_cells.saturating_mul(axis_keys.len() as u128);
        key_domains.push(axis_keys);
    }
    let (value_kind, values): (DeclKind, Vec<Val>) = if vals_text == "bool" {
        (DeclKind::Bool, Vec::new())
    } else if vals_text.contains("..") {
        let vs = parse_int_range(vals_text, "value range", line, loc)?;
        (DeclKind::Int, vs.into_iter().map(Val::Int).collect())
    } else {
        let vs = parse_labels(vals_text, "value", line, loc)?;
        (DeclKind::Enum, vs.into_iter().map(Val::Enum).collect())
    };
    if value_kind != DeclKind::Bool {
        let nv = values.len() as u128;
        let excl = total_cells.saturating_mul(nv * (nv - 1) / 2);
        if excl > MAX_MAP_EXCLUSIVITY {
            return Err(spec_err(
                format!(
                    "map {} needs {excl} value-exclusivity clauses per step ({total_cells} keys x {} values); at most {MAX_MAP_EXCLUSIVITY} are allowed: {}",
                    py_repr(&name),
                    values.len(),
                    py_repr(line)
                ),
                Some(loc),
            ));
        }
    }
    if total_cells > MAX_MAP_CELLS as u128 || generated.cells.saturating_add(total_cells as usize) > MAX_MAP_CELLS {
        return Err(spec_err(format!("maps and sets exceed {MAX_MAP_CELLS} cells in total"), Some(loc)));
    }
    let n_cells = total_cells as usize;
    generated.cells += n_cells;
    if value_kind != DeclKind::Bool {
        generated.add(n_cells as u64 * exclusivity_cost(values.len()), loc)?;
    }
    let mut cells = Vec::with_capacity(n_cells);
    let arity = key_domains.len();
    let mut idx = vec![0usize; arity];
    loop {
        let mut cell = format!("@{decl_index}");
        for &j in &idx {
            use std::fmt::Write as _;
            let _ = write!(cell, ".{j}");
        }
        cells.push(cell);
        let mut pos = arity;
        while pos > 0 {
            pos -= 1;
            idx[pos] += 1;
            if idx[pos] < key_domains[pos].len() {
                break;
            }
            idx[pos] = 0;
            if pos == 0 {
                pos = usize::MAX;
                break;
            }
        }
        if pos == usize::MAX {
            break;
        }
    }
    Ok((
        MapInfo {
            name,
            decl_index,
            is_set: kw == "set",
            key_domains,
            value_kind,
            values,
            cells,
            line_no: loc.line_no,
            file: loc.file.map(str::to_string),
        },
        default,
    ))
}

/// The per-cell initial conditions of `= <default>`, built directly as literals (`_map_default_inits`).
fn map_default_inits(
    mi: &MapInfo,
    default: &str,
    line: &str,
    decls: &[Decl],
    decl_by_name: &HashMap<String, usize>,
    loc: Loc<'_>,
) -> Result<Vec<BoolAst>, String> {
    let slots = |value: Option<usize>| -> Vec<usize> {
        mi.cells
            .iter()
            .map(|c| decls[decl_by_name[c]].atom_slots[value.unwrap_or(0)])
            .collect()
    };
    let lit = |positive: bool, atom_idx: usize| BoolAst::Lit {
        positive,
        is_next: false,
        atom_idx,
    };
    if mi.is_set {
        if !(default.starts_with('{') && default.ends_with('}')) {
            return Err(spec_err(
                format!("`set` default must be a literal `{{k1, k2}}`: {}", py_repr(line)),
                Some(loc),
            ));
        }
        let inner = default[1..default.len() - 1].trim();
        let mut members: Vec<usize> = Vec::new();
        if !inner.is_empty() {
            let shown = format!("{} = {default}", mi.name);
            for raw in inner.split(',').map(str::trim) {
                if raw.is_empty() || !is_map_key_token(raw) {
                    return Err(spec_err(
                        format!("Invalid element {} in `set` default: {}", py_repr(raw), py_repr(line)),
                        Some(loc),
                    ));
                }
                let idx = resolve_axis_key(mi, 0, raw, &[], None, &shown, loc, "Parameter")?;
                if members.contains(&idx) {
                    return Err(spec_err(
                        format!("duplicate element {} in `set` default: {}", py_repr(raw), py_repr(line)),
                        Some(loc),
                    ));
                }
                members.push(idx);
            }
        }
        return Ok(slots(None)
            .into_iter()
            .enumerate()
            .map(|(j, s)| lit(members.contains(&j), s))
            .collect());
    }
    match mi.value_kind {
        DeclKind::Bool => {
            if default != "true" && default != "false" {
                return Err(spec_err(
                    format!(
                        "default of bool map {} must be `true` or `false`: {}",
                        py_repr(&mi.name),
                        py_repr(line)
                    ),
                    Some(loc),
                ));
            }
            Ok(slots(None).into_iter().map(|s| lit(default == "true", s)).collect())
        }
        DeclKind::Int => {
            let body = default.strip_prefix('-').unwrap_or(default);
            let vi = if is_digits(body) {
                norm_int_text(default)
                    .1
                    .and_then(|v| mi.values.iter().position(|x| *x == Val::Int(v)))
            } else {
                None
            };
            let Some(vi) = vi else {
                let (Val::Int(lo), Val::Int(hi)) = (&mi.values[0], &mi.values[mi.values.len() - 1]) else {
                    unreachable!("int map with non-int values")
                };
                return Err(spec_err(
                    format!(
                        "default {} is not a value of map {} ({lo}..{hi}): {}",
                        py_repr(default),
                        py_repr(&mi.name),
                        py_repr(line)
                    ),
                    Some(loc),
                ));
            };
            Ok(slots(Some(vi)).into_iter().map(|s| lit(true, s)).collect())
        }
        DeclKind::Enum => {
            let Some(vi) = mi
                .values
                .iter()
                .position(|x| matches!(x, Val::Enum(s) if s == default))
            else {
                let joined = mi
                    .values
                    .iter()
                    .map(|v| match v {
                        Val::Enum(s) => s.as_str(),
                        _ => "",
                    })
                    .collect::<Vec<_>>()
                    .join(" | ");
                return Err(spec_err(
                    format!(
                        "default {} is not a value of map {} ({joined}): {}",
                        py_repr(default),
                        py_repr(&mi.name),
                        py_repr(line)
                    ),
                    Some(loc),
                ));
            };
            Ok(slots(Some(vi)).into_iter().map(|s| lit(true, s)).collect())
        }
    }
}

/// `_INDEXED_ACTION_RE` (`([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)`, fullmatch): (name, text in parens).
fn split_indexed_action(aname: &str) -> Option<(&str, &str)> {
    let open = aname.find('(')?;
    if !aname.ends_with(')') {
        return None;
    }
    let name = aname[..open].trim_end_matches(char::is_whitespace);
    is_name(name).then(|| (name, &aname[open + 1..aname.len() - 1]))
}

/// `([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([A-Za-z_][A-Za-z0-9_]*)` (fullmatch): (parameter, map).
fn split_action_param(p: &str) -> Option<(&str, &str)> {
    let end = p
        .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .unwrap_or(p.len());
    let (param, rest) = p.split_at(end);
    let r1 = rest.trim_start_matches(char::is_whitespace);
    if !is_name(param) || r1.len() == rest.len() {
        return None;
    }
    let r2 = r1.strip_prefix("in")?;
    let mname = r2.trim_start_matches(char::is_whitespace);
    (mname.len() < r2.len() && is_name(mname)).then_some((param, mname))
}

/// Upper bound on the clauses the CNF emitter produces for `node` under one guard, in either
/// polarity (`<->` is expanded twice). Saturates at `budget + 1` (`_ast_cost`). Post-order without
/// recursion, so deep `<->` / `->` chains cannot overflow the stack; every rule is monotone and at
/// least the cost of each child, so saturating every node gives the same result as the root only.
fn ast_cost(node: &BoolAst, budget: u64) -> u64 {
    let cap = budget.saturating_add(1);
    let mut stack: Vec<(&BoolAst, bool)> = vec![(node, false)];
    let mut vals: Vec<u64> = Vec::new();
    while let Some((cur, expanded)) = stack.pop() {
        let kids: &[BoolAst] = match cur {
            BoolAst::Const(_) | BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } => {
                vals.push(1);
                continue;
            }
            BoolAst::Not(sub) => std::slice::from_ref(sub.as_ref()),
            BoolAst::And(items) | BoolAst::Or(items) => items,
            BoolAst::Imp(..) | BoolAst::Iff { .. } => &[],
        };
        let pair = match cur {
            BoolAst::Imp(l, r) | BoolAst::Iff { lhs: l, rhs: r, .. } => Some([l.as_ref(), r.as_ref()]),
            _ => None,
        };
        let n = pair.map_or(kids.len(), |_| 2);
        if !expanded {
            stack.push((cur, true));
            match pair {
                Some(p) => stack.extend(p.into_iter().map(|k| (k, false))),
                None => stack.extend(kids.iter().map(|k| (k, false))),
            }
            continue;
        }
        let costs = vals.split_off(vals.len() - n);
        let sum = costs.iter().fold(0u64, |a, &c| a.saturating_add(c));
        let value = match cur {
            BoolAst::Not(_) => sum,
            BoolAst::And(_) | BoolAst::Or(_) | BoolAst::Imp(..) => sum.saturating_add(1),
            _ => sum.saturating_mul(2).saturating_add(2),
        };
        vals.push(value.min(cap));
    }
    vals[0]
}

/// `ast_cost(&raw_to_bool_ast(node), budget)` without expanding `RawBool::Shared` copies: each is
/// costed once and counted once per parent (`_ast_cost` keys its memo by object, as here by pointer).
fn raw_cost(node: &RawBool, budget: u64) -> u64 {
    fn go(node: &RawBool, budget: u64, memo: &mut HashMap<*const RawBool, u64>) -> u64 {
        let cap = budget.saturating_add(1);
        let sum = |items: &mut dyn Iterator<Item = &RawBool>, memo: &mut HashMap<*const RawBool, u64>| {
            items.fold(0u64, |a, k| a.saturating_add(go(k, budget, memo)))
        };
        let value = match node {
            RawBool::Ast(a) => return ast_cost(a, budget),
            RawBool::Havoc => unreachable!("Havoc stripped before the estimate"),
            RawBool::Shared(sub) => {
                let key = std::rc::Rc::as_ptr(sub);
                if let Some(&c) = memo.get(&key) {
                    return c;
                }
                let c = go(sub, budget, memo);
                memo.insert(key, c);
                return c;
            }
            RawBool::Not(sub) => go(sub, budget, memo),
            RawBool::And(items) | RawBool::Or(items) => sum(&mut items.iter(), memo).saturating_add(1),
            RawBool::Imp(l, r) => sum(&mut [l.as_ref(), r.as_ref()].into_iter(), memo).saturating_add(1),
            RawBool::Iff { lhs, rhs, .. } => {
                sum(&mut [lhs.as_ref(), rhs.as_ref()].into_iter(), memo).saturating_mul(2).saturating_add(2)
            }
        };
        value.min(cap)
    }
    go(node, budget, &mut HashMap::new())
}

fn frame_cost(d: &Decl) -> u64 {
    if d.kind == DeclKind::Bool {
        2
    } else {
        d.values.len() as u64
    }
}

/// Clauses per transition of a spec with maps (design §6, `_ClauseBudget`): S value exclusivity of
/// enum/int variables and cells, A action exclusivity, B `trans` and `rule` bodies, then per action
/// instance F its automatic frame and B its guard and effect (`ast_cost`), added in that order. The
/// first addition that takes the total over `limit` is the SPEC ERROR, showing the parts so far.
struct ClauseBudget {
    limit: u64,
    /// S, F, A, B
    c: [u64; 4],
}

const BUDGET_S: usize = 0;
const BUDGET_F: usize = 1;
const BUDGET_A: usize = 2;
const BUDGET_B: usize = 3;

impl ClauseBudget {
    fn total(&self) -> u64 {
        self.c.iter().fold(0u64, |a, &n| a.saturating_add(n))
    }

    fn add(&mut self, part: usize, n: u64) -> Result<(), String> {
        self.c[part] = self.c[part].saturating_add(n);
        if self.total() > self.limit {
            let c = self.c;
            return Err(spec_err(
                format!(
                    "the spec needs more than {} CNF clauses per transition, the limit for specs with maps \
                     (counted before stopping: S={} value exclusivity, F={} frames, A={} action exclusivity, \
                     B={} guards/effects/trans/rules)",
                    self.limit, c[BUDGET_S], c[BUDGET_F], c[BUDGET_A], c[BUDGET_B]
                ),
                None,
            ));
        }
        Ok(())
    }

    /// Adds the `ast_cost` of the expression `raw_to_bool_ast(raw)` will build (`raw_cost`).
    fn add_raw(&mut self, raw: &RawBool) -> Result<(), String> {
        let room = self.limit - self.total();
        self.add(BUDGET_B, raw_cost(raw, room))
    }

    /// The estimate of `raw`, a rule to be added after the `trans` lines (`add`), when it fits with
    /// the rules before it (`pending`); otherwise the error `add` gives for all of them now.
    fn check_pending(&self, pending: &[u64], raw: &RawBool) -> Result<u64, String> {
        let before = pending.iter().fold(0u64, |a, &n| a.saturating_add(n));
        let room = self.limit.saturating_sub(self.total().saturating_add(before));
        let cost = raw_cost(raw, room);
        let mut all = ClauseBudget { limit: self.limit, c: self.c };
        all.add(BUDGET_B, before.saturating_add(cost))?;
        Ok(cost)
    }
}

/// `_exclusivity_cost`: one at-least-one clause plus C(n, 2) at-most-one clauses per enum/int.
fn exclusivity_cost(n_values: usize) -> u64 {
    let n = n_values as u64;
    n * n.saturating_sub(1) / 2 + 1
}

/// `_action_exclusivity_cost`.
fn action_exclusivity_cost(n_actions: u64) -> u64 {
    if n_actions == 0 {
        0
    } else {
        n_actions.saturating_mul(n_actions - 1) / 2 + 1
    }
}

#[cfg(test)]
thread_local! {
    static ONE_HOT_CALLS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    static UNCHANGED_CALLS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    static THRESHOLDS: std::cell::RefCell<Vec<i128>> = const { std::cell::RefCell::new(Vec::new()) };
    static LAST_ESTIMATE: std::cell::Cell<Option<[u64; 4]>> = const { std::cell::Cell::new(None) };
    /// The nodes the last accepted spec of this thread charged to its `NodeBudget`.
    static LAST_NODES: std::cell::Cell<u64> = const { std::cell::Cell::new(0) };
}

/// Parse pre-resolved `.xry` lines (preserving original `file` and `line_no` across `include`)
/// into `cnf::Spec`.
pub fn parse_xry_resolved(resolved_lines: &[XryLine<'_>]) -> Result<Spec, String> {
    parse_xry_resolved_with_limit(resolved_lines, MAX_CLAUSES_PER_TRANSITION)
}

/// [`parse_xry_resolved`] with an explicit clauses-per-transition limit (tests use small ones).
pub(crate) fn parse_xry_resolved_with_limit(
    resolved_lines: &[XryLine<'_>],
    clause_limit: u64,
) -> Result<Spec, String> {
    parse_with_metadata(resolved_lines, clause_limit, None)
}

/// Source and frame data needed by trace replay and contract export, omitted from the SAT model.
pub(crate) struct ActionMetadata {
    pub frame: Vec<String>,
    pub line_no: usize,
    pub file: Option<String>,
    pub parameters: Vec<String>,
}

pub(crate) fn parse_with_metadata(
    resolved_lines: &[XryLine<'_>],
    clause_limit: u64,
    metadata: Option<&mut Vec<ActionMetadata>>,
) -> Result<Spec, String> {
    let mut public_names = BTreeMap::new();
    let mut as_written = false;
    // Messages are written in terms of the variables the parser sees; show map cells and action
    // instances by their public names (`m[alice]`, `lock(alice)`), like `parse_resolved` — except an
    // internal name written in the spec, which is reported as written.
    parse_resolved_inner(resolved_lines, &mut public_names, clause_limit, &mut as_written, metadata).map_err(|e| {
        if as_written {
            e
        } else {
            publicize_text(&e, &public_names)
        }
    })
}

fn parse_resolved_inner(
    resolved_lines: &[XryLine<'_>],
    public_names: &mut BTreeMap<String, String>,
    clause_limit: u64,
    as_written: &mut bool,
    mut metadata: Option<&mut Vec<ActionMetadata>>,
) -> Result<Spec, String> {
    let lines = validate_resolved_lines(resolved_lines)?;
    let mut steps: usize = 0;
    let mut steps_loc: Option<Loc<'_>> = None;
    let mut mode = Mode::Bmc;
    let mut seen_mode = false;

    let mut decls: Vec<Decl> = Vec::new();
    let mut decl_by_name: HashMap<String, usize> = HashMap::new();
    let mut num_atoms: usize = 0;
    // Indices of enum/int variables and non-bool cells, in declaration order; their exactly-one
    // constraints are built after the size estimate has accepted S and A.
    let mut one_hot_decls: Vec<usize> = Vec::new();
    let mut generated = GeneratedBudget::default();
    // Finite maps (Issue #119): declaration order, name index, and `= <default>` texts.
    let mut maps: Vec<MapInfo> = Vec::new();
    let mut map_by_name: HashMap<String, usize> = HashMap::new();
    let mut map_defaults: Vec<(usize, String, String, Loc<'_>)> = Vec::new();
    // var / enum / int / map / set declarations, in order (internal cell names).
    let mut decl_count: usize = 0;
    // action name -> [(parameter, map name), ...] for indexed actions `action a(k in m, ...): ...`
    let mut action_params: HashMap<String, Vec<(String, String)>> = HashMap::new();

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

    for (xl, raw_line) in resolved_lines.iter().zip(lines.iter()) {
        let loc = Loc {
            file: xl.file,
            line_no: xl.line_no,
        };
        let line = strip_inline_comment(raw_line).trim();
        if line.is_empty() {
            continue;
        }
        if let Some(internal) = find_internal_name(line) {
            *as_written = true;
            return Err(spec_err(
                format!(
                    "{} is an internal name and cannot be written in a spec; write a map cell as `m[key]`",
                    py_repr(internal)
                ),
                Some(loc),
            ));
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
            let name = check_decl_name(rest, line, &decl_by_name, &map_by_name, loc)?;
            let di = decls.len();
            decl_by_name.insert(name.clone(), di);
            decls.push(Decl {
                name,
                kind: DeclKind::Bool,
                values: Vec::new(),
                atom_slots: vec![num_atoms],
            });
            num_atoms += 1;
            decl_count += 1;
        } else if line.starts_with("map ") || line.starts_with("set ") || line.starts_with("rel ") {
            let kw = &line[..3];
            let (mi, default) =
                parse_map_decl(line, kw, decl_count, &mut generated, &decl_by_name, &map_by_name, loc)?;
            decl_count += 1;
            let arity = mi.arity();
            let mut idx = vec![0usize; arity];
            for cell in &mi.cells {
                let n_slots = if mi.value_kind == DeclKind::Bool { 1 } else { mi.values.len() };
                let d = Decl {
                    name: cell.clone(),
                    kind: mi.value_kind,
                    values: mi.values.clone(),
                    atom_slots: (num_atoms..num_atoms + n_slots).collect(),
                };
                num_atoms += n_slots;
                public_names.insert(cell.clone(), mi.public_tuple(&idx));
                if d.kind != DeclKind::Bool {
                    one_hot_decls.push(decls.len());
                }
                decl_by_name.insert(cell.clone(), decls.len());
                decls.push(d);
                let mut pos = arity;
                while pos > 0 {
                    pos -= 1;
                    idx[pos] += 1;
                    if idx[pos] < mi.key_domains[pos].len() {
                        break;
                    }
                    idx[pos] = 0;
                }
            }
            if let Some(default) = default {
                map_defaults.push((maps.len(), default, line.to_string(), loc));
            }
            map_by_name.insert(mi.name.clone(), maps.len());
            maps.push(mi);
        } else if let Some(rest) = line.strip_prefix("enum ") {
            let Some((lhs, rhs)) = rest.split_once('=') else {
                return Err(spec_err(
                    format!("`enum` needs the form `enum <name> = v1 | v2 ...`: {}", py_repr(line)),
                    Some(loc),
                ));
            };
            let name = check_decl_name(lhs, line, &decl_by_name, &map_by_name, loc)?;
            let vals: Vec<String> = rhs.split('|').map(|v| v.trim().to_string()).collect();
            check_width(&name, Some(vals.len() as u128), line, loc)?;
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
            generated.add(exclusivity_cost(d.values.len()), loc)?;
            one_hot_decls.push(decls.len());
            let di = decls.len();
            decl_by_name.insert(name, di);
            decls.push(d);
            decl_count += 1;
        } else if let Some(rest) = line.strip_prefix("int ") {
            // `bmc_compiler._INT_DECL_RE` with Python integers (Issue #127, Issue #134).
            let form_err = || {
                spec_err(
                    format!("`int` needs the form `int <name> lo..hi` with lo <= hi: {}", py_repr(line)),
                    Some(loc),
                )
            };
            let Some((raw_name, lo, hi, lo_digits, hi_digits)) =
                crate::py_text::int_decl_parts_with_digits(rest.trim())
            else {
                return Err(form_err());
            };
            if lo_digits > MAX_INT_DECL_DIGITS || hi_digits > MAX_INT_DECL_DIGITS {
                let over = lo_digits.max(hi_digits);
                return Err(spec_err(
                    format!(
                        "`int` endpoint exceeds the {MAX_INT_DECL_DIGITS}-digit limit ({over} digits): {}",
                        py_repr(&truncate_for_err(line))
                    ),
                    Some(loc),
                ));
            }
            if lo.gt(&hi) {
                return Err(form_err());
            }
            let name = check_decl_name(raw_name, line, &decl_by_name, &map_by_name, loc)?;
            check_width(&name, crate::py_text::PyInt::width(&lo, &hi), line, loc)?;
            let (Some(lo), Some(hi)) = (lo.to_i64(), hi.to_i64()) else {
                let bad = if lo.to_i64().is_none() { &lo } else { &hi };
                return Err(spec_err(
                    format!(
                        "int range endpoint {} does not fit in a signed 64-bit integer: {}",
                        truncate_for_err(&bad.to_decimal_string()),
                        py_repr(&truncate_for_err(line))
                    ),
                    Some(loc),
                ));
            };
            let width_i = (hi as i128) - (lo as i128) + 1;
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
            generated.add(exclusivity_cost(d.values.len()), loc)?;
            one_hot_decls.push(decls.len());
            let di = decls.len();
            decl_by_name.insert(name, di);
            decls.push(d);
            decl_count += 1;
        } else if let Some(rest) = line.strip_prefix("action ") {
            let body = rest.trim();
            let Some((aname_raw, rhs)) = body.split_once(':') else {
                return Err(spec_err(
                    "`action` needs the form `action <name>: <guard> => <effect>`",
                    Some(loc),
                ));
            };
            let mut aname = aname_raw.trim();
            if let Some((iname, inner)) = split_indexed_action(aname) {
                let raw_params: Vec<&str> = inner.split(',').map(str::trim).collect();
                if raw_params.is_empty() {
                    return Err(spec_err(
                        format!("Indexed action parameter must have the form `k in m`: {}", py_repr(line)),
                        Some(loc),
                    ));
                }
                let mut parsed_params: Vec<(String, String)> = Vec::with_capacity(raw_params.len());
                for p in raw_params {
                    let Some((param, mname)) = split_action_param(p) else {
                        return Err(spec_err(
                            format!("Indexed action parameter must have the form `k in m`: {}", py_repr(line)),
                            Some(loc),
                        ));
                    };
                    if parsed_params.iter().any(|(prev, _)| prev == param) {
                        return Err(spec_err(
                            format!(
                                "Duplicate parameter {} in indexed action {}: {}",
                                py_repr(param),
                                py_repr(iname),
                                py_repr(line)
                            ),
                            Some(loc),
                        ));
                    }
                    parsed_params.push((param.to_string(), mname.to_string()));
                }
                aname = iname;
                if action_params.contains_key(aname) || actions_raw.iter().any(|a| a.name == aname) {
                    return Err(spec_err(
                        format!("Action {} is already declared", py_repr(aname)),
                        Some(loc),
                    ));
                }
                action_params.insert(aname.to_string(), parsed_params);
            }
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
        if decl_by_name.contains_key(&ar.name) || map_by_name.contains_key(&ar.name) {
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
    if !action_params.is_empty() {
        let enum_values: HashSet<&str> = decls
            .iter()
            .filter(|d| d.kind == DeclKind::Enum)
            .flat_map(|d| d.values.iter())
            .filter_map(|v| match v {
                Val::Enum(s) => Some(s.as_str()),
                _ => None,
            })
            .collect();
        for ar in &actions_raw {
            let Some(params) = action_params.get(&ar.name) else {
                continue;
            };
            let mut decl_instances: u128 = 1;
            for (param, mname) in params {
                let Some(&mi_idx) = map_by_name.get(mname) else {
                    return Err(spec_err(
                        format!(
                            "Indexed action {} ranges over {}, which is not a declared map or set",
                            py_repr(&ar.name),
                            py_repr(mname)
                        ),
                        Some(ar.loc),
                    ));
                };
                let mi = &maps[mi_idx];
                if mi.arity() != 1 {
                    return Err(spec_err(
                        format!(
                            "Indexed action {} parameter {} ranges over multi-argument map {} ({} key domains); range over a 1-key map or set",
                            py_repr(&ar.name),
                            py_repr(param),
                            py_repr(mname),
                            mi.arity()
                        ),
                        Some(ar.loc),
                    ));
                }
                let clash = if is_reserved(param) {
                    Some("a reserved word".to_string())
                } else if decl_by_name.contains_key(param) || map_by_name.contains_key(param) {
                    Some("a declared variable or map".to_string())
                } else if seen_actions.contains(param) {
                    Some("an action name".to_string())
                } else if !mi.axis_int_keys(0)
                    && mi.single_keys().iter().any(|k| matches!(k, MapKey::Label(l) if l == param))
                {
                    Some(format!("a key of map {}", py_repr(mname)))
                } else if enum_values.contains(param.as_str()) {
                    Some("an enum value".to_string())
                } else {
                    None
                };
                if let Some(clash) = clash {
                    return Err(spec_err(
                        format!(
                            "Parameter {} of action {} is {clash}; choose another name",
                            py_repr(param),
                            py_repr(&ar.name)
                        ),
                        Some(ar.loc),
                    ));
                }
                decl_instances = decl_instances.saturating_mul(mi.single_keys().len() as u128);
            }
            if decl_instances > MAX_DOMAIN_VALUES as u128 {
                return Err(spec_err(
                    format!(
                        "Indexed action {} expands to {decl_instances} instances; at most {MAX_DOMAIN_VALUES} are allowed per declaration",
                        py_repr(&ar.name)
                    ),
                    Some(ar.loc),
                ));
            }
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

    // Size estimate for specs with maps (design §6), counted while the spec is expanded, so that an
    // oversized spec stops before its constraints and action instances are built.
    let mut budget = (!maps.is_empty()).then(|| ClauseBudget {
        limit: clause_limit,
        c: [0; 4],
    });
    if let Some(b) = budget.as_mut() {
        let n_instances: u64 = actions_raw
            .iter()
            .map(|ar| {
                action_params.get(&ar.name).map_or(1u64, |params| {
                    params.iter().fold(1u64, |acc, (_, m)| {
                        acc.saturating_mul(maps[map_by_name[m]].single_keys().len() as u64)
                    })
                })
            })
            .fold(0u64, |a, c| a.saturating_add(c));
        b.add(BUDGET_S, generated.clauses)?;
        b.add(BUDGET_A, action_exclusivity_cost(n_instances))?;
    }
    let one_hot: Vec<BoolAst> = one_hot_decls.iter().flat_map(|&di| exactly_one(&decls[di])).collect();

    // Every expression of the spec is built within one node budget (Issue #136).
    let node_budget = NodeBudget::new();
    let properties = PropertyBudget::new((steps as u64).saturating_add(1), MAX_SPEC_PROPERTY_CLAUSES);
    let scope = Scope {
        decls: &decls,
        decl_by_name: &decl_by_name,
        maps: Maps {
            list: &maps,
            by_name: &map_by_name,
        },
        bindings: &[],
        nodes: &node_budget,
        properties: &properties,
    };
    let mut inits = Vec::with_capacity(init_raw.len());
    for (loc, e) in &init_raw {
        inits.push(Deferred::Raw(parse_property(e, scope, false, "init", *loc)?));
    }
    let mut init_origins: Vec<Option<InitOrigin>> = vec![None; inits.len()];
    for (mi_idx, default, dline, loc) in &map_defaults {
        let mi = &maps[*mi_idx];
        properties.charge(mi.cells.len() as u64, "init", *loc)?;
        let cell_inits = map_default_inits(mi, default, dline, &decls, &decl_by_name, *loc)?;
        init_origins.extend(cell_inits.iter().map(|_| {
            Some(InitOrigin {
                map: mi.name.clone(),
                line_no: mi.line_no,
                file: mi.file.clone(),
            })
        }));
        inits.extend(cell_inits.into_iter().map(Deferred::Ast));
    }
    let mut rules = one_hot;
    // The estimate adds every `trans`, then every rule. Each is estimated as soon
    // as it is parsed, so the first one over the limit stops the parse: a rule's estimate is kept until
    // the `trans` lines are added, but the rules already parsed are checked against the room left.
    let mut user_rules = Vec::with_capacity(rules_raw.len());
    let mut rule_costs = Vec::with_capacity(rules_raw.len());
    for (loc, kw, e) in &rules_raw {
        let raw = parse_deferred(e, scope, false, kw, *loc)?;
        if let Some(b) = &budget {
            rule_costs.push(b.check_pending(&rule_costs, &raw)?);
        }
        user_rules.push(raw);
    }
    let mut trans_rawbool = Vec::with_capacity(trans_raw.len());
    for (loc, e) in &trans_raw {
        let raw = parse_deferred(e, scope, true, "trans", *loc)?;
        if let Some(b) = budget.as_mut() {
            b.add_raw(&raw)?;
        }
        trans_rawbool.push(raw);
    }
    if let Some(b) = budget.as_mut() {
        for &cost in &rule_costs {
            // `add_raw` of the rule now: `raw_cost` is the exact cost, or room + 1 once over the room.
            let room = b.limit - b.total();
            b.add(BUDGET_B, cost.min(room.saturating_add(1)))?;
        }
    }
    rules.extend(user_rules.into_iter().map(raw_to_bool_ast));
    let transitions: Vec<BoolAst> = trans_rawbool.into_iter().map(raw_to_bool_ast).collect();
    let mut forbids = Vec::with_capacity(safety_raw.len());
    for (loc, kw, e) in &safety_raw {
        let raw = parse_property(e, scope, false, kw, *loc)?;
        forbids.push(if *kw == "forbid" { Deferred::Raw(raw) } else { Deferred::Neg(raw) });
    }
    let mut eventuallies = Vec::with_capacity(ev_raw.len());
    for (loc, e) in &ev_raw {
        eventuallies.push(Deferred::Raw(parse_property(e, scope, false, "eventually", *loc)?));
    }
    let mut always_eventuallies = Vec::with_capacity(ae_raw.len());
    for (loc, e) in &ae_raw {
        let raw = parse_property(e, scope, false, "always_eventually", *loc)?;
        let Some((lhs, rhs)) = split_imp(raw) else {
            return Err(spec_err(
                format!("`always_eventually` needs the form `<trig> -> <goal>`: {}", py_repr(e)),
                Some(*loc),
            ));
        };
        always_eventuallies.push((Deferred::Raw(lhs), Deferred::Raw(rhs)));
    }

    // Actions: an indexed action `a(k1 in m1, ...)` becomes one instance per key tuple, named
    // `@a<action index>.<j0>[.<j1>...]` (public name `a(<k0>[,<k1>...])`); its guard and effect
    // are parsed with all parameters bound to those keys.
    struct Instance<'r> {
        name: String,
        shown: String,
        raw: &'r ActionRaw<'r>,
        bindings: Vec<(&'r str, usize, usize)>,
    }
    let mut instances: Vec<Instance<'_>> = Vec::new();
    let mut action_origins: BTreeMap<String, ActionOrigin> = BTreeMap::new();
    let mut template_a_index: HashMap<String, usize> = HashMap::new();
    let mut template_instances: HashMap<String, Vec<usize>> = HashMap::new();
    for (a_index, ar) in actions_raw.iter().enumerate() {
        let Some(params) = action_params.get(&ar.name) else {
            instances.push(Instance {
                name: ar.name.clone(),
                shown: ar.name.clone(),
                raw: ar,
                bindings: Vec::new(),
            });
            continue;
        };
        template_a_index.insert(ar.name.clone(), a_index);
        let mi_indices: Vec<usize> = params.iter().map(|(_, m)| map_by_name[m]).collect();
        let arity = params.len();
        let mut idx = vec![0usize; arity];
        let mut inst_ids = Vec::new();
        loop {
            let mut iname = format!("@a{a_index}");
            let mut shown = format!("{}(", ar.name);
            let mut keys = Vec::with_capacity(arity);
            let mut bindings = Vec::with_capacity(arity);
            for (p, (&mi_idx, &j)) in mi_indices.iter().zip(&idx).enumerate() {
                use std::fmt::Write as _;
                let _ = write!(iname, ".{j}");
                let key = &maps[mi_idx].single_keys()[j];
                if p > 0 {
                    shown.push(',');
                }
                let _ = write!(shown, "{key}");
                keys.push(key.clone());
                bindings.push((params[p].0.as_str(), mi_idx, j));
            }
            shown.push(')');
            public_names.insert(iname.clone(), shown.clone());
            action_origins.insert(
                iname.clone(),
                ActionOrigin {
                    template: ar.name.clone(),
                    keys,
                    line_no: ar.loc.line_no,
                    file: ar.loc.file.map(str::to_string),
                },
            );
            inst_ids.push(instances.len());
            instances.push(Instance {
                name: iname,
                shown,
                raw: ar,
                bindings,
            });
            let mut pos = arity;
            while pos > 0 {
                pos -= 1;
                idx[pos] += 1;
                if idx[pos] < maps[mi_indices[pos]].single_keys().len() {
                    break;
                }
                idx[pos] = 0;
                if pos == 0 {
                    pos = usize::MAX;
                    break;
                }
            }
            if pos == usize::MAX {
                break;
            }
        }
        template_instances.insert(ar.name.clone(), inst_ids);
    }
    if instances.len() - (actions_raw.len() - action_params.len()) > MAX_ACTION_INSTANCES {
        return Err(spec_err(
            format!("indexed actions expand to more than {MAX_ACTION_INSTANCES} instances in total"),
            None,
        ));
    }

    let all_frame: u64 = decls.iter().map(frame_cost).sum();
    let mut parsed: Vec<(BoolAst, BoolAst, HashSet<String>)> = Vec::with_capacity(instances.len());
    for inst in &instances {
        let ar = inst.raw;
        let resolved_bindings: Vec<(&str, &MapInfo, usize)> = inst
            .bindings
            .iter()
            .map(|&(p, mi, j)| (p, &maps[mi], j))
            .collect();
        let inst_scope = Scope {
            bindings: &resolved_bindings,
            ..scope
        };
        let g_ctx = format!("action {} guard", inst.shown);
        let e_ctx = format!("action {} effect", inst.shown);
        let (guard, _) = parse_raw_with_next(&ar.guard_str, inst_scope, false, &g_ctx, ar.loc, false)?;
        let (effect, modified) =
            parse_raw_with_next(&ar.effect_str, inst_scope, true, &e_ctx, ar.loc, true)?;
        let kept: u64 = modified.iter().map(|v| frame_cost(&decls[decl_by_name[v]])).sum();
        if let Some(b) = budget.as_mut() {
            b.add(BUDGET_F, all_frame - kept)?;
            b.add_raw(&guard)?;
            b.add_raw(&effect)?;
        } else {
            generated.add(all_frame - kept, ar.loc)?;
        }
        parsed.push((raw_to_bool_ast(guard), raw_to_bool_ast(effect), modified));
    }

    #[cfg(test)]
    if let Some(b) = &budget {
        LAST_ESTIMATE.with(|l| l.set(Some(b.c)));
    }

    let all_decl_names: Vec<String> = decls.iter().map(|d| d.name.clone()).collect();
    let mut actions = Vec::with_capacity(instances.len());
    let mut act_idx_by_name: HashMap<String, usize> = HashMap::with_capacity(instances.len());
    for (ai, (inst, (guard, mut effect, modified))) in instances.iter().zip(parsed).enumerate() {
        let frame_vars: Vec<String> = all_decl_names
            .iter()
            .filter(|v| !modified.contains(*v))
            .cloned()
            .collect();
        if !frame_vars.is_empty() {
            let frame_ast = make_unchanged_bool_ast(&frame_vars, &decls, &decl_by_name);
            effect = BoolAst::And(vec![effect, frame_ast]);
        }
        if let Some(out) = &mut metadata {
            out.push(ActionMetadata {
                frame: frame_vars,
                line_no: inst.raw.loc.line_no,
                file: inst.raw.loc.file.map(str::to_owned),
                parameters: inst.bindings.iter().map(|(name, _, _)| (*name).to_owned()).collect(),
            });
        }
        act_idx_by_name.insert(inst.name.clone(), ai);
        actions.push(ActionSpec {
            name: inst.name.clone(),
            guard,
            effect,
        });
    }

    let mut justices: Vec<Deferred> = Vec::new();
    let mut compassions: Vec<(Deferred, Deferred)> = Vec::new();

    // Indexed-action fairness (Issue #119 Phase 1d, design §3.6): explicit 3 forms
    // `a(k1, ...)` (single instance), `some a` (family OR), `each a` (per-instance).
    // Bare indexed action name `fair a` stays a SPEC ERROR (never implicitly expanded).
    enum FairTarget {
        Instance(usize),
        SomeOf(Vec<usize>),
        EachOf(Vec<usize>),
    }
    let resolve_indexed_fairness = |kw: &str, arg: &str, loc: Loc<'_>| -> Result<Option<FairTarget>, String> {
        let head = arg.split('(').next().unwrap_or("").trim();
        // `fair exists(j in m: ...)` is a quantifier (the expression parser's contextual rule), even
        // next to an indexed action named `exists`.
        if quant_kw(head).is_some()
            && tokenize_expr(arg, loc).is_ok_and(|t| !t.is_empty() && quant_span_end(&t, 0).is_some())
        {
            return Ok(None);
        }
        // `some <action>` / `each <action>`
        let words: Vec<&str> = arg.split_whitespace().collect();
        if words.len() == 2 && matches!(words[0], "some" | "each") && is_name(words[1]) {
            let (quant, target) = (words[0], words[1]);
            if let Some(ids) = template_instances.get(target) {
                return Ok(Some(if quant == "some" {
                    FairTarget::SomeOf(ids.clone())
                } else {
                    FairTarget::EachOf(ids.clone())
                }));
            }
            if act_idx_by_name.contains_key(target) {
                return Err(spec_err(
                    format!(
                        "`{kw} {quant}` requires an indexed action; {} is not an indexed action",
                        py_repr(target)
                    ),
                    Some(loc),
                ));
            }
            return Err(spec_err(
                format!("Unknown indexed action {} in `{kw} {quant}`", py_repr(target)),
                Some(loc),
            ));
        }
        // Bare indexed action name: rejected (must choose `a(k)`, `some a`, or `each a`).
        if is_name(arg) && action_params.contains_key(arg) {
            return Err(spec_err(
                format!(
                    "`{kw}` on indexed action {} must be explicit: write `{kw} {arg}(<key>)`, `{kw} some {arg}`, or `{kw} each {arg}`",
                    py_repr(arg)
                ),
                Some(loc),
            ));
        }
        // Specific instance `a(k1, ...)`
        if let Some((iname, inner)) = split_indexed_action(arg) {
            if let Some(params) = action_params.get(iname) {
                let raw_keys: Vec<&str> = if inner.trim().is_empty() {
                    Vec::new()
                } else {
                    inner.split(',').map(crate::py_text::py_strip).collect()
                };
                if raw_keys.len() != params.len() {
                    return Err(spec_err(
                        format!(
                            "Indexed action {} expects {} key(s), got {} in {}",
                            py_repr(iname),
                            params.len(),
                            raw_keys.len(),
                            py_repr(arg)
                        ),
                        Some(loc),
                    ));
                }
                let a_index = template_a_index[iname];
                let mut internal = format!("@a{a_index}");
                for (raw_k, (_, mname)) in raw_keys.iter().zip(params) {
                    if raw_k.is_empty() || !is_map_key_token(raw_k) {
                        return Err(spec_err(
                            format!("Invalid key {} in {}", py_repr(raw_k), py_repr(arg)),
                            Some(loc),
                        ));
                    }
                    let mi = &maps[map_by_name[mname]];
                    let j = resolve_axis_key(mi, 0, raw_k, &[], None, arg, loc, "Parameter")?;
                    use std::fmt::Write as _;
                    let _ = write!(internal, ".{j}");
                }
                let ai = act_idx_by_name[&internal];
                return Ok(Some(FairTarget::Instance(ai)));
            }
            if act_idx_by_name.contains_key(iname) {
                return Err(spec_err(
                    format!("Action {} is not an indexed action; write `{kw} {iname}`", py_repr(iname)),
                    Some(loc),
                ));
            }
        }
        Ok(None)
    };

    let push_fair_instance = |ai: usize,
                              loc: Loc<'_>,
                              actions: &[ActionSpec],
                              justices: &mut Vec<Deferred>|
     -> Result<(), String> {
        properties.charge(1, "fair", loc)?;
        node_budget.charge(1, "fair", loc)?;
        justices.push(Deferred::Ast(BoolAst::ActionTaken {
            positive: true,
            name: actions[ai].name.clone(),
            act_idx: ai,
        }));
        Ok(())
    };
    let push_wf_instance = |ai: usize,
                            loc: Loc<'_>,
                            actions: &[ActionSpec],
                            justices: &mut Vec<Deferred>|
     -> Result<(), String> {
        let guard_nodes = ast_nodes(&actions[ai].guard);
        node_budget.charge(guard_nodes + neg_ast_adds(&actions[ai].guard) + 2, "weak_fair", loc)?;
        properties.charge(ast_cost(&actions[ai].guard, properties.limit).saturating_add(2), "weak_fair", loc)?;
        let guard = actions[ai].guard.clone();
        justices.push(Deferred::Ast(BoolAst::Or(vec![
            neg_bool_ast(guard),
            BoolAst::ActionTaken {
                positive: true,
                name: actions[ai].name.clone(),
                act_idx: ai,
            },
        ])));
        Ok(())
    };
    let push_sf_instance = |ai: usize,
                            loc: Loc<'_>,
                            actions: &[ActionSpec],
                            compassions: &mut Vec<(Deferred, Deferred)>|
     -> Result<(), String> {
        node_budget.charge(ast_nodes(&actions[ai].guard) + 1, "strong_fair", loc)?;
        properties.charge(ast_cost(&actions[ai].guard, properties.limit).saturating_add(1), "strong_fair", loc)?;
        let guard = actions[ai].guard.clone();
        compassions.push((
            Deferred::Ast(guard),
            Deferred::Ast(BoolAst::ActionTaken {
                positive: true,
                name: actions[ai].name.clone(),
                act_idx: ai,
            }),
        ));
        Ok(())
    };

    for (loc, arg) in &fair_raw {
        if let Some(target) = resolve_indexed_fairness("fair", arg, *loc)? {
            match target {
                FairTarget::Instance(ai) => push_fair_instance(ai, *loc, &actions, &mut justices)?,
                FairTarget::EachOf(ids) => {
                    for ai in ids {
                        push_fair_instance(ai, *loc, &actions, &mut justices)?;
                    }
                }
                FairTarget::SomeOf(ids) => {
                    let n = ids.len() as u64;
                    let cost = n.saturating_add(u64::from(ids.len() > 1));
                    properties.charge(cost, "fair", *loc)?;
                    node_budget.charge(cost, "fair", *loc)?;
                    let takens: Vec<BoolAst> = ids
                        .into_iter()
                        .map(|ai| BoolAst::ActionTaken {
                            positive: true,
                            name: actions[ai].name.clone(),
                            act_idx: ai,
                        })
                        .collect();
                    let ast = if takens.len() == 1 {
                        takens.into_iter().next().unwrap()
                    } else {
                        BoolAst::Or(takens)
                    };
                    justices.push(Deferred::Ast(ast));
                }
            }
            continue;
        }
        if is_name(arg) {
            if let Some(&ai) = act_idx_by_name.get(arg) {
                push_fair_instance(ai, *loc, &actions, &mut justices)?;
                continue;
            }
        }
        justices.push(Deferred::Raw(parse_property(arg, scope, true, "fair", *loc)?));
    }

    for (loc, arg) in &wf_raw {
        if let Some(target) = resolve_indexed_fairness("weak_fair", arg, *loc)? {
            match target {
                FairTarget::Instance(ai) => push_wf_instance(ai, *loc, &actions, &mut justices)?,
                FairTarget::EachOf(ids) => {
                    for ai in ids {
                        push_wf_instance(ai, *loc, &actions, &mut justices)?;
                    }
                }
                FairTarget::SomeOf(ids) => {
                    let n = ids.len() as u64;
                    let g_nodes: u64 = ids.iter().map(|&ai| ast_nodes(&actions[ai].guard)).fold(0u64, u64::saturating_add);
                    let g_cost: u64 = ids
                        .iter()
                        .map(|&ai| ast_cost(&actions[ai].guard, properties.limit))
                        .fold(0u64, u64::saturating_add);
                    let or_g_nodes = g_nodes.saturating_add(u64::from(ids.len() > 1));
                    let or_t_nodes = n.saturating_add(u64::from(ids.len() > 1));
                    // neg(Or(guards)) + Or(takens) + outer Or
                    node_budget.charge(or_g_nodes.saturating_add(or_t_nodes).saturating_add(2), "weak_fair", *loc)?;
                    properties.charge(
                        g_cost
                            .saturating_add(u64::from(ids.len() > 1))
                            .saturating_add(or_t_nodes)
                            .saturating_add(1),
                        "weak_fair",
                        *loc,
                    )?;
                    let guards: Vec<BoolAst> = ids.iter().map(|&ai| actions[ai].guard.clone()).collect();
                    let takens: Vec<BoolAst> = ids
                        .into_iter()
                        .map(|ai| BoolAst::ActionTaken {
                            positive: true,
                            name: actions[ai].name.clone(),
                            act_idx: ai,
                        })
                        .collect();
                    let enabled = if guards.len() == 1 {
                        guards.into_iter().next().unwrap()
                    } else {
                        BoolAst::Or(guards)
                    };
                    let taken = if takens.len() == 1 {
                        takens.into_iter().next().unwrap()
                    } else {
                        BoolAst::Or(takens)
                    };
                    justices.push(Deferred::Ast(BoolAst::Or(vec![neg_bool_ast(enabled), taken])));
                }
            }
            continue;
        }
        if is_name(arg) && !is_reserved(arg) {
            if let Some(&ai) = act_idx_by_name.get(arg) {
                push_wf_instance(ai, *loc, &actions, &mut justices)?;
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
        let raw = parse_property(arg, scope, true, "weak_fair", *loc)?;
        let Some((lhs, rhs)) = split_imp(raw) else {
            return Err(spec_err(
                "`weak_fair` needs an action name or `<enabled> -> <taken>`",
                Some(*loc),
            ));
        };
        // The implication was charged and becomes the `Or`; the negation of `<enabled>` may add a `Not`.
        node_budget.charge(neg_adds(&lhs), "weak_fair", *loc)?;
        justices.push(Deferred::OrNeg(lhs, rhs));
    }

    for (loc, arg) in &sf_raw {
        if let Some(target) = resolve_indexed_fairness("strong_fair", arg, *loc)? {
            match target {
                FairTarget::Instance(ai) => push_sf_instance(ai, *loc, &actions, &mut compassions)?,
                FairTarget::EachOf(ids) => {
                    for ai in ids {
                        push_sf_instance(ai, *loc, &actions, &mut compassions)?;
                    }
                }
                FairTarget::SomeOf(ids) => {
                    let n = ids.len() as u64;
                    let g_nodes: u64 = ids.iter().map(|&ai| ast_nodes(&actions[ai].guard)).fold(0u64, u64::saturating_add);
                    let g_cost: u64 = ids
                        .iter()
                        .map(|&ai| ast_cost(&actions[ai].guard, properties.limit))
                        .fold(0u64, u64::saturating_add);
                    let or_g_nodes = g_nodes.saturating_add(u64::from(ids.len() > 1));
                    let or_t_nodes = n.saturating_add(u64::from(ids.len() > 1));
                    node_budget.charge(or_g_nodes.saturating_add(or_t_nodes), "strong_fair", *loc)?;
                    properties.charge(
                        g_cost.saturating_add(u64::from(ids.len() > 1)).saturating_add(or_t_nodes),
                        "strong_fair",
                        *loc,
                    )?;
                    let guards: Vec<BoolAst> = ids.iter().map(|&ai| actions[ai].guard.clone()).collect();
                    let takens: Vec<BoolAst> = ids
                        .into_iter()
                        .map(|ai| BoolAst::ActionTaken {
                            positive: true,
                            name: actions[ai].name.clone(),
                            act_idx: ai,
                        })
                        .collect();
                    let enabled = if guards.len() == 1 {
                        guards.into_iter().next().unwrap()
                    } else {
                        BoolAst::Or(guards)
                    };
                    let taken = if takens.len() == 1 {
                        takens.into_iter().next().unwrap()
                    } else {
                        BoolAst::Or(takens)
                    };
                    compassions.push((Deferred::Ast(enabled), Deferred::Ast(taken)));
                }
            }
            continue;
        }
        if is_name(arg) && !is_reserved(arg) {
            if let Some(&ai) = act_idx_by_name.get(arg) {
                push_sf_instance(ai, *loc, &actions, &mut compassions)?;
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
        let raw = parse_property(arg, scope, true, "strong_fair", *loc)?;
        let Some((lhs, rhs)) = split_imp(raw) else {
            return Err(spec_err(
                "`strong_fair` needs an action name or `<enabled> -> <taken>`",
                Some(*loc),
            ));
        };
        compassions.push((Deferred::Raw(lhs), Deferred::Raw(rhs)));
    }

    #[cfg(test)]
    LAST_NODES.with(|l| l.set(node_budget.used.get()));
    // Every SPEC ERROR has been checked: expand the deferred expressions (`Deferred`).
    let pairs = |v: Vec<(Deferred, Deferred)>| v.into_iter().map(|(a, b)| (a.finish(), b.finish())).collect();
    Ok(Spec {
        mode,
        steps,
        decls,
        num_atoms,
        inits: finish_all(inits),
        rules,
        transitions,
        actions,
        forbids: finish_all(forbids),
        eventuallies: finish_all(eventuallies),
        always_eventuallies: pairs(always_eventuallies),
        justices: finish_all(justices),
        compassions: pairs(compassions),
        maps,
        public_names: public_names.clone(),
        action_origins,
        init_origins,
        used_havoc_or_unchanged: node_budget.used_havoc_or_unchanged.get(),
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

    // ---- Expression nesting limit (Issue #126); mirrors tests/test_expr_depth.py.

    /// (expression, depth); `EXPR_DEPTHS` in tests/test_expr_depth.py holds the same table.
    const EXPR_DEPTHS: &[(&str, usize)] = &[
        ("x", 1),
        ("(x)", 2),
        ("x -> x -> x", 3),
        ("not not x", 3),
        ("not a and not b and not c", 2),
        ("((x -> x -> x) <-> a) <-> a", 7),
        ("n + n + 1 > 2 and m + 1 > 2", 3),
        ("((x", 3),
        ("x))", 1),
        (") (x", 2),
        ("not (not (x))", 5),
        ("a <-> (b", 3),
        ("(a) and ((b) or (c))", 3),
        ("- - n == 0", 3),
        ("unchanged(a, b) and havoc(c)", 2),
        ("m[k] -> next.m[-1] == 2", 2),
        ("x <-> y -> z or not w", 4),
        ("(n - 1) + 1 == (n)", 4),
        ("not (a -> b) or c -> d", 5),
        ("n >= -1", 1),
        ("(-1) < n and n + -1 == 0", 2),
        ("not -1 < n", 2),
        ("- - 3 == n", 2),
        ("x - 1 == n -1", 3),
        // Quantifiers (#119 Phase 1b): the header's `(` is the only level; the keyword adds none.
        ("forall(k in m: x)", 2),
        ("count(k in m: m[k] and not x) >= 1", 3),
        ("not exists(k in m: forall(j in m: x -> y))", 5),
        ("count(k in m: (x)) >= -1", 3),
        ("forall(k in m: count(j in m: m[j]) == 2) <-> x", 4),
        ("exists(k in m: not m[k]) and (forall(j in m: m[j]))", 3),
        ("forall(k in m: x", 2),
    ];

    #[test]
    fn expr_depth_matches_bmc_compiler() {
        let loc = Loc { file: None, line_no: 1 };
        for (expr, want) in EXPR_DEPTHS {
            assert_eq!(expr_depth(&tokenize_expr(expr, loc).unwrap()), *want, "{expr}");
        }
    }

    /// `depth_specs` of tests/test_expr_depth.py: (name, text, line of the deepest expression, build CNF).
    fn depth_specs(d: usize) -> Vec<(&'static str, String, usize, bool)> {
        let h = "mode bmc\nsteps 2\nvar x\nvar y\nint n 0..3\n";
        let p = d - 1;
        let q = if d % 2 == 1 { (d - 1) / 2 } else { (d - 2) / 2 };
        let inner = format!("{}true{}", "not (".repeat(q), ")".repeat(q));
        let not_parens = if d % 2 == 1 { inner } else { format!("({inner})") };
        vec![
            ("paren_forbid", format!("{h}forbid {}x and n == 3{}\n", "(".repeat(p), ")".repeat(p)), 6, true),
            ("not_init", format!("{h}init {}x\nforbid false\n", "not ".repeat(p)), 6, true),
            ("imp_trans", format!("{h}trans {}not next.x\nforbid false\n", "next.x -> ".repeat(p - 1)), 6, true),
            ("int_paren_assume", format!("{h}assume {}n{} == 0\nforbid false\n", "(".repeat(p), ")".repeat(p)), 6, true),
            ("neg_forbid", format!("{h}forbid n == {}n\n", "- ".repeat(p)), 6, true),
            ("plus_effect", format!("{h}action go: true => next.n == n{} and havoc(x)\nforbid false\n", " + 0".repeat(p)), 6, true),
            ("not_paren_guard", format!("{h}action go: {not_parens} => unchanged(x)\nforbid false\n"), 6, true),
            (
                "map_effect",
                format!(
                    "mode bmc\nsteps 2\nmap m : a | b -> bool\naction go(k in m): true => {}not next.m[k]\nforbid false\n",
                    "next.m[k] -> ".repeat(p - 1)
                ),
                4,
                true,
            ),
            (
                "havoc_iff_effect",
                format!("{h}action go: true => havoc(y) and ({})\nforbid false\n", vec!["next.x"; d - 1].join(" <-> ")),
                6,
                false,
            ),
            (
                "quant_forbid",
                format!(
                    "{h}set s : a\nset t : a | b\nforbid {}count(j in t: {}t[j] and x{}) >= 1{}\n",
                    (0..15).map(|i| format!("forall(i{i} in s: ")).collect::<String>(),
                    "(".repeat(d - 17),
                    ")".repeat(d - 17),
                    ")".repeat(15)
                ),
                8,
                true,
            ),
            (
                "quant_effect",
                format!(
                    "mode bmc\nsteps 2\nset m : a | b\naction go(k in m): true => next.m[k] and {}{}m[j2]{}{}\nforbid false\n",
                    (0..3).map(|i| format!("exists(j{i} in m: ")).collect::<String>(),
                    "(".repeat(d - 4),
                    ")".repeat(d - 4),
                    ")".repeat(3)
                ),
                4,
                true,
            ),
        ]
    }

    fn depth_message(depth: usize) -> String {
        xiryu_decl_ir::depth::nesting_message(depth)
    }

    #[test]
    fn expr_depth_limit_both_sides_and_issue_inputs() {
        for (name, text, line, _) in depth_specs(MAX_EXPR_DEPTH + 1) {
            assert_eq!(err(&text), format!("line {line}: {}", depth_message(MAX_EXPR_DEPTH + 1)), "{name}");
        }
        let h = "mode bmc\nsteps 2\nvar x\nvar y\nint n 0..3\n";
        let issue = [
            (format!("{h}forbid {}\n", vec!["x"; 1050].join(" -> ")), 1050),
            (format!("{h}action go: true => havoc(y) and ({})\nforbid false\n", vec!["next.x"; 1050].join(" <-> ")), 1051),
            (format!("{h}action go: true => {}\nforbid false\n", vec!["next.x"; 100_000].join(" <-> ")), 100_000),
        ];
        for (text, depth) in issue {
            assert_eq!(err(&text), format!("line 6: {}", depth_message(depth)));
        }
    }

    #[test]
    fn expr_depth_limit_admits_parse_cnf_and_drop_on_a_small_stack() {
        // At the limit, parsing, CNF building and dropping the AST recurse at most a few hundred levels.
        // The product parses on the main thread of `xiryu` (8 MiB: the Linux and macOS default, and
        // `/STACK:8388608` in .cargo/config.toml for Windows MSVC) or on the 64 MiB command thread of
        // `xiryu-forge`. Measured for the deepest case here (`quant_forbid`): 239 KiB optimized, 1,069 KiB
        // unoptimized. This guard keeps a margin of about 2x over those measurements, far below 8 MiB,
        // so growth of the parser's frames shows up here first: 512 KiB optimized, 2 MiB unoptimized.
        let stack = if cfg!(debug_assertions) { 2 << 20 } else { 512 << 10 };
        std::thread::Builder::new()
            .stack_size(stack)
            .spawn(|| {
                for (name, text, _, cnf) in depth_specs(MAX_EXPR_DEPTH) {
                    let spec = parse_xry_spec(&text).unwrap_or_else(|e| panic!("{name}: {e}"));
                    if cnf {
                        crate::cnf::sanity_cnf(&spec).unwrap();
                        crate::cnf::build_safety(&spec, 2, true, false).unwrap();
                        crate::cnf::build_safety(&spec, 2, false, true).unwrap();
                    }
                    drop(spec);
                }
            })
            .unwrap()
            .join()
            .unwrap();
    }

    // ---- Finite maps / sets (Issue #119): mirrors tests/test_xry_maps.py; messages are the
    // original Python diagnostics.

    fn bmc(body: &str) -> String {
        format!("mode bmc\nsteps 2\n{body}")
    }

    fn err(text: &str) -> String {
        parse_xry_spec(text).expect_err(text)
    }

    fn decl_names(spec: &Spec) -> Vec<&str> {
        spec.decls.iter().map(|d| d.name.as_str()).collect()
    }

    /// Names of the variables an action's automatic frame holds (the second conjunct of its effect).
    fn frame_names(spec: &Spec, action: &str) -> Vec<String> {
        let a = spec.actions.iter().find(|a| a.name == action).unwrap();
        let BoolAst::And(items) = &a.effect else { return vec![] };
        let mut slots = Vec::new();
        fn walk(n: &BoolAst, out: &mut Vec<usize>) {
            match n {
                BoolAst::Lit { atom_idx, .. } => out.push(*atom_idx),
                BoolAst::And(v) | BoolAst::Or(v) => v.iter().for_each(|x| walk(x, out)),
                BoolAst::Imp(l, r) | BoolAst::Iff { lhs: l, rhs: r, .. } => {
                    walk(l, out);
                    walk(r, out)
                }
                BoolAst::Not(x) => walk(x, out),
                _ => {}
            }
        }
        walk(&items[1], &mut slots);
        let mut names: Vec<String> = Vec::new();
        for d in &spec.decls {
            if d.atom_slots.iter().any(|s| slots.contains(s)) {
                names.push(d.name.clone());
            }
        }
        names
    }

    fn lit_cells(spec: &Spec, ast: &BoolAst) -> Vec<String> {
        let mut out = Vec::new();
        fn walk(spec: &Spec, n: &BoolAst, out: &mut Vec<String>) {
            match n {
                BoolAst::Lit { atom_idx, .. } => {
                    let d = spec.decls.iter().find(|d| d.atom_slots.contains(atom_idx)).unwrap();
                    if !out.contains(&d.name) {
                        out.push(d.name.clone());
                    }
                }
                BoolAst::And(v) | BoolAst::Or(v) => v.iter().for_each(|x| walk(spec, x, out)),
                BoolAst::Not(x) => walk(spec, x, out),
                BoolAst::Imp(l, r) | BoolAst::Iff { lhs: l, rhs: r, .. } => {
                    walk(spec, l, out);
                    walk(spec, r, out)
                }
                _ => {}
            }
        }
        walk(spec, ast, &mut out);
        out.sort();
        out
    }

    #[test]
    fn map_cells_public_names_and_numbering() {
        let spec = parse_xry_spec(&bmc(
            "var a\nmap st : alice | bob -> idle | busy = idle\nint n 0..2\nset s : -1..1 = {0}\n\
             map bal : 007 | 7 -> -2..2\nforbid a\n",
        ))
        .unwrap();
        // Declaration numbers count every var/enum/int/map/set line, from 0.
        assert_eq!(
            decl_names(&spec),
            ["a", "@1.0", "@1.1", "n", "@3.0", "@3.1", "@3.2", "@4.0", "@4.1"]
        );
        let pubs: Vec<(&str, &str)> =
            spec.public_names.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
        assert_eq!(
            pubs,
            [
                ("@1.0", "st[alice]"),
                ("@1.1", "st[bob]"),
                ("@3.0", "s[-1]"),
                ("@3.1", "s[0]"),
                ("@3.2", "s[1]"),
                ("@4.0", "bal[007]"),
                ("@4.1", "bal[7]")
            ]
        );
        let d = |n: &str| spec.decls.iter().find(|d| d.name == n).unwrap();
        assert_eq!(d("@1.0").kind, DeclKind::Enum);
        assert_eq!(d("@1.0").values, [Val::Enum("idle".into()), Val::Enum("busy".into())]);
        assert_eq!(d("@3.0").kind, DeclKind::Bool);
        assert_eq!(d("@4.1").values, (-2..=2).map(Val::Int).collect::<Vec<_>>());
        assert_eq!(spec.maps.iter().map(|m| m.name.as_str()).collect::<Vec<_>>(), ["st", "s", "bal"]);
        assert!(spec.maps[1].is_set && !spec.maps[0].is_set);
        // Cells take consecutive atoms in declaration order: a, st[alice] x2, st[bob] x2, n x3, ...
        assert_eq!(d("@1.1").atom_slots, [3, 4]);
        assert_eq!(d("@3.0").atom_slots, [8]);
        // one-hot: st x2 (1 + 1 each), n (1 + 3), bal x2 (1 + 10 each)
        assert_eq!(spec.rules.len(), 2 * 2 + 4 + 2 * 11);
        assert_eq!(spec.public_name("@4.0"), "bal[007]");
        assert_eq!(spec.public_name("a"), "a");
    }

    #[test]
    fn map_int_keys_are_normalized_label_keys_are_literal() {
        let spec =
            parse_xry_spec(&bmc("map m : -1..8 -> bool\nmap l : 007 | 7 -> bool\nforbid m[007] and m[+7] and m[-0] and l[007]\n"))
                .unwrap();
        // m[007] and m[+7] are both key 7 (index 8 of -1..8); m[-0] is key 0; l[007] is the label `007`.
        assert_eq!(lit_cells(&spec, &spec.forbids[0]), ["@0.1", "@0.8", "@1.0"]);
        let spec2 = parse_xry_spec(&bmc("map l : 007 | 7 -> bool\nforbid l[7] and not l[007]\n")).unwrap();
        assert_eq!(lit_cells(&spec2, &spec2.forbids[0]), ["@0.0", "@0.1"]);
    }

    #[test]
    fn map_key_range_boundaries() {
        for (rng, n) in [
            ("9223372036854775807..9223372036854775807", 1usize),
            ("-9223372036854775808..-9223372036854775808", 1),
            ("-512..511", 1024),
            ("9223372036854774784..9223372036854775807", 1024),
            ("-3..-1", 3),
            ("-0..00", 1),
        ] {
            let spec = parse_xry_spec(&bmc(&format!("map m : {rng} -> bool\nforbid false\n"))).unwrap();
            assert_eq!(spec.maps[0].single_keys().len(), n, "{rng}");
            assert_eq!(spec.decls.len(), n, "{rng}");
        }
        let last = parse_xry_spec(&bmc(
            "map m : 9223372036854774784..9223372036854775807 -> bool\nforbid m[9223372036854775807] and m[9223372036854774784]\n",
        ))
        .unwrap();
        assert_eq!(lit_cells(&last, &last.forbids[0]), ["@0.0", "@0.1023"]);
        assert_eq!(last.public_name("@0.1023"), "m[9223372036854775807]");
        for (rng, msg) in [
            ("-512..512", "line 3: key range '-512..512' has 1025 values; at most 1024 are allowed: 'map m : -512..512 -> bool'"),
            ("3..1", "line 3: key range '3..1' is empty (lo > hi): 'map m : 3..1 -> bool'"),
            (
                "9223372036854775807..9223372036854775808",
                "line 3: key range endpoint 9223372036854775808 does not fit in a signed 64-bit integer: \
                 'map m : 9223372036854775807..9223372036854775808 -> bool'",
            ),
            (
                "-9223372036854775809..-9223372036854775808",
                "line 3: key range endpoint -9223372036854775809 does not fit in a signed 64-bit integer: \
                 'map m : -9223372036854775809..-9223372036854775808 -> bool'",
            ),
            (
                "-00009223372036854775809..1",
                "line 3: key range endpoint -9223372036854775809 does not fit in a signed 64-bit integer: \
                 'map m : -00009223372036854775809..1 -> bool'",
            ),
            (
                "99999999999999999999999999999999999999999..1",
                "line 3: key range endpoint 99999999999999999999999999999999999999999 does not fit in a signed \
                 64-bit integer: 'map m : 99999999999999999999999999999999999999999..1 -> bool'",
            ),
            ("1..x", "line 3: Invalid key range '1..x' in 'map m : 1..x -> bool'"),
            ("0 .. 3", "line 3: Invalid key range '0 .. 3' in 'map m : 0 .. 3 -> bool'"),
            ("0 ..3", "line 3: Invalid key range '0 ..3' in 'map m : 0 ..3 -> bool'"),
            ("١..3", "line 3: Invalid key range '١..3' in 'map m : ١..3 -> bool'"),
        ] {
            assert_eq!(err(&bmc(&format!("map m : {rng} -> bool\nforbid false\n"))), msg, "{rng}");
        }
        assert_eq!(
            err(&bmc("map m : 0..1 -> 0.. 1\nforbid false\n")),
            "line 3: Invalid value range '0.. 1' in 'map m : 0..1 -> 0.. 1'"
        );
        assert_eq!(
            err(&bmc("map m : 0..1 -> -2..1022\nforbid false\n")),
            "line 3: value range '-2..1022' has 1025 values; at most 1024 are allowed: 'map m : 0..1 -> -2..1022'"
        );
    }

    #[test]
    fn map_declaration_errors() {
        let cases: &[(&str, &str)] = &[
            ("map m : a | a -> bool\n", "line 3: duplicate key 'a': 'map m : a | a -> bool'"),
            (
                "map m : a | b\n",
                "line 3: `map` needs the form `map <name> : <keys> -> <values> [= <default>]`: 'map m : a | b'",
            ),
            ("map m : a | b -> x | x\n", "line 3: duplicate value 'x': 'map m : a | b -> x | x'"),
            (
                "var m\nmap m : a -> bool\n",
                "line 4: 'm' is already declared ('map m : a -> bool'); each var/enum/int name may be declared once",
            ),
            ("map m : a -> bool\nvar m\n", "line 4: 'm' is already declared as a map or set ('var m')"),
            ("map m : a -> bool\nset m : a\n", "line 4: 'm' is already declared as a map or set ('set m : a')"),
            ("map m : a -> bool\nenum m = x\n", "line 4: 'm' is already declared as a map or set ('enum m = x')"),
            ("map m : a -> bool\nint m 0..1\n", "line 4: 'm' is already declared as a map or set ('int m 0..1')"),
            (
                "map m : a | true -> bool\n",
                "line 3: 'true' is a reserved word and cannot be a key: 'map m : a | true -> bool'",
            ),
            (
                "map m : a -> bool = maybe\n",
                "line 3: default of bool map 'm' must be `true` or `false`: 'map m : a -> bool = maybe'",
            ),
            ("map m : a -> 0..3 = 4\n", "line 3: default '4' is not a value of map 'm' (0..3): 'map m : a -> 0..3 = 4'"),
            ("map m : a -> 0..3 = +1\n", "line 3: default '+1' is not a value of map 'm' (0..3): 'map m : a -> 0..3 = +1'"),
            (
                "map m : a -> x | y = z\n",
                "line 3: default 'z' is not a value of map 'm' (x | y): 'map m : a -> x | y = z'",
            ),
            ("set s : a | b = {c}\n", "line 3: Key 'c' in 's = {c}' is not a key of map 's'"),
            ("set s : a | b = {a, a}\n", "line 3: duplicate element 'a' in `set` default: 'set s : a | b = {a, a}'"),
            ("set s : 0..2 = {+1, 01}\n", "line 3: duplicate element '01' in `set` default: 'set s : 0..2 = {+1, 01}'"),
            ("set s : a | b = {a,}\n", "line 3: Invalid element '' in `set` default: 'set s : a | b = {a,}'"),
            ("set s : 0..2 = {3}\n", "line 3: Key '3' in 's = {3}' is out of range for map 's' (0..2)"),
            ("set s : a | b = a\n", "line 3: `set` default must be a literal `{k1, k2}`: 'set s : a | b = a'"),
            (
                "map m : 0..63 -> 0..1023\n",
                "line 3: map 'm' needs 33521664 value-exclusivity clauses per step (64 keys x 1024 values); \
                 at most 523776 are allowed: 'map m : 0..63 -> 0..1023'",
            ),
            (
                "map m : a -> bool =\n",
                "line 3: `map` needs the form `map <name> : <keys> -> <values> [= <default>]`: 'map m : a -> bool ='",
            ),
            ("map 1m : a -> bool\n", "line 3: Invalid name '1m' in 'map 1m : a -> bool' (use letters, digits and _)"),
            ("map m : a | -b -> bool\n", "line 3: Invalid key '-b' in 'map m : a | -b -> bool'"),
            ("map m : a | é -> bool\n", "line 3: Invalid key 'é' in 'map m : a | é -> bool'"),
            ("map m : a -> bool\naction m: true => true\n", "line 4: Action name 'm' collides with a declared variable"),
        ];
        for (body, msg) in cases {
            assert_eq!(err(&bmc(&format!("{body}forbid false\n"))), *msg, "{body}");
        }
        // 1024 values x 1 key is exactly the per-map limit (one 1024-value enum): it passes the per-map
        // check (shown with the clause limit lifted), and since #128 the clause limit then rejects it on S.
        let one = bmc("map m : 0..0 -> 0..1023\nforbid false\n");
        assert!(parse_xry_resolved_with_limit(&lines(&one), u64::MAX / 4).is_ok());
        assert_eq!(
            err(&one),
            "the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted \
             before stopping: S=523777 value exclusivity, F=0 frames, A=0 action exclusivity, B=0 \
             guards/effects/trans/rules)"
        );
    }

    #[test]
    fn map_read_errors_show_public_names() {
        let cases: &[(&str, &str)] = &[
            ("map m : a | b -> bool\nforbid m[c]\n", "line 4: Key 'c' in 'm[c]' is not a key of map 'm'"),
            ("map m : 0..3 -> bool\nforbid m[4]\n", "line 4: Key '4' in 'm[4]' is out of range for map 'm' (0..3)"),
            ("map m : 0..3 -> bool\nforbid m[x]\n", "line 4: Key 'x' in 'm[x]' is not an integer key of map 'm'"),
            (
                "map m : a | b -> bool\nvar a\nforbid m[a]\n",
                "line 5: Ambiguous key 'a' in 'm[a]': it is a key of map 'm' and also a declared name",
            ),
            ("map m : a | b -> bool\nforbid m\n", "line 4: Map 'm' needs a key here: write `m[k]` (in 'm')"),
            ("var x\nforbid x[a]\n", "line 4: 'x' is not a map, so 'x[a]' cannot index it"),
            ("forbid y[a]\n", "line 3: Undeclared map 'y' in 'y[a]'"),
            (
                "map m : a -> bool\nforbid m[a b]\n",
                "line 4: Invalid map key in 'm[a b]': write `m[k]` (or `m[k1,k2]`) with constant keys or bound parameters",
            ),
            (
                "map m : a -> bool\nforbid m[a\n",
                "line 4: Invalid map key in 'm[a': write `m[k]` (or `m[k1,k2]`) with constant keys or bound parameters",
            ),
            (
                "map m : a -> bool\nforbid m[a][a]\n",
                "line 4: Unexpected character '[' after 'm[a]' in expression 'm[a][a]'",
            ),
            // Names are ASCII (Issue #127): `é` ends the token.
            ("map m : a -> bool\nforbid m[a]é\n", "line 4: Unexpected token starting at 'é' in 'm[a]é'"),
            ("map m : a -> bool\nforbid m [a]\n", "line 4: Unexpected token starting at '[a]' in 'm [a]'"),
            (
                "map m : a -> x | y\nforbid m[a]\n",
                "line 4: 'm[a]' is an enum/int; compare it with a value (`m[a]==v` / `m[a]!=v`) in 'm[a]'",
            ),
            (
                "map m : a -> 0..3\nforbid m[a] == 7\n",
                "line 4: Out-of-range integer comparison 'm[a]==7': '7' is not a declared value of int 'm[a]' (0..3)",
            ),
            (
                "map m : a -> x | y\nmap n : a -> x | z\nforbid m[a] == n[a]\n",
                "line 5: Cannot compare enum 'm[a]' (x | y) with enum 'n[a]' (x | z): enum value sets do not match in 'm[a]==n[a]'",
            ),
            ("map m : a -> 0..3\nvar v\nforbid v == m\n", "line 5: Map 'm' needs a key here: write `m[k]` (in 'v==m')"),
            ("map m : a -> 0..3\nforbid m + 1 > 2\n", "line 4: Map 'm' needs a key here: write `m[k]` (in 'm')"),
            (
                "map m : a -> bool\naction t: true => unchanged(next.m[a])\nforbid false\n",
                "line 4: Write variable name without `next.` inside `unchanged(...)`: 'next.m[a]'",
            ),
            ("map m : a -> bool\nforbid m.x[a]\n", "line 4: Undeclared map 'm.x' in 'm.x[a]'"),
            (
                "map s : a -> m | x\nmap m : a -> bool\nforbid s[a] == m\n",
                "line 5: Ambiguous identifier 'm' in 's[a]==m': matches both an enum value of 's[a]' and declared map 'm'",
            ),
            // An internal name written in the spec is reported as written.
            (
                "map m : a -> bool\nforbid true\nbogus @0.0 here\n",
                "line 5: '@0.0' is an internal name and cannot be written in a spec; write a map cell as `m[key]`",
            ),
        ];
        for (body, msg) in cases {
            assert_eq!(err(&bmc(body)), *msg, "{body}");
        }
        assert!(parse_xry_spec(&bmc(
            "map st : a | b -> idle | busy\nmap n : a | b -> 0..3\nenum e = idle | busy\n\
             forbid st[a] == st[b] and st[a] == e and n[a] + n[b] >= 5 and st[b] != busy\n"
        ))
        .is_ok());
    }

    #[test]
    fn map_publicize_text_matches_python_regex() {
        let names: BTreeMap<String, String> = [
            ("@0.1", "m[a]"),
            ("@a2.0", "t(x)"),
            ("@12.3", "q[7]"),
            ("@0.1.5", "perm[a,5]"),
            ("@a3.0.1", "mv(a,b)"),
        ]
        .into_iter()
        .map(|(a, b)| (a.into(), b.into()))
        .collect();
        assert_eq!(publicize_text("x @0.1 @a2.0 @12.3 @0.10 @a2 @ @0.", &names), "x m[a] t(x) q[7] @0.10 @a2 @ @0.");
        assert_eq!(publicize_text("@@0.1:@0.1.5:@a3.0.1", &names), "@m[a]:perm[a,5]:mv(a,b)");
        assert_eq!(publicize_text("@0.1.9", &names), "@0.1.9");
        // ASCII digits only (`@a?[0-9]+(\.[0-9]+)+`).
        assert_eq!(publicize_text("@12.3٣", &names), "q[7]٣");
        assert_eq!(find_internal_name("x @a.1 @a7.8.2 @1.2"), Some("@a7.8.2"));
        assert_eq!(find_internal_name("@٣.1 @1."), None);
        assert_eq!(publicize_text("@0.1", &BTreeMap::new()), "@0.1");
    }

    #[test]
    fn map_unchanged_havoc_conflict_and_frames() {
        assert_eq!(
            err(&bmc("map m : a | b -> bool\naction x: true => unchanged(m) and havoc(m[a])\nforbid false\n")),
            "line 4: Conflicting `unchanged` and `havoc` for variable 'm[a]' in `action x effect`"
        );
        let spec = parse_xry_spec(&bmc(
            "map m : a | b | c -> bool\nvar f\naction w: true => havoc(m[b]) and (next.m[a] or next.f)\n\
             action u: true => unchanged(m)\ntrans next.m[c] -> m[c]\nforbid false\n",
        ))
        .unwrap();
        // N is the union over branches: m[a] and f are free, m[b] is havoc, only m[c] is framed.
        assert_eq!(frame_names(&spec, "w"), ["@0.2"]);
        assert_eq!(frame_names(&spec, "u"), ["f"]);
        // `trans` gets no automatic frame.
        assert_eq!(lit_cells(&spec, &spec.transitions[0]), ["@0.2"]);
        // unchanged(m, m[a]) lists each cell once (the same clauses as unchanged(m)).
        let once = parse_xry_spec(&bmc("map m : a | b -> bool\naction u: true => unchanged(m, m[a], m)\nforbid false\n")).unwrap();
        let BoolAst::And(parts) = &once.actions[0].effect else { panic!() };
        assert_eq!(parts.len(), 4);
    }

    #[test]
    fn map_defaults_are_literals_with_origins() {
        let spec = parse_xry_spec(&bmc(
            "map b : x | y -> bool = true\nset s : 0..2 = {1}\nmap e : x | y -> p | q = q\ninit b[x]\nforbid false\n",
        ))
        .unwrap();
        assert_eq!(spec.inits.len(), 1 + 2 + 3 + 2);
        assert_eq!(spec.init_origins.len(), spec.inits.len());
        assert!(spec.init_origins[0].is_none());
        let lits: Vec<(bool, String)> = spec.inits[1..]
            .iter()
            .map(|n| {
                let BoolAst::Lit { positive, is_next: false, atom_idx } = n else { panic!("{n:?}") };
                let d = spec.decls.iter().find(|d| d.atom_slots.contains(atom_idx)).unwrap();
                let v = d.atom_slots.iter().position(|s| s == atom_idx).unwrap();
                let shown = match d.values.get(v) {
                    Some(Val::Enum(s)) => format!("{}={s}", d.name),
                    _ => d.name.clone(),
                };
                (*positive, shown)
            })
            .collect();
        let want: Vec<(bool, String)> = [
            (true, "@0.0"),
            (true, "@0.1"),
            // The set literal makes listed elements true and every other element false.
            (false, "@1.0"),
            (true, "@1.1"),
            (false, "@1.2"),
            (true, "@2.0=q"),
            (true, "@2.1=q"),
        ]
        .into_iter()
        .map(|(p, s)| (p, s.to_string()))
        .collect();
        assert_eq!(lits, want);
        let maps: Vec<&str> = spec.init_origins[1..].iter().map(|o| o.as_ref().unwrap().map.as_str()).collect();
        assert_eq!(maps, ["b", "b", "s", "s", "s", "e", "e"]);
        assert_eq!(spec.init_origins[3].as_ref().unwrap().line_no, 4);
    }

    #[test]
    fn map_indexed_action_instances_names_and_frames() {
        let spec = parse_xry_spec(&bmc(
            "var g\nmap m : a | b -> bool\nmap n : a | b -> 0..1\naction plain: true => next.g\n\
             action set(k in m): not m[k] => next.m[k] and next.n[k] == 1\nforbid false\n",
        ))
        .unwrap();
        assert_eq!(spec.actions.iter().map(|a| a.name.as_str()).collect::<Vec<_>>(), ["plain", "@a1.0", "@a1.1"]);
        assert_eq!(spec.public_name("@a1.0"), "set(a)");
        let o = &spec.action_origins["@a1.1"];
        assert_eq!((o.template.as_str(), o.keys.as_slice(), o.line_no), ("set", &[MapKey::Label("b".into())][..], 7));
        assert_eq!(frame_names(&spec, "@a1.0"), ["g", "@1.1", "@2.1"]);
        assert_eq!(frame_names(&spec, "@a1.1"), ["g", "@1.0", "@2.0"]);
        let ints = parse_xry_spec(&bmc("map m : -1..0 -> bool\naction t(i in m): true => next.m[i]\nforbid false\n")).unwrap();
        let shown: Vec<&str> = ints.actions.iter().map(|a| ints.public_name(&a.name)).collect();
        assert_eq!(shown, ["t(-1)", "t(0)"]);
        // A parameter may index another map with the same keys.
        let same = parse_xry_spec(&bmc("map m : a | b -> bool\nset n : a | b\naction x(k in m): true => next.n[k]\nforbid false\n")).unwrap();
        assert_eq!(same.actions.len(), 2);
        // Errors inside an instance name it publicly.
        assert_eq!(
            err(&bmc("map m : a | b -> x | y\naction x(k in m): m[k] => true\nforbid false\n")),
            "line 4: 'm[a]' is an enum/int; compare it with a value (`m[a]==v` / `m[a]!=v`) in 'm[a]'"
        );
    }

    #[test]
    fn map_indexed_action_parameter_and_header_errors() {
        let cases: &[(&str, &str)] = &[
            ("var k\nmap m : a -> bool\naction x(k in m): true => true\n", "line 5: Parameter 'k' of action 'x' is a declared variable or map; choose another name"),
            ("map m : a | k -> bool\naction x(k in m): true => true\n", "line 4: Parameter 'k' of action 'x' is a key of map 'm'; choose another name"),
            ("enum e = k | z\nmap m : a -> bool\naction x(k in m): true => true\n", "line 5: Parameter 'k' of action 'x' is an enum value; choose another name"),
            ("map v : a -> p | k\nmap m : a -> bool\naction x(k in m): true => true\n", "line 5: Parameter 'k' of action 'x' is an enum value; choose another name"),
            ("map m : a -> bool\naction x(not in m): true => true\n", "line 4: Parameter 'not' of action 'x' is a reserved word; choose another name"),
            ("map m : a -> bool\naction y: true => true\naction x(y in m): true => true\n", "line 5: Parameter 'y' of action 'x' is an action name; choose another name"),
            ("map m : a -> bool\naction x(k in q): true => true\n", "line 4: Indexed action 'x' ranges over 'q', which is not a declared map or set"),
            ("map m : a -> bool\naction x(k in m, k in m): true => true\n", "line 4: Duplicate parameter 'k' in indexed action 'x': 'action x(k in m, k in m): true => true'"),
            ("map m : a -> bool\naction x(k): true => true\n", "line 4: Indexed action parameter must have the form `k in m`: 'action x(k): true => true'"),
            ("map m : a -> bool\naction x(): true => true\n", "line 4: Indexed action parameter must have the form `k in m`: 'action x(): true => true'"),
            ("map m : a | b -> bool\nmap n : a | c -> bool\naction x(k in m): true => next.n[k]\n", "line 5: Parameter 'k' ranges over the keys of map 'm'; map 'n' has different keys, so 'next.n[k]' is not allowed"),
            ("map m : 0..1 -> bool\nmap n : 0..2 -> bool\naction x(k in m): true => next.n[k]\n", "line 5: Parameter 'k' ranges over the keys of map 'm'; map 'n' has different keys, so 'next.n[k]' is not allowed"),
            ("map m : a -> bool\naction x(k in m): true => true\naction x: true => true\n", "line 5: Action 'x' is already declared"),
            ("map m : a -> bool\naction x: true => true\naction x(k in m): true => true\n", "line 5: Action 'x' is already declared"),
            ("map m : a -> bool\naction 1x(k in m): true => true\n", "line 4: Invalid action name '1x(k in m)' in 'action 1x(k in m): true => true'"),
            ("map m : a -> bool\naction not(k in m): true => true\n", "line 4: 'not' is a reserved word and cannot be an action name: 'action not(k in m): true => true'"),
            ("map m : a -> bool\naction x(k in m): true => next.m[+k]\n", "line 4: Key '+k' in 'next.m[+k]' is not a key of map 'm'"),
            ("map m : a -> bool\naction x(m in m): true => true\n", "line 4: Parameter 'm' of action 'x' is a declared variable or map; choose another name"),
        ];
        for (body, msg) in cases {
            assert_eq!(err(&bmc(&format!("{body}forbid false\n"))), *msg, "{body}");
        }
        // Spacing inside the header is free.
        assert!(parse_xry_spec(&bmc("map m : a -> bool\naction x (k  in\tm): true => true\nforbid false\n")).is_ok());
        // 5 x 1024 instances: action exclusivity (A) is counted, and over the limit, before any
        // instance is expanded. With a larger clause limit the total instance limit applies.
        let many = |n: usize| {
            let acts: String = (0..n).map(|i| format!("action a{i}(k in m): true => true\n")).collect();
            bmc(&format!("map m : 0..1023 -> bool\n{acts}forbid false\n"))
        };
        assert_eq!(
            err(&many(5)),
            "the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted \
             before stopping: S=0 value exclusivity, F=0 frames, A=13104641 action exclusivity, B=0 \
             guards/effects/trans/rules)"
        );
        let big = |t: &str| {
            parse_xry_resolved_with_limit(
                &t.split('\n').enumerate().map(|(i, t)| XryLine { text: t, file: None, line_no: i + 1 }).collect::<Vec<_>>(),
                u64::MAX / 4,
            )
        };
        assert_eq!(big(&many(5)).unwrap_err(), "indexed actions expand to more than 4096 instances in total");
        assert_eq!(big(&many(4)).unwrap().actions.len(), 4096);
    }

    #[test]
    fn map_fairness_on_indexed_action_requires_explicit_form() {
        let base = "mode ltl\nsteps 2\nmap m : a | b -> bool\naction x(k in m): true => next.m[k]\neventually m[a]\n";
        for (line, kw) in [("fair x", "fair"), ("weak_fair x", "weak_fair"), ("strong_fair x", "strong_fair")] {
            assert_eq!(
                err(&format!("{base}{line}\n")),
                format!(
                    "line 6: `{kw}` on indexed action 'x' must be explicit: write `{kw} x(<key>)`, `{kw} some x`, or `{kw} each x`"
                )
            );
        }
        // All 9 explicit Phase 1d forms + state-expression fairness over cells are accepted.
        for line in [
            "fair x(a)",
            "weak_fair x(a)",
            "strong_fair x(b)",
            "fair some x",
            "weak_fair some x",
            "strong_fair some x",
            "fair each x",
            "weak_fair each x",
            "strong_fair each x",
            "fair m[a]",
        ] {
            assert!(parse_xry_spec(&format!("{base}{line}\n")).is_ok(), "{line}");
        }
    }

    #[test]
    fn phase1c_multi_arg_map_rel_actions_bound_cmp_and_whole_map_eq() {
        let spec = parse_xry_spec(&bmc(
            "set users : alice | bob = {alice}\n\
             set docs : doc1 | doc2 = {}\n\
             rel owns : alice | bob, doc1 | doc2 = false\n\
             map perm : alice | bob, doc1 | doc2 -> bool = false\n\
             action grant(u in users, d in docs): not owns[u, d] => next.owns[u, d]\n\
             action sync: true => next.perm == owns\n\
             forbid owns == perm and exists(u in users: exists(v in users: u != v and users[u] and users[v]))\n",
        ))
        .unwrap();
        assert_eq!(spec.maps[2].arity(), 2);
        assert_eq!(spec.maps[2].cells, ["@2.0.0", "@2.0.1", "@2.1.0", "@2.1.1"]);
        assert_eq!(spec.public_name("@2.0.1"), "owns[alice,doc2]");
        assert_eq!(spec.public_name("@2.1.0"), "owns[bob,doc1]");
        assert_eq!(spec.public_name("@a0.1.0"), "grant(bob,doc1)");
        // `sync` writes all 4 cells of `perm` via `next.perm == owns` and frames `owns`, `users`, `docs`.
        let sync_frame = frame_names(&spec, "sync");
        assert!(!sync_frame.iter().any(|f| f.starts_with("@3.")));
        assert!(sync_frame.iter().any(|f| f == "@2.0.0"));
        assert!(sync_frame.iter().any(|f| f == "@2.1.1"));
        // Arity and domain mismatch errors.
        assert_eq!(
            err(&bmc("rel r : a | b, c | d\nforbid r[a]\n")),
            "line 4: Map 'r' expects 2 key(s), got 1 in 'r[a]'"
        );
        assert_eq!(
            err(&bmc("set u : a | b\nset v : a | c\naction f(x in u, y in v): x == y => true\nforbid false\n")),
            "line 5: Cannot compare bound variables 'x' (keys of map 'u') and 'y' (keys of map 'v'): key domains do not match"
        );
        assert_eq!(
            err(&bmc("map a : 0..1 -> bool\nmap b : 0..2 -> bool\nforbid a == b\n")),
            "line 5: Cannot compare map 'a' with map 'b': key domains do not match in 'a==b'"
        );
        assert_eq!(
            err(&bmc("map a : 0..1 -> 0..2\nmap b : 0..1 -> 0..3\nforbid a == b\n")),
            "line 5: Cannot compare map 'a' with map 'b': value domains do not match in 'a==b'"
        );
        // Per-declaration 1024-instance cap on multi-arg action.
        assert_eq!(
            err(&bmc("map a : 0..32 -> bool\naction mv(u in a, v in a): u != v => true\nforbid false\n")),
            "line 4: Indexed action 'mv' expands to 1089 instances; at most 1024 are allowed per declaration"
        );
    }

    fn lines(text: &str) -> Vec<XryLine<'_>> {
        text.split('\n').enumerate().map(|(i, t)| XryLine { text: t, file: None, line_no: i + 1 }).collect()
    }

    fn estimate_spec(cells: usize, idle: usize) -> String {
        let idle_s = if idle > 0 { format!("map u : 0..{} -> bool\n", idle - 1) } else { String::new() };
        bmc(&format!("map m : 0..{} -> bool\n{idle_s}action set(k in m): not m[k] => next.m[k]\nforbid false\n", cells - 1))
    }

    /// Frames of `cells` instances (other cells of m and every idle cell, 2 clauses per bool) plus
    /// action exclusivity; bodies are not counted, so this is a lower bound.
    fn lower_bound(cells: u64, idle: u64) -> u64 {
        cells * ((cells - 1) + idle) * 2 + cells * (cells - 1) / 2 + 1
    }

    #[test]
    fn map_estimate_both_sides_of_the_limit() {
        let limit = lower_bound(40, 0) * 2;
        assert!(lower_bound(40, 80) > limit);
        assert!(parse_xry_resolved_with_limit(&lines(&estimate_spec(40, 0)), limit).is_ok());
        let e = parse_xry_resolved_with_limit(&lines(&estimate_spec(40, 80)), limit).unwrap_err();
        assert!(e.starts_with(&format!("the spec needs more than {limit} CNF clauses per transition")), "{e}");
        assert!(e.contains(" F="), "{e}");
    }

    #[test]
    fn map_estimate_small_limits_match_fixture() {
        // Shared with tests/test_xry_maps.py (`test_small_limits_match_the_shared_fixture`): both frontends
        // accept exactly at the estimate (157), reject one below it, and stop at the same part.
        let fixture = parse_json(include_str!("../../tests/fixtures/map_clause_budget_limits.json")).unwrap();
        let spec = fixture.get("spec").and_then(crate::json::Json::as_str).unwrap();
        let cases = fixture.get("cases").and_then(crate::json::Json::as_array).unwrap();
        assert_eq!(cases.len(), 8);
        for case in cases {
            let case = case.as_array().unwrap();
            let limit = case[0].as_i64().unwrap() as u64;
            let got = parse_xry_resolved_with_limit(&lines(spec), limit);
            match case[1].as_str() {
                None => assert!(got.is_ok(), "limit {limit}: {:?}", got.err()),
                Some(want) => assert_eq!(got.unwrap_err(), want, "limit {limit}"),
            }
        }
    }

    /// Issue #136: `count(k in m: m[k] == n) >= 7` over 14 keys of 0..v has `raw_cost`
    /// 99,529 + 72,072 * v: 3,991,417 for v = 54 (accepted) and 4,063,489 for v = 55 (rejected).
    fn property_spec(mode: &str, v: usize, line: &str) -> String {
        format!("mode {mode}\nsteps 1\nmap m : 1..14 -> 0..{v}\nint n 0..{v}\nvar x\n{line}\n")
    }

    const BIG: &str = "count(k in m: m[k] == n) >= 7";

    fn over_property_limit(kw: &str, line: usize) -> String {
        format!(
            "line {line}: `{kw}` needs more than 4000000 CNF clauses with every quantifier expanded, the limit for \
             one property; use smaller maps or split the formula"
        )
    }

    #[test]
    fn aggregate_property_boundaries() {
        // One init and one literal per state. Parsing alone does not unroll the bound.
        let text = |k: u64| format!("steps {k}\nvar x\ninit x\nforbid x\n");
        assert!(parse_xry_spec(&text(MAX_SPEC_PROPERTY_CLAUSES - 2)).is_ok());
        for k in [MAX_SPEC_PROPERTY_CLAUSES - 1, usize::MAX as u64] {
            assert!(err(&text(k)).contains("line 4: `forbid` takes the total over 16000000"));
        }
        let spec = parse_xry_spec(&bmc("var x\nforbid x\n")).unwrap();
        let mut p = StateExpr::mapping_rhs(&spec, "map.txt");
        p.properties.limit = 4;
        p.boolean("x", 1).unwrap();
        p.boolean("x", 2).unwrap();
        assert!(p.boolean("x", 3).unwrap_err().starts_with("map.txt:3: `mapping` takes the total over 4"));
        let mut generated = GeneratedBudget::default();
        let loc = Loc { file: None, line_no: 2 };
        generated.add(MAX_GENERATED_CLAUSES, loc).unwrap();
        assert!(generated.add(1, loc).unwrap_err().starts_with("line 2: one-hot"));
    }

    #[test]
    fn property_limit_both_sides() {
        assert_eq!(MAX_PROPERTY_CLAUSES, 4_000_000);
        let forbid = |v| property_spec("bmc", v, &format!("forbid {BIG}"));
        let spec = parse_xry_spec(&forbid(54)).unwrap();
        assert_eq!(ast_cost(&spec.forbids[0], u64::MAX - 1), 3_991_417);
        assert_eq!(err(&forbid(55)), over_property_limit("forbid", 6));
        // The #136 report: 18 keys of 0..159 (about 210 million clauses) is rejected before it is expanded.
        let report = "mode bmc\nsteps 1\nmap m : 1..18 -> 0..159\nint n 0..159\nforbid count(k in m: m[k] == n) >= 9\n";
        assert_eq!(err(report), over_property_limit("forbid", 5));
    }

    #[test]
    fn property_limit_covers_every_property_keyword() {
        let cases = [
            ("bmc", format!("init x or {BIG}\nforbid false"), "init", 6),
            ("bmc", format!("invariant {BIG}"), "invariant", 6),
            ("ltl", format!("eventually {BIG}"), "eventually", 6),
            ("ltl", format!("always_eventually x -> {BIG}"), "always_eventually", 6),
            ("ltl", format!("eventually x\nfair {BIG}"), "fair", 7),
            ("ltl", format!("eventually x\nweak_fair x -> {BIG}"), "weak_fair", 7),
            ("ltl", format!("eventually x\nstrong_fair {BIG} -> x"), "strong_fair", 7),
        ];
        for (mode, line, kw, at) in cases {
            assert_eq!(err(&property_spec(mode, 55, &line)), over_property_limit(kw, at), "{line}");
            assert!(parse_xry_spec(&property_spec(mode, 40, &line)).is_ok(), "{line}");
        }
        // Rules and `trans` stay under the transition estimate (#128), not this limit.
        let rule = property_spec("bmc", 55, &format!("rule x or {BIG}\nforbid false"));
        assert!(err(&rule).contains("CNF clauses per transition"), "{rule}");
    }

    /// Codex review of eec40df: `count(i in s: forall(j in s: <eq>)) >= t` over 64 keys, `<eq>` being
    /// `eqs` copies of `n == p` over `0..v` (each one implication per value).
    fn nested_spec(v: usize, eqs: usize, t: usize) -> String {
        let eq = vec!["n == p"; eqs].join(" and ");
        format!("mode bmc\nsteps 1\nset s : 1..64\nint n 0..{v}\nint p 0..{v}\nforbid count(i in s: forall(j in s: {eq})) >= {t}\n")
    }

    fn over_node_budget(kw: &str, line: usize) -> String {
        format!(
            "line {line}: `{kw}` takes the expressions over 8000000 expression nodes (formulas before it included; \
             quantifier copies, `count` terms and lowered comparisons counted as built), the limit for one \
             specification; use smaller maps or domains, or fewer quantified formulas"
        )
    }

    fn nodes_of(text: &str) -> u64 {
        parse_xry_spec(text).unwrap();
        LAST_NODES.with(std::cell::Cell::get)
    }

    #[test]
    fn node_budget_counts_every_node_built() {
        // `n == p` over 0..v: one implication (3 nodes) per value and their conjunction.
        assert_eq!(nodes_of(&bmc("int n 0..3\nint p 0..3\nforbid n == p\n")), 13);
        // `unchanged(m)` over 3 cells of 4 values: 3 nodes per value, and the conjunction.
        assert_eq!(nodes_of(&bmc("map m : 1..3 -> 0..3\ntrans unchanged(m)\nforbid false\n")), 3 * 12 + 1 + 1);
        // Copies folded away by `>= 0` stay charged: 4,096 * (3 * 195 + 1) for the bodies, 64 + 1 for the
        // `forall` joins, 64 references to the shared copies, and the constant.
        assert_eq!(nodes_of(&nested_spec(194, 1, 0)), 4096 * 586 + 129);
        // Codex re-review of 57e66da (finding 3): the inner `count` terms and their references to the shared
        // copies are charged too. Per outer copy: 12 bodies of 3 * 416 + 1, 12 references, C(12, 6) = 924 terms
        // of 6 references and a conjunction, and their disjunction; then 160 references and the constant.
        let nested = "mode bmc\nsteps 1\nset s : 1..160\nset t : 1..12\nint n 0..415\nint p 0..415\n\
                      forbid count(i in s: count(j in t: n == p) >= 6) >= 0\n";
        assert_eq!(nodes_of(nested), 160 * (12 * 1249 + 12 + 924 * 7 + 1) + 160 + 1);
        // Fairness on an action name: the guard clone (13 nodes for `n == p`) and the wrappers built
        // around it are charged exactly: `fair a` is one `ActionTaken`; `weak_fair a` adds the `Not` of
        // the compound guard, the `Or` and the `ActionTaken`; `strong_fair a` adds the `ActionTaken`.
        let fair = "mode ltl\nsteps 1\nint n 0..3\nint p 0..3\naction a: n == p => true\neventually true\n";
        let base = nodes_of(fair);
        for (decl, added) in [("fair a", 1), ("weak_fair a", 13 + 3), ("strong_fair a", 13 + 1)] {
            let text = format!("{fair}{decl}\n");
            assert_eq!(nodes_of(&text) - base, added, "{decl}");
            let spec = parse_xry_spec(&text).unwrap();
            let built: u64 = spec.justices.iter().map(ast_nodes).sum::<u64>()
                + spec.compassions.iter().map(|(g, t)| ast_nodes(g) + ast_nodes(t)).sum::<u64>();
            assert_eq!(built, added, "{decl}");
        }
        // The `<enabled> -> <taken>` forms: the implication is charged as parsed; `weak_fair` turns it
        // into an `Or` and negates `<enabled>` (one more `Not` here), `strong_fair` drops it.
        for (decl, dropped) in [("weak_fair n == p -> n != p", 0), ("strong_fair n == p -> n != p", 1)] {
            let text = format!("{fair}{decl}\n");
            let spec = parse_xry_spec(&text).unwrap();
            let built: u64 = spec.justices.iter().map(ast_nodes).sum::<u64>()
                + spec.compassions.iter().map(|(g, t)| ast_nodes(g) + ast_nodes(t)).sum::<u64>();
            assert_eq!(nodes_of(&text) - base, built + dropped, "{decl}");
        }
        // A literal guard is negated in place: no `Not`.
        let lit = "mode ltl\nsteps 1\nvar b\naction a: b => true\neventually true\n";
        assert_eq!(nodes_of(&format!("{lit}weak_fair a\n")) - nodes_of(lit), 1 + 2);
    }

    #[test]
    fn node_budget_charges_exactly_the_nodes_built() {
        // Without `count` (which folds and shares copies) and without constant consequences, the charged
        // nodes are the nodes of the result: `ast_nodes` of the expanded formula.
        let decls = "var x\nvar y\nenum e = a | b | c\nenum f = a | b | c\nint i 0..3\nint j 0..3\nint k 0..1\n\
                     map m : 1..3 -> 0..2\n";
        let forbids = [
            "x == y", "x != y", "e == f", "e != f", "not x", "not (x and y)", "not not x", "x -> y", "x <-> y",
            "e == a", "e != a", "i == j", "i != j", "i < j", "i + j == 3", "i + k == j", "not (i + k < j)",
            "forall(q in m: m[q] == i)", "exists(q in m: m[q] != 1 or x)", "not exists(q in m: x and m[q] > 0)",
        ];
        for expr in forbids {
            let spec = parse_xry_spec(&bmc(&format!("{decls}forbid {expr}\n"))).unwrap();
            assert_eq!(LAST_NODES.with(std::cell::Cell::get), ast_nodes(&spec.forbids[0]), "{expr}");
        }
        for expr in ["unchanged(x, e, i)", "unchanged(m)", "next.x == x and next.i == i + 0", "next.e != e"] {
            let spec = parse_xry_spec(&bmc(&format!("{decls}trans {expr}\nforbid false\n"))).unwrap();
            let built = ast_nodes(&spec.transitions[0]) + 1; // + `forbid false`
            assert_eq!(LAST_NODES.with(std::cell::Cell::get), built, "{expr}");
        }
        // Codex final review (finding 6): five formulas of 100 Boolean equalities in 4,096 copies are
        // 6,165,125 nodes, under the budget, so the parse reaches the undeclared name on line 11.
        let body = vec!["x == y"; 100].join(" and ");
        let text = format!(
            "mode bmc\nsteps 1\nset s : 1..64\nvar x\nvar y\n{}forbid missing\n",
            format!("forbid count(i in s: forall(j in s: {body})) >= 0\n").repeat(5)
        );
        assert_eq!(err(&text), "line 11: Undeclared variable 'missing' in 'missing'");
        assert_eq!(nodes_of(&text.replace("forbid missing\n", "")), 6_165_125);
    }

    #[test]
    fn node_budget_both_sides() {
        assert_eq!(MAX_SPEC_NODES, 8_000_000);
        // The budget is for the whole spec: three formulas of 2,400,385 nodes and 21 of 37,569 (each far under
        // it), then `x and x ...` of k literals (k + 1 nodes) to reach exactly 8,000,000.
        let big = "forbid count(i in s: forall(j in s: n == p)) >= 0\n".repeat(3);
        let medium = "forbid count(i in s: n == p) >= 0\n".repeat(21);
        let base = format!("mode bmc\nsteps 1\nset s : 1..64\nint n 0..194\nint p 0..194\nvar x\n{big}{medium}");
        assert_eq!(nodes_of(&base), 3 * 2_400_385 + 21 * 37_569);
        let pad = |k: usize| format!("{base}forbid {}\n", vec!["x"; k].join(" and "));
        assert_eq!(nodes_of(&pad(9_895)), 8_000_000);
        assert_eq!(err(&pad(9_896)), over_node_budget("forbid", 31));
        // The earlier inputs: 4,096 copies of 4 and 8 equalities over 0..499, also when `>= 0` folds them away.
        assert_eq!(err(&nested_spec(499, 4, 1)), over_node_budget("forbid", 6));
        assert_eq!(err(&nested_spec(499, 8, 0)), over_node_budget("forbid", 6));
        // Every formula is charged, also one under the transition estimate (an action guard).
        let guard = nested_spec(499, 4, 0).replace("forbid count", "action a: count").replace(">= 0\n", ">= 0 => true\nforbid false\n");
        assert_eq!(err(&guard), over_node_budget("action a guard", 6));
    }

    #[test]
    fn node_budget_stops_a_single_lowering_part_way() {
        // Codex re-review of 57e66da (finding 1): the first copy alone would build 14,417,920 implications
        // (`unchanged(m)` is 22,528 of them, 640 times); it stops inside the copy, at the budget.
        let unchanged = vec!["unchanged(m)"; 640].join(" and ");
        let trans = format!("mode bmc\nsteps 1\nmap m : 1..1024 -> 0..21\ntrans count(i in m: {unchanged}) >= 0\nforbid false\n");
        assert_eq!(err(&trans), over_node_budget("trans", 4));
        let effect = trans.replace("trans count", "action a: true => count");
        assert_eq!(err(&effect), over_node_budget("action a effect", 4));
        // 40,000 equalities over 0..499 in one copy (60 million nodes).
        let eqs = vec!["n == p"; 40_000].join(" and ");
        let exists = format!("mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\nforbid exists(i in s: {eqs})\n");
        assert_eq!(err(&exists), over_node_budget("forbid", 6));
    }

    #[test]
    fn transition_estimate_stops_at_the_first_rule_or_trans_over_it() {
        // Codex re-review of 57e66da (finding 2): 24 formulas that each fit the node budget used to be parsed
        // before any was estimated. The first is over the estimate alone (S = 249,502, B = room + 1), so the parse
        // stops there, before the next formula (an undeclared variable) is read.
        let over = "the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted \
                    before stopping: S=249502 value exclusivity, F=0 frames, A=0 action exclusivity, B=499 \
                    guards/effects/trans/rules)";
        for kw in ["rule", "trans"] {
            let text = format!(
                "mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n{}{kw} unknown\nset t : 1..24\nforbid false\n",
                format!("{kw} forall(i in s: forall(j in t: n == p))\n").repeat(24)
            );
            assert_eq!(err(&text), over, "{kw}");
        }
        // Codex final review (finding 7, documented): a rule (65) and a `trans` (451) are each within the room left by
        // S = 249,502, but not together; their sum is compared after the last `trans`, so a later `trans` error
        // comes first, and without it the estimate's error.
        let mixed = "mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\nrule forall(i in s: true)\n\
                     trans forall(j in t: true)\ntrans missing\nset t : 1..450\nforbid false\n";
        assert_eq!(err(mixed), "line 8: Undeclared variable 'missing' in 'missing'");
        assert!(err(&mixed.replace("trans missing\n", "")).contains("S=249502 value exclusivity"));
        // Rules are still added after the `trans` lines, so the stop points and messages of
        // specs that fit are unchanged: `map_estimate_small_limits_match_fixture` (limit 42 stops at the `trans`
        // with B = 20, not at the rule before it).
    }

    #[test]
    fn node_budget_of_option_expressions() {
        // A `StateExpr` (a `structure` option, a `refine` mapping file) has one budget for all its expressions.
        let small = parse_xry_spec(&bmc("set s : 1..64\nint n 0..194\nint p 0..194\nforbid false\n")).unwrap();
        let p = StateExpr::new(&small, "--terminal", None);
        let e = "count(i in s: forall(j in s: n == p)) >= 0";
        for _ in 0..3 {
            assert!(matches!(p.boolean(e, 1).unwrap(), BoolAst::Const(true)));
        }
        assert_eq!(p.boolean(e, 1).unwrap_err(), over_node_budget("--terminal", 1));
        assert!(StateExpr::new(&small, "--terminal", None).boolean(e, 1).is_ok());
    }

    #[test]
    fn count_copies_are_shared_by_both_thresholds() {
        // `== k` builds `at least k and not at least k + 1` from the same copies (no clone per threshold).
        let spec = parse_xry_spec(&bmc("set s : 0..3\nint n 0..3\nforbid count(i in s: s[i] and n == 2) == 2\n")).unwrap();
        assert!(matches!(&spec.forbids[0], BoolAst::And(parts) if parts.len() == 2));
    }

    #[test]
    fn property_limit_covers_option_expressions() {
        // `structure` options and `refine` mapping right-hand sides (`StateExpr::boolean`).
        let small = parse_xry_spec(&property_spec("bmc", 55, "forbid false")).unwrap();
        let p = StateExpr::new(&small, "--terminal", None);
        assert_eq!(p.boolean(BIG, 1).unwrap_err(), over_property_limit("--terminal", 1));
        assert!(p.boolean("count(k in m: m[k] == n) >= 2", 1).is_ok());
    }

    #[test]
    fn map_estimate_real_limit_both_sides() {
        // Fault 9 at the real limit (250,000, #128); the same sizes and message as
        // `test_real_limit_both_sides` in tests/test_xry_maps.py. Without F, A + B is about 33,000.
        assert_eq!(MAX_CLAUSES_PER_TRANSITION, 250_000);
        assert!(lower_bound(256, 0) + 2 * 256 < 250_000 && lower_bound(256, 256) > 250_000);
        assert!(parse_xry_spec(&estimate_spec(256, 0)).is_ok());
        assert_eq!(
            err(&estimate_spec(256, 256)),
            "the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted \
             before stopping: S=0 value exclusivity, F=217686 frames, A=32641 action exclusivity, B=424 \
             guards/effects/trans/rules)"
        );
    }

    #[test]
    fn map_estimate_real_limit_rejects_the_design_example() {
        // 1024-cell map updated by 1024 instances plus an untouched 1024-cell map (design §8): since #128
        // action exclusivity alone is over the limit, before any instance is parsed.
        assert_eq!(
            err(&estimate_spec(1024, 1024)),
            "the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted \
             before stopping: S=0 value exclusivity, F=0 frames, A=523777 action exclusivity, B=0 \
             guards/effects/trans/rules)"
        );
    }

    #[test]
    fn map_estimates_bound_native_clause_counts() {
        // (S, F, A, B) from the former Python estimator for the same texts (limit 10**12).
        let cases: [(&str, [u64; 4]); 5] = [
            (
                "map m : a | b | c -> p | q | r\nvar f\nint n 0..3\naction t(k in m): m[k] == p or (f <-> (n >= 2)) => \
                 next.m[k] == q and (next.f <-> not f) and next.n + 1 == n\ntrans (f <-> m[a] == r) -> unchanged(n)\n\
                 rule n != 3 or not f\nforbid false\n",
                [19, 18, 4, 116],
            ),
            (
                "map m : 0..4 -> bool\naction t(k in m): (m[k] <-> m[0]) <-> (m[1] -> m[2]) => (next.m[k] <-> not m[k]) \
                 and havoc(m[3])\nforbid false\n",
                [0, 32, 11, 140],
            ),
            (
                "map st : a | b -> x | y | z = x\nenum e = x | y | z\nint c 0..5\nvar g\naction go(k in st): st[k] == e \
                 and not (c >= 3 and g) => next.st[k] != st[k] and unchanged(c, g, c)\naction w: c + c >= 4 -> g => \
                 next.c == c - 1 or next.e == next.st[a]\ntrans not (g == next.g) or (next.c > c)\nassume c != 5\nforbid false\n",
                [28, 17, 4, 171],
            ),
            // Quantified (Codex review 3): `count` terms share their copies (`RawBool::Shared`, `raw_cost`).
            (
                "map m : a | b | c | d -> bool\nvar f\naction t: count(k in m: m[k] or f) == 2 => count(k in m: \
                 unchanged(m[k]) or next.m[k] <-> m[k]) >= 2\ntrans forall(k in m: count(j in m: m[j] and m[k]) != 1)\n\
                 rule exists(k in m: m[k] -> f)\nforbid false\n",
                [0, 2, 1, 598],
            ),
            (
                "set s : 0..5\nint n 0..3\naction a(k in s): count(j in s: s[j] or n == 2) < 3 => next.s[k] and \
                 count(j in s: unchanged(s[j])) >= 4\nforbid false\n",
                [7, 24, 16, 3834],
            ),
        ];
        for (body, want) in cases {
            LAST_ESTIMATE.with(|l| l.set(None));
            let spec = parse_xry_resolved_with_limit(&lines(&bmc(body)), 1_000_000_000_000).unwrap();
            assert!(crate::cnf::transition_clauses(&spec) <= want.iter().sum::<u64>(), "{body}");
            assert_eq!(LAST_ESTIMATE.with(|l| l.get()), Some(want), "{body}");
        }
    }

    #[test]
    fn map_estimate_stops_before_building() {
        // S alone (8 cells of 1024 values) is over the limit: rejected before one-hot is built.
        let eight: String = (0..8).map(|i| format!("map m{i} : a -> 0..1023\n")).collect();
        ONE_HOT_CALLS.with(|c| c.set(0));
        let e = err(&bmc(&format!("{eight}forbid false\n")));
        assert!(e.contains("counted before stopping: S=4190216 value exclusivity, F=0 frames, A=0 "), "{e}");
        assert_eq!(ONE_HOT_CALLS.with(|c| c.get()), 0);
        UNCHANGED_CALLS.with(|c| c.set(0));
        // Instances stop at the first one over the limit (A is 523777, each instance adds ~6000 to B).
        let e = parse_xry_resolved_with_limit(
            &lines(&bmc("set m : 0..1023\naction a(k in m): true => unchanged(m)\nforbid false\n")),
            600_000,
        )
        .unwrap_err();
        assert!(e.starts_with("the spec needs more than 600000 CNF clauses"), "{e}");
        assert!(UNCHANGED_CALLS.with(|c| c.get()) < 100);
    }

    #[test]
    fn count_checks_both_thresholds_before_building() {
        let text = bmc(&format!("set s : 0..11\nforbid count(i in s: not s[i]{}) == 6\n", " and s[i]".repeat(199)));
        THRESHOLDS.with(|c| c.borrow_mut().clear());
        assert!(err(&text).contains("expand to more than 4000000 terms"));
        assert!(THRESHOLDS.with(|c| c.borrow().is_empty()));
        parse_xry_spec(&text.replace("== 6", "== 1")).unwrap();
        THRESHOLDS.with(|c| assert_eq!(*c.borrow(), [1, 2]));
    }

    #[test]
    fn count_estimate_includes_expansion() {
        let text = bmc("set s : 0..11\naction t: count(k in s: s[k]) == 5 => count(k in s: next.s[k]) == 6\nforbid false\n");
        let e = parse_xry_resolved_with_limit(&lines(&text), 5_000).unwrap_err();
        assert!(e.contains("more than 5000 CNF clauses per transition") && e.contains("B="));
        let spec = parse_xry_spec(&text).unwrap();
        assert_eq!(LAST_ESTIMATE.with(|c| c.get()), Some([0, 0, 1, 24030]));
        assert!((5_001..=24_031).contains(&crate::cnf::transition_clauses(&spec)));
    }

    #[test]
    fn map_deep_formula_is_a_spec_error_not_a_crash() {
        // At the nesting limit (Issue #126) the estimate still saturates; deeper is a depth error.
        let text = |n: usize| {
            let chain = vec!["next.m[a]"; n].join(" <-> ");
            format!("mode bmc\nsteps 1\nset m : a\naction a: true => {chain}\nforbid false\n")
        };
        let e = err(&text(MAX_EXPR_DEPTH));
        assert!(e.contains("A=1 action exclusivity, B=250000 "), "{e}");
        let e = err(&text(1050));
        assert!(e.starts_with("line 4: Expression nesting depth 1050 exceeds the limit of 100 "), "{e}");
        // Each node saturates at budget + 1; the rules are those of `_ast_cost`.
        let lit = || BoolAst::Lit { positive: true, is_next: false, atom_idx: 0 };
        let mut deep = lit();
        for _ in 0..100_000 {
            deep = BoolAst::Iff { lhs: Box::new(deep), rhs: Box::new(lit()), negated: false };
        }
        assert_eq!(ast_cost(&deep, 1000), 1001);
        let small = BoolAst::Imp(Box::new(BoolAst::Not(Box::new(lit()))), Box::new(BoolAst::Or(vec![lit(), lit()])));
        assert_eq!(ast_cost(&small, 1000), 1 + 1 + 3);
        assert_eq!(ast_cost(&BoolAst::Iff { lhs: Box::new(small.clone()), rhs: Box::new(lit()), negated: false }, 1000), 2 + 2 * 6);
        assert_eq!(ast_cost(&small, 3), 4);
        // Dropping a 100000-deep Box chain recursively would overflow; unwind it by hand.
        while let BoolAst::Iff { lhs, .. } = deep {
            deep = *lhs;
        }
    }

    #[test]
    fn map_long_integer_keys_and_internal_names() {
        let spec = parse_xry_spec(&bmc(&format!("set m : 0..1\nforbid m[{}1]\n", "0".repeat(4301)))).unwrap();
        assert_eq!(lit_cells(&spec, &spec.forbids[0]), ["@0.1"]);
        assert!(err(&bmc(&format!("set m : 0..1\nforbid m[{}]\n", "9".repeat(5000)))).contains("is out of range for map 'm'"));
        let nines = "9".repeat(5000);
        assert!(err(&bmc(&format!("set m : 0..{nines}\nforbid false\n")))
            .contains(&format!("key range endpoint {nines} does not fit")));
        let d = parse_xry_spec(&bmc("map m : a -> 0..2 = 0002\nforbid false\n")).unwrap();
        let BoolAst::Lit { atom_idx, .. } = d.inits[0] else { panic!() };
        assert_eq!(d.decls[0].atom_slots.iter().position(|s| *s == atom_idx), Some(2));
        // Internal names written in a spec are rejected as written (never publicized), maps or not.
        for (text, name) in [
            (bmc("set m : a\nforbid @0.0\n"), "@0.0"),
            (bmc("var x\nforbid @0.0\n"), "@0.0"),
            (bmc("set m : a\naction @a0.0: true => true\nforbid false\n"), "@a0.0"),
        ] {
            assert_eq!(
                err(&text),
                format!("line 4: '{name}' is an internal name and cannot be written in a spec; write a map cell as `m[key]`")
            );
        }
        assert_eq!(
            err(&bmc("set m : 0..1\nforbid é[0]\n")),
            "line 4: Unexpected token starting at 'é[0]' in 'é[0]'"
        );
        // Names are ASCII (Issue #127): any other character ends the token.
        assert_eq!(err(&bmc("set m : 0..1\nforbid aé[0]\n")), "line 4: Unexpected character 'é' in expression 'aé[0]'");
        assert_eq!(err(&bmc("var a\nforbid aα\n")), "line 4: Unexpected character 'α' in expression 'aα'");
        assert_eq!(err(&bmc("var a\nforbid a\u{93e}\n")), "line 4: Unexpected character '\u{93e}' in expression 'a\u{93e}'");
        assert_eq!(err(&bmc("var a\nforbid a\u{1c89}\n")), "line 4: Unexpected character '\\u1c89' in expression 'a\\u1c89'");
        assert!(is_name_char('a') && is_name_char('_') && !is_name_char('é') && !is_name_char('٣') && !is_name_char('Ⅻ'));
    }

    #[test]
    fn int_decl_i64_and_digit_limit_bounds() {
        // Issue #134: out-of-i64 and >4300-digit int declaration bounds (including 4301 zeros)
        // must fail cleanly with deterministic SPEC ERROR messages.
        assert_eq!(
            err(&bmc("int c 9223372036854775808..9223372036854775809\nforbid false\n")),
            "line 3: int range endpoint 9223372036854775808 does not fit in a signed 64-bit integer: \
             'int c 9223372036854775808..9223372036854775809'"
        );
        assert_eq!(
            err(&bmc("int c -9223372036854775810..-9223372036854775809\nforbid false\n")),
            "line 3: int range endpoint -9223372036854775810 does not fit in a signed 64-bit integer: \
             'int c -9223372036854775810..-9223372036854775809'"
        );
        assert_eq!(
            err(&bmc("int c 9223372036854775807..9223372036854775808\nforbid false\n")),
            "line 3: int range endpoint 9223372036854775808 does not fit in a signed 64-bit integer: \
             'int c 9223372036854775807..9223372036854775808'"
        );
        assert_eq!(
            err(&bmc("int c -9223372036854775809..-9223372036854775808\nforbid false\n")),
            "line 3: int range endpoint -9223372036854775809 does not fit in a signed 64-bit integer: \
             'int c -9223372036854775809..-9223372036854775808'"
        );
        let e_nines = err(&bmc(&format!("int c 0..{}\nforbid false\n", "9".repeat(4301))));
        assert!(
            e_nines.starts_with("line 3: `int` endpoint exceeds the 4300-digit limit (4301 digits): "),
            "{e_nines}"
        );
        assert!(e_nines.len() < 200, "long line must be truncated: {e_nines}");

        let e_zeros = err(&bmc(&format!("int c 0..{}\nforbid false\n", "0".repeat(4301))));
        assert!(
            e_zeros.starts_with("line 3: `int` endpoint exceeds the 4300-digit limit (4301 digits): "),
            "{e_zeros}"
        );
        assert!(e_zeros.len() < 200, "long line must be truncated: {e_zeros}");

        let e_lo_zeros = err(&bmc(&format!("int c -{}..0\nforbid false\n", "0".repeat(4301))));
        assert!(
            e_lo_zeros.starts_with("line 3: `int` endpoint exceeds the 4300-digit limit (4301 digits): "),
            "{e_lo_zeros}"
        );

        // Exact boundaries remain valid: 4300 digits of zeros, i64::MIN, i64::MAX.
        let z4300 = parse_xry_spec(&bmc(&format!("int c 0..{}\nforbid false\n", "0".repeat(4300)))).unwrap();
        assert_eq!(z4300.decls[0].values, vec![Val::Int(0)]);
        let max_sp = parse_xry_spec(&bmc("int c 9223372036854775807..9223372036854775807\nforbid false\n")).unwrap();
        assert_eq!(max_sp.decls[0].values, vec![Val::Int(i64::MAX)]);
        let min_sp = parse_xry_spec(&bmc("int c -9223372036854775808..-9223372036854775808\nforbid false\n")).unwrap();
        assert_eq!(min_sp.decls[0].values, vec![Val::Int(i64::MIN)]);
    }

    #[test]
    fn symbolic_read_lowering_framing_and_budgets() {
        // 1. Exact framing: `next.out == m[x]` frames every cell of `m` and `x`, freeing only `out`.
        let text = bmc(
            "enum x = a | b | c\n\
             map m : a | b | c -> 0..2\n\
             int out 0..2\n\
             action rd: true => next.out == m[x]\n\
             forbid out == 2\n",
        );
        let mut meta = Vec::new();
        LAST_ESTIMATE.with(|l| l.set(None));
        let spec = parse_with_metadata(&lines(&text), MAX_CLAUSES_PER_TRANSITION, Some(&mut meta)).unwrap();
        assert_eq!(meta.len(), 1);
        assert!(meta[0].frame.contains(&"x".to_string()));
        for cell in &spec.maps[0].cells {
            assert!(meta[0].frame.contains(cell), "cell {cell} must stay framed");
        }
        assert!(!meta[0].frame.contains(&"out".to_string()));
        let est = LAST_ESTIMATE.with(|l| l.get()).expect("estimate recorded");
        assert!(est[BUDGET_B] > 0, "symbolic effect must be counted in B");
        assert!(
            crate::cnf::transition_clauses(&spec) <= est.iter().sum::<u64>(),
            "estimate {:?} must upper-bound actual clauses {}",
            est,
            crate::cnf::transition_clauses(&spec)
        );

        // 2. Cartesian product cap (> 4096) stops immediately before building disjunctions.
        let dos = bmc(
            "int x 0..16\nint y 0..16\nint z 0..16\nmap m : 0..16 -> 0..1\nforbid m[x] + m[y] + m[z] == 0\n",
        );
        let e = err(&dos);
        assert!(e.contains("more than 4096 index combinations"), "{e}");

        // 3. Rejections: symbolic write, unchanged(m[x]), havoc(m[x]), primed/arith index, bool/mismatch/oob.
        for bad in [
            "int x 0..1\nmap m : 0..1 -> bool\naction w: true => next.m[x]\nforbid false\n",
            "int x 0..1\nmap m : 0..1 -> bool\naction w: true => unchanged(m[x])\nforbid false\n",
            "int x 0..1\nmap m : 0..1 -> bool\naction w: true => havoc(m[x])\nforbid false\n",
            "int x 0..1\nmap m : 0..1 -> bool\naction w: true => m[next.x]\nforbid false\n",
            "int x 0..1\nmap m : 0..1 -> bool\nforbid m[x + 1]\n",
            "int x 0..1\nmap m : 0..1 -> bool\nforbid m[-x]\n",
            "var b\nmap m : 0..1 -> bool\nforbid m[b]\n",
            "enum e = b | a\nmap m : a | b -> bool\nforbid m[e]\n",
            "int x 0..2\nmap m : 0..1 -> bool\nforbid m[x]\n",
        ] {
            let em = err(&bmc(bad));
            assert!(!em.contains("@s"), "internal placeholder leaked in {em}");
        }
    }
}
