//! The expression language of `obs.toml`: parser and evaluator.
use std::collections::BTreeSet;

use super::value::{Ev, Fault, Num, V};
use crate::json::write_json_str;
use crate::py_text::{py_isspace, py_repr};
use crate::trace_json::{loads, PyVal};

const MAX_EXPR_DEPTH: usize = 64;
const MAX_NESTING: usize = 100;
/// Element visits by count / any / all / contains for one snapshot (nested aggregates multiply).
pub const MAX_AGGREGATE_STEPS: i64 = 1_000_000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Seg {
    Index(usize),
    Key(String),
    /// `[*]`, only in `ignore` patterns and patterns derived from aggregates.
    Wild,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Root {
    Cur,
    Prev,
    Elem,
}

#[derive(Debug, Clone)]
pub struct JPath {
    pub root: Root,
    pub segs: Vec<Seg>,
    pub text: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Func {
    Exists,
    IsNull,
    Coalesce,
    Len,
    Count,
    Any,
    All,
    Contains,
    Clamp,
}

impl Func {
    fn parse(name: &str) -> Option<(Func, usize, Option<usize>)> {
        Some(match name {
            "exists" => (Func::Exists, 1, Some(1)),
            "is_null" => (Func::IsNull, 1, Some(1)),
            "coalesce" => (Func::Coalesce, 2, None),
            "len" => (Func::Len, 1, Some(1)),
            "count" => (Func::Count, 2, Some(2)),
            "any" => (Func::Any, 2, Some(2)),
            "all" => (Func::All, 2, Some(2)),
            "contains" => (Func::Contains, 2, Some(2)),
            "clamp" => (Func::Clamp, 3, Some(3)),
            _ => return None,
        })
    }
    fn name(self) -> &'static str {
        match self {
            Func::Count => "count",
            Func::Any => "any",
            _ => "all",
        }
    }
    pub fn per_element(self) -> bool {
        matches!(self, Func::Count | Func::Any | Func::All)
    }
}

#[derive(Debug, Clone)]
pub enum Expr {
    Null,
    Bool(bool),
    Num(Num),
    Str(String),
    Path(JPath),
    Ghost(String),
    /// An enum value named as a case result.
    Sym(String),
    Not(Box<Expr>),
    Neg(Box<Expr>),
    And(Vec<Expr>),
    Or(Vec<Expr>),
    Cmp(String, Box<Expr>, Box<Expr>),
    Arith(char, Box<Expr>, Box<Expr>),
    Call(Func, Vec<Expr>),
    /// Branches; no condition for `else`.
    Case(Vec<(Option<Expr>, Expr)>),
}

impl Expr {
    pub fn children(&self) -> Vec<&Expr> {
        match self {
            Expr::Not(x) | Expr::Neg(x) => vec![x],
            Expr::And(xs) | Expr::Or(xs) | Expr::Call(_, xs) => xs.iter().collect(),
            Expr::Cmp(_, a, b) | Expr::Arith(_, a, b) => vec![a, b],
            Expr::Case(bs) => bs.iter().flat_map(|(c, v)| c.iter().chain([v])).collect(),
            _ => vec![],
        }
    }
    /// This node and everything below it.
    pub fn walk(&self) -> Vec<&Expr> {
        let mut out = vec![self];
        let mut i = 0;
        while i < out.len() {
            out.extend(out[i].children());
            i += 1;
        }
        out
    }
    fn depth(&self) -> usize {
        1 + self.children().into_iter().map(Expr::depth).max().unwrap_or(0)
    }
}

pub fn is_ident(s: &str) -> bool {
    s.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_') && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

pub fn path_text(root: &str, segs: &[Seg]) -> String {
    let mut out = root.to_owned();
    for s in segs {
        match s {
            Seg::Wild => out.push_str("[*]"),
            Seg::Index(i) => out.push_str(&format!("[{i}]")),
            Seg::Key(k) if is_ident(k) => out.push_str(&format!(".{k}")),
            Seg::Key(k) => {
                out.push('[');
                write_json_str(k, &mut out);
                out.push(']');
            }
        }
    }
    out
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Tk {
    Num,
    Str,
    Root,
    Ident,
    Op,
}

#[derive(Clone)]
struct Tok {
    kind: Tk,
    text: String,
    pos: usize,
}

fn tokenize(src: &str, at: &str, allow_eq: bool) -> Result<Vec<Tok>, String> {
    let c: Vec<char> = src.chars().collect();
    let run = |mut i: usize, f: &dyn Fn(char) -> bool| {
        while c.get(i).is_some_and(|&x| f(x)) {
            i += 1;
        }
        i
    };
    let digit = |x: char| x.is_ascii_digit();
    let word = |x: char| x.is_ascii_alphanumeric() || x == '_';
    let mut out = vec![];
    let mut i = 0;
    while i < c.len() {
        let bad = || format!("{at}: unexpected character {} at offset {i}", py_repr(&c[i].to_string()));
        let (kind, end) = match c[i] {
            x if py_isspace(x) => {
                i += 1;
                continue;
            }
            x if digit(x) => {
                let end = run(i, &digit);
                let frac = c.get(end) == Some(&'.') && c.get(end + 1).copied().is_some_and(digit);
                (Tk::Num, if frac { run(end + 1, &digit) } else { end })
            }
            '"' => {
                let mut j = i + 1;
                loop {
                    match c.get(j) {
                        Some('"') => break,
                        Some('\\') if c.get(j + 1).is_some_and(|&x| x != '\n') => j += 2,
                        Some(&x) if x != '\\' && x as u32 >= 0x20 => j += 1,
                        _ => return Err(bad()),
                    }
                }
                (Tk::Str, j + 1)
            }
            '$' => {
                let end = run(i + 1, &word);
                (Tk::Root, if c[i + 1..end].iter().collect::<String>() == "prev" { end } else { i + 1 })
            }
            '@' => (Tk::Root, i + 1),
            x if word(x) => (Tk::Ident, run(i, &word)),
            x => {
                let two: String = c[i..c.len().min(i + 2)].iter().collect();
                if ["->", "==", "!=", "<=", ">="].contains(&two.as_str()) {
                    (Tk::Op, i + 2)
                } else if "<>+-*(),.;{}[]".contains(x) || (allow_eq && x == '=') {
                    (Tk::Op, i + 1)
                } else {
                    return Err(bad());
                }
            }
        };
        out.push(Tok { kind, text: c[i..end].iter().collect(), pos: i });
        i = end;
    }
    Ok(out)
}

/// What an expression may refer to at its place in `obs.toml`.
#[derive(Clone, Copy, Default)]
pub struct Allow<'a> {
    /// Ghost names, if ghosts may be read here.
    pub ghosts: Option<&'a BTreeSet<String>>,
    pub prev: bool,
    pub wild: bool,
}

pub struct ObjectExpr {
    pub path: JPath,
    pub value: Expr,
    pub default: Option<Expr>,
}

struct Parser<'a> {
    at: &'a str,
    toks: Vec<Tok>,
    pos: usize,
    allow: Allow<'a>,
    elements: usize,
    nesting: usize,
}

const KEYWORDS: [&str; 9] = ["and", "or", "not", "true", "false", "null", "case", "else", "ghost"];
type P<T> = Result<T, String>;

impl Parser<'_> {
    fn err<T>(&self, msg: impl std::fmt::Display) -> P<T> {
        Err(match self.toks.get(self.pos) {
            Some(t) => format!("{}: {msg} (at {}, offset {})", self.at, py_repr(&t.text), t.pos),
            None => format!("{}: {msg} (at end of expression)", self.at),
        })
    }
    fn peek(&self, k: usize) -> Option<&Tok> {
        self.toks.get(self.pos + k)
    }
    fn is(&self, text: &str) -> bool {
        self.peek(0).is_some_and(|t| t.text == text && matches!(t.kind, Tk::Op | Tk::Ident))
    }
    fn take(&mut self, text: &str) -> bool {
        let hit = self.is(text);
        self.pos += usize::from(hit);
        hit
    }
    fn expect(&mut self, text: &str) -> P<()> {
        if self.take(text) {
            return Ok(());
        }
        self.err(format!("expected '{text}'"))
    }
    /// A bare name that is a value, not a keyword or a call.
    fn symbol(&mut self, next: impl Fn(Option<&Tok>) -> bool) -> Option<Expr> {
        let t = self.peek(0)?;
        if t.kind != Tk::Ident || KEYWORDS.contains(&t.text.as_str()) || !next(self.peek(1)) {
            return None;
        }
        let name = t.text.clone();
        self.pos += 1;
        Some(Expr::Sym(name))
    }
    fn string(&self, t: &Tok) -> P<String> {
        match loads(&t.text) {
            Ok(PyVal::Str(ref s)) => Ok(s.clone()),
            _ => Err(format!("{}: invalid string literal {} at offset {}", self.at, t.text, t.pos)),
        }
    }
    fn expr(&mut self) -> P<Expr> {
        self.nesting += 1;
        if self.nesting > MAX_NESTING {
            return Err(format!("{}: expression nested too deeply", self.at));
        }
        let mut items = vec![self.and()?];
        while self.take("or") {
            items.push(self.and()?);
        }
        self.nesting -= 1;
        Ok(if items.len() == 1 { items.remove(0) } else { Expr::Or(items) })
    }
    fn and(&mut self) -> P<Expr> {
        let mut items = vec![self.not()?];
        while self.take("and") {
            items.push(self.not()?);
        }
        Ok(if items.len() == 1 { items.remove(0) } else { Expr::And(items) })
    }
    fn not(&mut self) -> P<Expr> {
        let mut n = 0;
        while self.take("not") {
            n += 1;
        }
        let x = self.cmp()?;
        self.wrap(n, x, Expr::Not)
    }
    fn wrap(&self, n: usize, mut x: Expr, f: fn(Box<Expr>) -> Expr) -> P<Expr> {
        if n > MAX_NESTING {
            return Err(format!("{}: expression nested too deeply", self.at));
        }
        for _ in 0..n {
            x = f(Box::new(x));
        }
        Ok(x)
    }
    fn cmp_op(&self) -> Option<String> {
        let t = self.peek(0)?;
        (t.kind == Tk::Op && ["==", "!=", "<", "<=", ">", ">="].contains(&t.text.as_str())).then(|| t.text.clone())
    }
    fn cmp(&mut self) -> P<Expr> {
        let lhs = self.add()?;
        let Some(op) = self.cmp_op() else { return Ok(lhs) };
        self.pos += 1;
        let rhs = self.add()?;
        if self.cmp_op().is_some() {
            return self.err("chained comparison is not allowed; use `and`");
        }
        Ok(Expr::Cmp(op, lhs.into(), rhs.into()))
    }
    fn chain(&mut self, ops: &[char], next: fn(&mut Self) -> P<Expr>) -> P<Expr> {
        let mut x = next(self)?;
        let mut n = 0;
        while let Some(op) = ops.iter().copied().find(|o| self.is(&o.to_string())) {
            self.pos += 1;
            n += 1;
            if n > MAX_NESTING {
                return Err(format!("{}: expression nested too deeply", self.at));
            }
            x = Expr::Arith(op, x.into(), next(self)?.into());
        }
        Ok(x)
    }
    fn add(&mut self) -> P<Expr> {
        self.chain(&['+', '-'], Self::mul)
    }
    fn mul(&mut self) -> P<Expr> {
        self.chain(&['*'], Self::unary)
    }
    fn unary(&mut self) -> P<Expr> {
        let mut n = 0;
        while self.take("-") {
            n += 1;
        }
        let x = self.primary()?;
        self.wrap(n, x, Expr::Neg)
    }
    fn path(&mut self) -> P<Expr> {
        let text = self.toks[self.pos].text.clone();
        let root = match text.as_str() {
            "$" => Root::Cur,
            "@" if self.elements == 0 => {
                return self.err("`@` is only allowed inside the predicate of count/any/all or the value expression of object()")
            }
            "@" => Root::Elem,
            _ if !self.allow.prev => return self.err("`$prev` is only allowed in ghost `next` expressions"),
            _ => Root::Prev,
        };
        self.pos += 1;
        let mut segs = vec![];
        loop {
            if self.take(".") {
                match self.peek(0) {
                    Some(t) if t.kind == Tk::Ident => segs.push(Seg::Key(t.text.clone())),
                    _ => return self.err("expected a field name after `.`"),
                }
                self.pos += 1;
            } else if self.take("[") {
                let Some(t) = self.peek(0) else { return self.err("unterminated `[`") };
                segs.push(match t.kind {
                    Tk::Num if !t.text.contains('.') => Seg::Index(t.text.parse().unwrap_or(usize::MAX)),
                    Tk::Str => Seg::Key(self.string(t)?),
                    Tk::Op if t.text == "*" && self.allow.wild => Seg::Wild,
                    _ => return self.err("expected a non-negative integer index or a string key in `[...]`"),
                });
                self.pos += 1;
                self.expect("]")?;
            } else {
                break;
            }
        }
        let text = path_text(&text, &segs);
        Ok(Expr::Path(JPath { root, segs, text }))
    }
    fn case(&mut self) -> P<Expr> {
        self.expect("case")?;
        self.expect("{")?;
        let mut branches: Vec<(Option<Expr>, Expr)> = vec![];
        while !self.is("}") {
            if branches.last().is_some_and(|b| b.0.is_none()) {
                return self.err("`else` must be the last case branch");
            }
            let cond = if self.take("else") { None } else { Some(self.expr()?) };
            self.expect("->")?;
            let value = match self.symbol(|n| n.is_none_or(|t| t.text != "(")) {
                Some(s) => s,
                None => self.expr()?,
            };
            branches.push((cond, value));
            if !self.take(";") && !self.is("}") {
                return self.err("expected `;` or `}` after a case branch");
            }
        }
        self.expect("}")?;
        if branches.is_empty() {
            return self.err("`case` needs at least one branch");
        }
        Ok(Expr::Case(branches))
    }
    fn primary(&mut self) -> P<Expr> {
        let Some(t) = self.peek(0).cloned() else { return self.err("unexpected end of expression") };
        let lit = match (t.kind, t.text.as_str()) {
            (Tk::Num, text) if text.contains('.') => Num::decimal(text).map(Expr::Num),
            (Tk::Num, text) => Num::decimal(text).map(|n| Expr::Num(n.integer())),
            (Tk::Str, _) => Ok(Expr::Str(self.string(&t)?)),
            (Tk::Root, _) => return self.path(),
            (Tk::Op, "(") => {
                self.pos += 1;
                let x = self.expr()?;
                self.expect(")")?;
                return Ok(x);
            }
            (Tk::Ident, "true") => Ok(Expr::Bool(true)),
            (Tk::Ident, "false") => Ok(Expr::Bool(false)),
            (Tk::Ident, "null") => Ok(Expr::Null),
            (Tk::Ident, "case") => return self.case(),
            (Tk::Ident, "ghost") => {
                let Some(ghosts) = self.allow.ghosts else { return self.err("ghost variables are not allowed here") };
                self.pos += 1;
                self.expect(".")?;
                let name = match self.peek(0) {
                    Some(t) if t.kind == Tk::Ident => t.text.clone(),
                    _ => return self.err("expected a ghost name after `ghost.`"),
                };
                if !ghosts.contains(&name) {
                    return self.err(format!("unknown ghost variable '{name}'"));
                }
                Ok(Expr::Ghost(name))
            }
            (Tk::Ident, "object") => {
                return self.err("`object(...)` is only allowed as the top-level `[map]` expression for a 1-arg map/set")
            }
            (Tk::Ident, name) => match Func::parse(name) {
                Some(f) => return self.call(name.to_owned(), f),
                None => {
                    return self.err(format!(
                        "unknown identifier '{name}' (JSON paths start with `$`; string literals use double quotes)"
                    ))
                }
            },
            (Tk::Op, _) => return self.err("unexpected token"),
        };
        let Ok(x) = lit else {
            return self.err(format!("number literal too large ({} digits)", t.text.len()));
        };
        self.pos += 1;
        Ok(x)
    }
    fn call(&mut self, name: String, (f, lo, hi): (Func, usize, Option<usize>)) -> P<Expr> {
        self.pos += 1;
        self.expect("(")?;
        let mut args = vec![];
        if !self.is(")") {
            loop {
                let inner = usize::from(f.per_element() && args.len() == 1);
                self.elements += inner;
                args.push(self.expr()?);
                self.elements -= inner;
                if !self.take(",") {
                    break;
                }
            }
        }
        self.expect(")")?;
        if args.len() < lo || hi.is_some_and(|h| args.len() > h) {
            let want = if hi == Some(lo) { lo.to_string() } else { format!("at least {lo}") };
            return Err(format!("{}: {name}() takes {want} argument(s), got {}", self.at, args.len()));
        }
        if f == Func::Exists && !matches!(args[0], Expr::Path(_)) {
            return Err(format!("{}: exists() takes a JSON path (`$...` or `@...`)", self.at));
        }
        Ok(Expr::Call(f, args))
    }
    fn end(&self, parts: &[&Expr]) -> P<()> {
        if self.pos != self.toks.len() {
            return self.err("unexpected trailing token");
        }
        if parts.iter().any(|x| x.depth() > MAX_EXPR_DEPTH) {
            return Err(format!("{}: expression nested deeper than {MAX_EXPR_DEPTH}", self.at));
        }
        Ok(())
    }
}

fn parser<'a>(src: &str, at: &'a str, allow: Allow<'a>, eq: bool) -> P<Parser<'a>> {
    let toks = tokenize(src, at, eq)?;
    if toks.is_empty() {
        return Err(format!("{at}: empty expression"));
    }
    Ok(Parser { at, toks, pos: 0, allow, elements: 0, nesting: 0 })
}

pub fn parse(src: &str, at: &str, allow: Allow<'_>) -> P<Expr> {
    let mut p = parser(src, at, allow, false)?;
    let x = p.expr()?;
    p.end(&[&x])?;
    Ok(x)
}

/// `object($path, value[, default = expr])`, the projection of a whole map (Issue #119 Phase 3).
pub fn parse_object(src: &str, at: &str, allow: Allow<'_>) -> P<ObjectExpr> {
    let mut p = parser(src, at, allow, true)?;
    p.expect("object")?;
    p.expect("(")?;
    if p.is(")") {
        return p.err("object() requires at least 2 arguments: ($path, value_expr[, default = expr])");
    }
    let path = match p.expr()? {
        Expr::Path(j) if j.root == Root::Cur => j,
        _ => return Err(format!("{at}: first argument of object() must be a `$...` JSON path")),
    };
    if !p.take(",") {
        return p.err("object() requires a value expression as its second argument");
    }
    p.elements += 1;
    let value = p.expr()?;
    p.elements -= 1;
    let mut default = None;
    if p.take(",") {
        if !p.take("default") {
            return p.err("expected `default = <expr>` as the optional third argument of object()");
        }
        p.expect("=")?;
        default = Some(match p.symbol(|n| n.is_some_and(|t| t.text == ")")) {
            Some(s) => s,
            None => p.expr()?,
        });
    }
    p.expect(")")?;
    let parts: Vec<&Expr> = [&value].into_iter().chain(&default).collect();
    p.end(&parts)?;
    Ok(ObjectExpr { path, value, default })
}

/// One snapshot under evaluation.
pub struct Env<'a> {
    pub cur: &'a PyVal,
    pub prev: Option<&'a PyVal>,
    pub ghosts: &'a [(String, Scalar)],
    pub elems: Vec<&'a PyVal>,
    /// Evaluation steps left, shared by every expression of one projection.
    pub work: &'a std::cell::Cell<i64>,
}

/// A projected value; an enum value by its name.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Scalar {
    Bool(bool),
    Int(i64),
    Name(String),
}

impl<'a> Env<'a> {
    pub fn spend(&mut self, n: usize) -> Ev<()> {
        self.work.set(self.work.get() - n as i64);
        if self.work.get() < 0 {
            return Err(Fault::Limit(format!(
                "projection exceeded {MAX_AGGREGATE_STEPS} aggregate element visits for one snapshot (no verdict)"
            )));
        }
        Ok(())
    }
    pub fn resolve(&self, p: &JPath) -> Ev<&'a PyVal> {
        let missing = || Fault::Undefined(p.text.clone());
        let mut v = match p.root {
            Root::Cur => self.cur,
            Root::Prev => self.prev.ok_or_else(missing)?,
            Root::Elem => self.elems.last().copied().ok_or_else(missing)?,
        };
        for s in &p.segs {
            v = match (s, v) {
                (Seg::Index(i), PyVal::List(xs)) => xs.get(*i),
                (Seg::Key(k), PyVal::Dict(_)) => v.get(k),
                _ => None,
            }
            .ok_or_else(missing)?;
        }
        Ok(v)
    }
}

pub fn eval<'a>(x: &'a Expr, env: &mut Env<'a>) -> Ev<V<'a>> {
    Ok(match x {
        Expr::Null => V::Null,
        Expr::Bool(b) => V::Bool(*b),
        Expr::Num(n) => V::Num(*n),
        Expr::Str(s) | Expr::Sym(s) => V::Str(s.as_str().into()),
        Expr::Path(p) => env.resolve(p)?.into(),
        Expr::Ghost(g) => match env.ghosts.iter().find(|(n, _)| n == g) {
            Some((_, Scalar::Bool(b))) => V::Bool(*b),
            Some((_, Scalar::Int(i))) => V::Num(Num::int((*i).into())),
            Some((_, Scalar::Name(s))) => V::Str(s.as_str().into()),
            None => return Err(Fault::Undefined(format!("ghost.{g}"))),
        },
        Expr::Not(a) => V::Bool(!eval(a, env)?.truth("operand of `not`")?),
        Expr::And(xs) => {
            for a in xs {
                if !eval(a, env)?.truth("operand of `and`")? {
                    return Ok(V::Bool(false));
                }
            }
            V::Bool(true)
        }
        Expr::Or(xs) => {
            for a in xs {
                if eval(a, env)?.truth("operand of `or`")? {
                    return Ok(V::Bool(true));
                }
            }
            V::Bool(false)
        }
        Expr::Cmp(op, a, b) => {
            let (a, b) = (eval(a, env)?, eval(b, env)?);
            V::Bool(match op.as_str() {
                "==" => a.same(&b)?,
                "!=" => !a.same(&b)?,
                _ => {
                    let (Some(x), Some(y)) = (a.num()?, b.num()?) else {
                        return Err(Fault::Type(format!("ordering `{op}` needs numbers, got {} and {}", a.kind(), b.kind())));
                    };
                    let o = x.compare(y);
                    match op.as_str() {
                        "<" => o.is_lt(),
                        "<=" => o.is_le(),
                        ">" => o.is_gt(),
                        _ => o.is_ge(),
                    }
                }
            })
        }
        Expr::Arith(op, a, b) => {
            let (a, b) = (eval(a, env)?, eval(b, env)?);
            let (Some(x), Some(y)) = (a.num()?, b.num()?) else {
                return Err(Fault::Type(format!("arithmetic `{op}` needs numbers, got {} and {}", a.kind(), b.kind())));
            };
            V::Num(Num::arith(*op, x, y)?)
        }
        Expr::Neg(a) => {
            let a = eval(a, env)?;
            match a.num()? {
                Some(n) => V::Num(n.negate()?),
                None => return Err(Fault::Type(format!("unary `-` needs a number, got {}", a.kind()))),
            }
        }
        Expr::Case(branches) => {
            let mut hits = vec![];
            let mut otherwise = None;
            for (i, (cond, value)) in branches.iter().enumerate() {
                match cond {
                    None => otherwise = Some(value),
                    Some(c) if eval(c, env)?.truth(&format!("case branch {} condition", i + 1))? => hits.push((i + 1, value)),
                    Some(_) => {}
                }
            }
            if hits.len() > 1 {
                let which: Vec<String> = hits.iter().map(|h| h.0.to_string()).collect();
                return Err(Fault::NotTotal(format!("case branches {} hold simultaneously (not exclusive)", which.join(", "))));
            }
            match hits.first().map(|h| h.1).or(otherwise) {
                Some(v) => eval(v, env)?,
                None => {
                    return Err(Fault::NotTotal("no case branch holds and there is no `else` branch (not exhaustive)".into()))
                }
            }
        }
        Expr::Call(f, args) => call(*f, args, env)?,
    })
}

fn call<'a>(f: Func, args: &'a [Expr], env: &mut Env<'a>) -> Ev<V<'a>> {
    Ok(match f {
        Func::Exists => match &args[0] {
            Expr::Path(p) => V::Bool(env.resolve(p).is_ok()),
            _ => V::Bool(false),
        },
        Func::Coalesce => {
            for a in args {
                let v = match a {
                    Expr::Path(p) => env.resolve(p).map_or(V::Null, V::from),
                    _ => eval(a, env)?,
                };
                if !matches!(v, V::Null) {
                    return Ok(v);
                }
            }
            V::Null
        }
        Func::IsNull => V::Bool(matches!(eval(&args[0], env)?, V::Null)),
        Func::Len => {
            let v = eval(&args[0], env)?;
            V::Num(Num::int(match &v {
                V::List(xs) => xs.len(),
                V::Dict(ps) => ps.len(),
                V::Str(s) => crate::trace_json::code_points(s).len(),
                _ => return Err(Fault::Type(format!("len() needs an array, object or string, got {}", v.kind()))),
            } as i128))
        }
        Func::Contains => {
            let arr = eval(&args[0], env)?;
            let V::List(xs) = arr else {
                return Err(Fault::Type(format!("contains() needs an array, got {}", arr.kind())));
            };
            let needle = eval(&args[1], env)?;
            env.spend(xs.len())?;
            for x in xs {
                if V::from(x).same(&needle)? {
                    return Ok(V::Bool(true));
                }
            }
            V::Bool(false)
        }
        Func::Clamp => {
            let mut n = vec![];
            for a in args {
                n.push(eval(a, env)?);
            }
            let (Some(v), Some(lo), Some(hi)) = (n[0].num()?, n[1].num()?, n[2].num()?) else {
                return Err(Fault::Type("clamp() needs numbers".into()));
            };
            if lo.compare(hi).is_gt() {
                return Err(Fault::Type(format!("clamp() lower bound {lo} exceeds upper bound {hi}")));
            }
            V::Num(if v.compare(lo).is_lt() { lo } else if v.compare(hi).is_gt() { hi } else { v })
        }
        Func::Count | Func::Any | Func::All => {
            let arr = eval(&args[0], env)?;
            let V::List(xs) = arr else {
                return Err(Fault::Type(format!("{}() needs an array, got {}", f.name(), arr.kind())));
            };
            let mut n = 0;
            for x in xs {
                env.spend(1)?;
                env.elems.push(x);
                let r = eval(&args[1], env).and_then(|v| v.truth(&format!("{}() predicate", f.name())));
                env.elems.pop();
                match (r?, f) {
                    (true, Func::Any) => return Ok(V::Bool(true)),
                    (false, Func::All) => return Ok(V::Bool(false)),
                    (hit, _) => n += i128::from(hit),
                }
            }
            match f {
                Func::Count => V::Num(Num::int(n)),
                _ => V::Bool(f == Func::All),
            }
        }
    })
}
