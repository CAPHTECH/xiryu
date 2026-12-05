use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::process;

#[derive(Clone, Debug)]
enum Term {
    Type(usize),
    Var(String),
    Pi(String, Box<Term>, Box<Term>),
    Lam(String, Box<Term>, Box<Term>),
    App(Box<Term>, Box<Term>),
    Nat,
    Zero,
    Succ(Box<Term>),
    NatRec(Box<Term>, Box<Term>, Box<Term>, Box<Term>),
    Eq(Box<Term>, Box<Term>, Box<Term>),
    Refl(Box<Term>, Box<Term>),
    EqRec(Box<Term>, Box<Term>, Box<Term>, Box<Term>, Box<Term>, Box<Term>),
}

fn tokenize(s: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    for line in s.lines() {
        let code = line.split(';').next().unwrap_or("");
        let spaced = code.replace('(', " ( ").replace(')', " ) ");
        for tok in spaced.split_whitespace() {
            tokens.push(tok.to_string());
        }
    }
    tokens
}

const MAX_NAT_LITERAL: usize = 1024;

/// Binder / definition names: any non-numeric token except the parentheses.
fn parse_name(tokens: &[String], pos: &mut usize) -> Result<String, String> {
    let x = tokens.get(*pos).ok_or("Expected var")?;
    if x == "(" || x == ")" || x.chars().all(|c| c.is_ascii_digit()) {
        return Err(format!("Expected var, got '{}'", x));
    }
    *pos += 1;
    Ok(x.clone())
}

fn parse_term(tokens: &[String], pos: &mut usize) -> Result<Term, String> {
    let tok = tokens.get(*pos).ok_or("Unexpected EOF")?.as_str();
    *pos += 1;
    match tok {
        "Nat" => Ok(Term::Nat),
        "Zero" => Ok(Term::Zero),
        "(" => {
            let head = tokens.get(*pos).ok_or("Expected head")?.as_str();
            *pos += 1;
            let res = match head {
                "Type" => {
                    let lvl: usize = tokens.get(*pos).ok_or("Expected level")?.parse().map_err(|_| "Bad level")?;
                    *pos += 1;
                    Term::Type(lvl)
                }
                "Pi" | "Lam" => {
                    if tokens.get(*pos).map(|s| s.as_str()) == Some("(") {
                        *pos += 1;
                        let mut binders = Vec::new();
                        while tokens.get(*pos).map(|s| s.as_str()) == Some("(") {
                            *pos += 1;
                            let x = parse_name(tokens, pos)?;
                            let a = parse_term(tokens, pos)?;
                            if tokens.get(*pos).map(|s| s.as_str()) != Some(")") {
                                return Err("Expected ')'".into());
                            }
                            *pos += 1;
                            binders.push((x, a));
                        }
                        if binders.is_empty() {
                            return Err("Expected at least one (name Type) binder".into());
                        }
                        if tokens.get(*pos).map(|s| s.as_str()) != Some(")") {
                            return Err("Expected ')'".into());
                        }
                        *pos += 1;
                        let mut acc = parse_term(tokens, pos)?;
                        for (x, a) in binders.into_iter().rev() {
                            acc = if head == "Pi" {
                                Term::Pi(x, Box::new(a), Box::new(acc))
                            } else {
                                Term::Lam(x, Box::new(a), Box::new(acc))
                            };
                        }
                        acc
                    } else {
                        let x = parse_name(tokens, pos)?;
                        let a = parse_term(tokens, pos)?;
                        let b = parse_term(tokens, pos)?;
                        if head == "Pi" {
                            Term::Pi(x, Box::new(a), Box::new(b))
                        } else {
                            Term::Lam(x, Box::new(a), Box::new(b))
                        }
                    }
                }
                "->" => {
                    let mut tys = Vec::new();
                    tys.push(parse_term(tokens, pos)?);
                    tys.push(parse_term(tokens, pos)?);
                    while tokens.get(*pos).map(|s| s.as_str()) != Some(")") {
                        if tokens.get(*pos).is_none() {
                            return Err("Unexpected EOF".into());
                        }
                        tys.push(parse_term(tokens, pos)?);
                    }
                    let mut acc = tys.pop().unwrap();
                    for ty in tys.into_iter().rev() {
                        // "_;" contains `;`, which no user token can, so the arrow binder never
                        // captures a user name (a user `_` in A2..R stays free).
                        acc = Term::Pi("_;".to_string(), Box::new(ty), Box::new(acc));
                    }
                    acc
                }
                "App" => {
                    let mut acc = parse_term(tokens, pos)?;
                    let first = parse_term(tokens, pos)?;
                    acc = Term::App(Box::new(acc), Box::new(first));
                    while tokens.get(*pos).map(|s| s.as_str()) != Some(")") {
                        if tokens.get(*pos).is_none() {
                            return Err("Unexpected EOF".into());
                        }
                        let arg = parse_term(tokens, pos)?;
                        acc = Term::App(Box::new(acc), Box::new(arg));
                    }
                    acc
                }
                "Succ" => Term::Succ(Box::new(parse_term(tokens, pos)?)),
                "NatRec" => {
                    let p = parse_term(tokens, pos)?;
                    let b = parse_term(tokens, pos)?;
                    let s = parse_term(tokens, pos)?;
                    let n = parse_term(tokens, pos)?;
                    Term::NatRec(Box::new(p), Box::new(b), Box::new(s), Box::new(n))
                }
                "Eq" => {
                    let a = parse_term(tokens, pos)?;
                    let x = parse_term(tokens, pos)?;
                    let y = parse_term(tokens, pos)?;
                    Term::Eq(Box::new(a), Box::new(x), Box::new(y))
                }
                "Refl" => {
                    let a = parse_term(tokens, pos)?;
                    let x = parse_term(tokens, pos)?;
                    Term::Refl(Box::new(a), Box::new(x))
                }
                "EqRec" => {
                    let a = parse_term(tokens, pos)?;
                    let x = parse_term(tokens, pos)?;
                    let p = parse_term(tokens, pos)?;
                    let px = parse_term(tokens, pos)?;
                    let y = parse_term(tokens, pos)?;
                    let eq = parse_term(tokens, pos)?;
                    Term::EqRec(Box::new(a), Box::new(x), Box::new(p), Box::new(px), Box::new(y), Box::new(eq))
                }
                _ => return Err(format!("Unknown form: {}", head)),
            };
            if tokens.get(*pos).map(|s| s.as_str()) != Some(")") {
                return Err("Expected ')'".into());
            }
            *pos += 1;
            Ok(res)
        }
        ")" => Err("Unexpected ')'".into()),
        other => {
            if other.chars().all(|c| c.is_ascii_digit()) {
                let n = other
                    .parse::<usize>()
                    .ok()
                    .filter(|&v| v <= MAX_NAT_LITERAL)
                    .ok_or_else(|| format!("Natural number literal too large (max {})", MAX_NAT_LITERAL))?;
                let mut acc = Term::Zero;
                for _ in 0..n {
                    acc = Term::Succ(Box::new(acc));
                }
                Ok(acc)
            } else {
                Ok(Term::Var(other.to_string()))
            }
        }
    }
}

/// Give every binder a globally unique name `x;N` and rename its bound occurrences.
/// `;` starts a comment in the surface syntax, so no user token (def name or free
/// variable) can ever equal a generated name. This rules out (a) capture through the
/// name-keyed context when a binder shadows another one, and (b) delta-unfolding a
/// lambda-bound variable that happens to share its name with a global definition.
fn rename_binders(t: &Term, scope: &HashMap<String, String>, c: &mut usize) -> Term {
    let r = |t: &Term, c: &mut usize| Box::new(rename_binders(t, scope, c));
    match t {
        Term::Type(u) => Term::Type(*u),
        Term::Nat => Term::Nat,
        Term::Zero => Term::Zero,
        Term::Var(x) => Term::Var(scope.get(x).cloned().unwrap_or_else(|| x.clone())),
        Term::Pi(x, a, b) | Term::Lam(x, a, b) => {
            let a2 = r(a, c);
            *c += 1;
            let nx = format!("{};{}", x, *c);
            let mut inner = scope.clone();
            inner.insert(x.clone(), nx.clone());
            let b2 = Box::new(rename_binders(b, &inner, c));
            if matches!(t, Term::Pi(..)) { Term::Pi(nx, a2, b2) } else { Term::Lam(nx, a2, b2) }
        }
        Term::App(f, a) => Term::App(r(f, c), r(a, c)),
        Term::Succ(n) => Term::Succ(r(n, c)),
        Term::NatRec(p, b, s, n) => Term::NatRec(r(p, c), r(b, c), r(s, c), r(n, c)),
        Term::Eq(a, x, y) => Term::Eq(r(a, c), r(x, c), r(y, c)),
        Term::Refl(a, x) => Term::Refl(r(a, c), r(x, c)),
        Term::EqRec(a, x, p, px, y, eq) => Term::EqRec(r(a, c), r(x, c), r(p, c), r(px, c), r(y, c), r(eq, c)),
    }
}

fn free_vars(t: &Term, out: &mut HashSet<String>) {
    match t {
        Term::Type(_) | Term::Nat | Term::Zero => {}
        Term::Var(x) => { out.insert(x.clone()); }
        Term::Pi(x, a, b) | Term::Lam(x, a, b) => {
            free_vars(a, out);
            let mut inner = HashSet::new();
            free_vars(b, &mut inner);
            inner.remove(x);
            out.extend(inner);
        }
        Term::App(f, a) => { free_vars(f, out); free_vars(a, out); }
        Term::Succ(n) => free_vars(n, out),
        Term::NatRec(p, b, s, n) => {
            free_vars(p, out); free_vars(b, out); free_vars(s, out); free_vars(n, out);
        }
        Term::Eq(a, x, y) => { free_vars(a, out); free_vars(x, out); free_vars(y, out); }
        Term::Refl(a, x) => { free_vars(a, out); free_vars(x, out); }
        Term::EqRec(a, x, p, px, y, eq) => {
            free_vars(a, out); free_vars(x, out); free_vars(p, out);
            free_vars(px, out); free_vars(y, out); free_vars(eq, out);
        }
    }
}

fn subst(t: &Term, var: &str, val: &Term, counter: &mut usize) -> Term {
    match t {
        Term::Type(u) => Term::Type(*u),
        Term::Nat => Term::Nat,
        Term::Zero => Term::Zero,
        Term::Var(x) => if x == var { val.clone() } else { Term::Var(x.clone()) },
        Term::Pi(x, a, b) => {
            let a2 = Box::new(subst(a, var, val, counter));
            if x == var { return Term::Pi(x.clone(), a2, b.clone()); }
            let mut fv = HashSet::new();
            free_vars(val, &mut fv);
            if fv.contains(x) {
                *counter += 1;
                let nx = format!("{};{}", x, *counter);
                let b_ren = subst(b, x, &Term::Var(nx.clone()), counter);
                Term::Pi(nx, a2, Box::new(subst(&b_ren, var, val, counter)))
            } else {
                Term::Pi(x.clone(), a2, Box::new(subst(b, var, val, counter)))
            }
        }
        Term::Lam(x, a, b) => {
            let a2 = Box::new(subst(a, var, val, counter));
            if x == var { return Term::Lam(x.clone(), a2, b.clone()); }
            let mut fv = HashSet::new();
            free_vars(val, &mut fv);
            if fv.contains(x) {
                *counter += 1;
                let nx = format!("{};{}", x, *counter);
                let b_ren = subst(b, x, &Term::Var(nx.clone()), counter);
                Term::Lam(nx, a2, Box::new(subst(&b_ren, var, val, counter)))
            } else {
                Term::Lam(x.clone(), a2, Box::new(subst(b, var, val, counter)))
            }
        }
        Term::App(f, a) => Term::App(Box::new(subst(f, var, val, counter)), Box::new(subst(a, var, val, counter))),
        Term::Succ(n) => Term::Succ(Box::new(subst(n, var, val, counter))),
        Term::NatRec(p, b, s, n) => Term::NatRec(
            Box::new(subst(p, var, val, counter)), Box::new(subst(b, var, val, counter)),
            Box::new(subst(s, var, val, counter)), Box::new(subst(n, var, val, counter)),
        ),
        Term::Eq(a, x, y) => Term::Eq(
            Box::new(subst(a, var, val, counter)), Box::new(subst(x, var, val, counter)), Box::new(subst(y, var, val, counter)),
        ),
        Term::Refl(a, x) => Term::Refl(Box::new(subst(a, var, val, counter)), Box::new(subst(x, var, val, counter))),
        Term::EqRec(a, x, p, px, y, eq) => Term::EqRec(
            Box::new(subst(a, var, val, counter)), Box::new(subst(x, var, val, counter)),
            Box::new(subst(p, var, val, counter)), Box::new(subst(px, var, val, counter)),
            Box::new(subst(y, var, val, counter)), Box::new(subst(eq, var, val, counter)),
        ),
    }
}

fn whnf(t: &Term, defs: &HashMap<String, Term>, c: &mut usize) -> Term {
    match t {
        Term::Var(x) => if let Some(d) = defs.get(x) { whnf(d, defs, c) } else { t.clone() },
        Term::App(f, a) => match whnf(f, defs, c) {
            Term::Lam(x, _, body) => whnf(&subst(&body, &x, a, c), defs, c),
            f2 => Term::App(Box::new(f2), a.clone()),
        },
        Term::NatRec(p, b, s, n) => match whnf(n, defs, c) {
            Term::Zero => whnf(b, defs, c),
            Term::Succ(k) => {
                let rec = Term::NatRec(p.clone(), b.clone(), s.clone(), k.clone());
                let step = Term::App(Box::new(Term::App(s.clone(), k)), Box::new(rec));
                whnf(&step, defs, c)
            }
            n2 => Term::NatRec(p.clone(), b.clone(), s.clone(), Box::new(n2)),
        },
        Term::EqRec(a, x, p, px, y, eq) => match whnf(eq, defs, c) {
            Term::Refl(_, _) => whnf(px, defs, c),
            eq2 => Term::EqRec(a.clone(), x.clone(), p.clone(), px.clone(), y.clone(), Box::new(eq2)),
        },
        _ => t.clone(),
    }
}

fn def_eq(t1: &Term, t2: &Term, defs: &HashMap<String, Term>, c: &mut usize) -> bool {
    let w1 = whnf(t1, defs, c);
    let w2 = whnf(t2, defs, c);
    match (&w1, &w2) {
        (Term::Type(u1), Term::Type(u2)) => u1 == u2,
        (Term::Nat, Term::Nat) | (Term::Zero, Term::Zero) => true,
        (Term::Var(x), Term::Var(y)) => x == y,
        (Term::Succ(n1), Term::Succ(n2)) => {
            let (mut a, mut b) = (n1.as_ref(), n2.as_ref());
            while let (Term::Succ(a2), Term::Succ(b2)) = (a, b) {
                a = a2.as_ref();
                b = b2.as_ref();
            }
            def_eq(a, b, defs, c)
        }
        (Term::App(f1, a1), Term::App(f2, a2)) => def_eq(f1, f2, defs, c) && def_eq(a1, a2, defs, c),
        (Term::Pi(x1, a1, b1), Term::Pi(x2, a2, b2)) | (Term::Lam(x1, a1, b1), Term::Lam(x2, a2, b2)) => {
            if !def_eq(a1, a2, defs, c) { return false; }
            *c += 1;
            let fresh = Term::Var(format!("_eq;{}", *c));
            let nb1 = subst(b1, x1, &fresh, c);
            let nb2 = subst(b2, x2, &fresh, c);
            def_eq(&nb1, &nb2, defs, c)
        }
        (Term::NatRec(p1, b1, s1, n1), Term::NatRec(p2, b2, s2, n2)) => {
            def_eq(p1, p2, defs, c) && def_eq(b1, b2, defs, c) && def_eq(s1, s2, defs, c) && def_eq(n1, n2, defs, c)
        }
        (Term::Eq(a1, x1, y1), Term::Eq(a2, x2, y2)) => {
            def_eq(a1, a2, defs, c) && def_eq(x1, x2, defs, c) && def_eq(y1, y2, defs, c)
        }
        (Term::Refl(a1, x1), Term::Refl(a2, x2)) => def_eq(a1, a2, defs, c) && def_eq(x1, x2, defs, c),
        (Term::EqRec(a1, x1, p1, px1, y1, e1), Term::EqRec(a2, x2, p2, px2, y2, e2)) => {
            def_eq(a1, a2, defs, c) && def_eq(x1, x2, defs, c) && def_eq(p1, p2, defs, c)
                && def_eq(px1, px2, defs, c) && def_eq(y1, y2, defs, c) && def_eq(e1, e2, defs, c)
        }
        _ => false,
    }
}

fn split_internal_name(name: &str) -> (&str, bool) {
    match name.split_once(';') {
        Some((base, _)) => (base, true),
        None => (name, false),
    }
}

fn push_unique(vec: &mut Vec<String>, val: &str) {
    if !vec.iter().any(|s| s == val) {
        vec.push(val.to_string());
    }
}

fn collect_names(t: &Term, seen: &mut HashMap<String, Vec<String>>) {
    match t {
        Term::Type(_) | Term::Nat | Term::Zero => {}
        Term::Var(x) => {
            let (base, _) = split_internal_name(x);
            push_unique(seen.entry(base.to_string()).or_default(), x);
        }
        Term::Pi(x, a, b) | Term::Lam(x, a, b) => {
            collect_names(a, seen);
            let (base, _) = split_internal_name(x);
            push_unique(seen.entry(base.to_string()).or_default(), x);
            collect_names(b, seen);
        }
        Term::App(f, a) => {
            collect_names(f, seen);
            collect_names(a, seen);
        }
        Term::Succ(n) => collect_names(n, seen),
        Term::NatRec(p, b, s, n) => {
            collect_names(p, seen);
            collect_names(b, seen);
            collect_names(s, seen);
            collect_names(n, seen);
        }
        Term::Eq(a, x, y) => {
            collect_names(a, seen);
            collect_names(x, seen);
            collect_names(y, seen);
        }
        Term::Refl(a, x) => {
            collect_names(a, seen);
            collect_names(x, seen);
        }
        Term::EqRec(a, x, p, px, y, eq) => {
            collect_names(a, seen);
            collect_names(x, seen);
            collect_names(p, seen);
            collect_names(px, seen);
            collect_names(y, seen);
            collect_names(eq, seen);
        }
    }
}

fn build_display_map(terms: &[&Term]) -> HashMap<String, String> {
    let mut seen: HashMap<String, Vec<String>> = HashMap::new();
    for t in terms {
        collect_names(t, &mut seen);
    }
    let mut map = HashMap::new();
    for (base, variants) in seen {
        if variants.len() == 1 {
            map.insert(variants[0].clone(), base);
        } else {
            let mut idx = 1usize;
            for v in variants {
                if !split_internal_name(&v).1 {
                    map.insert(v, base.clone());
                } else {
                    map.insert(v, format!("{}#{}", base, idx));
                    idx += 1;
                }
            }
        }
    }
    map
}

fn is_non_dep_arrow(x: &str, b: &Term) -> bool {
    if split_internal_name(x).0 != "_" {
        return false;
    }
    let mut fv = HashSet::new();
    free_vars(b, &mut fv);
    !fv.contains(x)
}

fn as_nat_literal(t: &Term) -> Option<usize> {
    let mut n = 0usize;
    let mut cur = t;
    loop {
        match cur {
            Term::Zero => return Some(n),
            Term::Succ(inner) => {
                n = n.checked_add(1)?;
                cur = inner.as_ref();
            }
            _ => return None,
        }
    }
}

fn format_term(t: &Term, map: &HashMap<String, String>) -> String {
    let disp = |x: &str| -> String {
        map.get(x)
            .cloned()
            .unwrap_or_else(|| split_internal_name(x).0.to_string())
    };
    match t {
        Term::Type(u) => format!("(Type {})", u),
        Term::Nat => "Nat".to_string(),
        Term::Zero => "0".to_string(),
        Term::Var(x) => disp(x),
        Term::Succ(inner) => {
            if let Some(n) = as_nat_literal(t) {
                n.to_string()
            } else {
                format!("(Succ {})", format_term(inner, map))
            }
        }
        Term::Pi(x, a, b) => {
            if is_non_dep_arrow(x, b) {
                let mut parts = vec![format_term(a, map)];
                let mut cur = b.as_ref();
                while let Term::Pi(x2, a2, b2) = cur {
                    if is_non_dep_arrow(x2, b2) {
                        parts.push(format_term(a2, map));
                        cur = b2.as_ref();
                    } else {
                        break;
                    }
                }
                parts.push(format_term(cur, map));
                format!("(-> {})", parts.join(" "))
            } else {
                format!("(Pi {} {} {})", disp(x), format_term(a, map), format_term(b, map))
            }
        }
        Term::Lam(x, a, b) => {
            format!("(Lam {} {} {})", disp(x), format_term(a, map), format_term(b, map))
        }
        Term::App(f, a) => {
            let mut args = vec![a.as_ref()];
            let mut head = f.as_ref();
            while let Term::App(f2, a2) = head {
                args.push(a2.as_ref());
                head = f2.as_ref();
            }
            args.reverse();
            let mut s = format!("(App {}", format_term(head, map));
            for arg in args {
                s.push(' ');
                s.push_str(&format_term(arg, map));
            }
            s.push(')');
            s
        }
        Term::NatRec(p, b, s, n) => format!(
            "(NatRec {} {} {} {})",
            format_term(p, map), format_term(b, map), format_term(s, map), format_term(n, map)
        ),
        Term::Eq(a, x, y) => format!(
            "(Eq {} {} {})",
            format_term(a, map), format_term(x, map), format_term(y, map)
        ),
        Term::Refl(a, x) => format!("(Refl {} {})", format_term(a, map), format_term(x, map)),
        Term::EqRec(a, x, p, px, y, eq) => format!(
            "(EqRec {} {} {} {} {} {})",
            format_term(a, map), format_term(x, map), format_term(p, map),
            format_term(px, map), format_term(y, map), format_term(eq, map)
        ),
    }
}

// Display-only normalization for "(normalizes to: ...)" hints in error messages. It never
// affects acceptance. Every reduction step costs fuel, every term it builds or inspects must
// stay within HINT_MAX_NODES nodes, and the whole result within the same node budget; when a
// limit is hit the hint is dropped (an exponential blow-up or a long Succ chain must not turn
// a quick REJECTED into a hang, OOM or stack overflow).
const NORMALIZE_FUEL: usize = 10_000;
const HINT_MAX_NODES: usize = 1_000;

struct Budget {
    fuel: usize,
    nodes: usize,
    aborted: bool,
}

/// true iff `t` has at most `limit` nodes (stops counting as soon as the limit is passed;
/// recursion depth is at most `limit`).
fn size_le(t: &Term, limit: usize) -> bool {
    fn go(t: &Term, left: &mut usize) -> bool {
        if *left == 0 {
            return false;
        }
        *left -= 1;
        match t {
            Term::Type(_) | Term::Nat | Term::Zero | Term::Var(_) => true,
            Term::Succ(a) => go(a, left),
            Term::Pi(_, a, b) | Term::Lam(_, a, b) | Term::App(a, b) | Term::Refl(a, b) => go(a, left) && go(b, left),
            Term::Eq(a, x, y) => go(a, left) && go(x, left) && go(y, left),
            Term::NatRec(p, b, s, n) => go(p, left) && go(b, left) && go(s, left) && go(n, left),
            Term::EqRec(a, x, p, px, y, e) => {
                go(a, left) && go(x, left) && go(p, left) && go(px, left) && go(y, left) && go(e, left)
            }
        }
    }
    let mut left = limit;
    go(t, &mut left)
}

/// Spend one reduction step on producing `next`; abort the hint if it is too large.
fn hint_step(next: Term, b: &mut Budget) -> Option<Term> {
    if b.fuel == 0 || b.aborted {
        return None;
    }
    b.fuel -= 1;
    if !size_le(&next, HINT_MAX_NODES) {
        b.aborted = true;
        return None;
    }
    Some(next)
}

fn whnf_hint(t: &Term, defs: &HashMap<String, Term>, c: &mut usize, b: &mut Budget) -> Term {
    if b.fuel == 0 || b.aborted {
        return t.clone();
    }
    match t {
        Term::Var(x) => match defs.get(x) {
            Some(d) => match hint_step(d.clone(), b) {
                Some(d) => whnf_hint(&d, defs, c, b),
                None => t.clone(),
            },
            None => t.clone(),
        },
        Term::App(f, a) => match whnf_hint(f, defs, c, b) {
            Term::Lam(x, _, body) if b.fuel > 0 && !b.aborted => match hint_step(subst(&body, &x, a, c), b) {
                Some(r) => whnf_hint(&r, defs, c, b),
                None => t.clone(),
            },
            f2 => Term::App(Box::new(f2), a.clone()),
        },
        Term::NatRec(p, z, s, n) => match whnf_hint(n, defs, c, b) {
            Term::Zero if b.fuel > 0 && !b.aborted => match hint_step((**z).clone(), b) {
                Some(r) => whnf_hint(&r, defs, c, b),
                None => t.clone(),
            },
            Term::Succ(k) if b.fuel > 0 && !b.aborted => {
                let rec = Term::NatRec(p.clone(), z.clone(), s.clone(), k.clone());
                let step = Term::App(Box::new(Term::App(s.clone(), k)), Box::new(rec));
                match hint_step(step, b) {
                    Some(r) => whnf_hint(&r, defs, c, b),
                    None => t.clone(),
                }
            }
            n2 => Term::NatRec(p.clone(), z.clone(), s.clone(), Box::new(n2)),
        },
        Term::EqRec(a, x, p, px, y, eq) => match whnf_hint(eq, defs, c, b) {
            Term::Refl(_, _) if b.fuel > 0 && !b.aborted => match hint_step((**px).clone(), b) {
                Some(r) => whnf_hint(&r, defs, c, b),
                None => t.clone(),
            },
            eq2 => Term::EqRec(a.clone(), x.clone(), p.clone(), px.clone(), y.clone(), Box::new(eq2)),
        },
        _ => t.clone(),
    }
}

fn normalize_hint(t: &Term, defs: &HashMap<String, Term>, c: &mut usize, b: &mut Budget) -> Term {
    if b.aborted {
        return t.clone();
    }
    if b.nodes == 0 {
        b.aborted = true;
        return t.clone();
    }
    b.nodes -= 1;
    let w = whnf_hint(t, defs, c, b);
    if b.fuel == 0 || b.aborted {
        return w;
    }
    let mut n = |x: &Term, b: &mut Budget| Box::new(normalize_hint(x, defs, c, b));
    match w {
        Term::Type(_) | Term::Nat | Term::Zero | Term::Var(_) => w,
        Term::Succ(a) => Term::Succ(n(&a, b)),
        Term::Pi(x, a, body) => { let a2 = n(&a, b); Term::Pi(x, a2, n(&body, b)) }
        Term::Lam(x, a, body) => { let a2 = n(&a, b); Term::Lam(x, a2, n(&body, b)) }
        Term::App(f, a) => { let f2 = n(&f, b); Term::App(f2, n(&a, b)) }
        Term::NatRec(p, z, s, k) => {
            let (p2, z2, s2) = (n(&p, b), n(&z, b), n(&s, b));
            Term::NatRec(p2, z2, s2, n(&k, b))
        }
        Term::Eq(a, x, y) => { let (a2, x2) = (n(&a, b), n(&x, b)); Term::Eq(a2, x2, n(&y, b)) }
        Term::Refl(a, x) => { let a2 = n(&a, b); Term::Refl(a2, n(&x, b)) }
        Term::EqRec(a, x, p, px, y, e) => {
            let (a2, x2, p2, px2, y2) = (n(&a, b), n(&x, b), n(&p, b), n(&px, b), n(&y, b));
            Term::EqRec(a2, x2, p2, px2, y2, n(&e, b))
        }
    }
}

/// The "(normalizes to: ...)" / "(partially normalized: ...)" line for `t`, or "" when the
/// term does not reduce, or the hint would exceed its budget.
fn reduction_hint(t: &Term, shown: &str, defs: &HashMap<String, Term>, c: &mut usize) -> String {
    if !size_le(t, HINT_MAX_NODES) {
        return String::new();
    }
    let mut b = Budget { fuel: NORMALIZE_FUEL, nodes: HINT_MAX_NODES, aborted: false };
    let n = normalize_hint(t, defs, c, &mut b);
    if b.aborted || !size_le(&n, HINT_MAX_NODES) {
        return String::new();
    }
    let s = pretty_single(&n);
    if s == shown {
        String::new()
    } else if b.fuel == 0 {
        format!("\n            (partially normalized: {})", s)
    } else {
        format!("\n            (normalizes to: {})", s)
    }
}

fn pretty_single(t: &Term) -> String {
    let map = build_display_map(&[t]);
    format_term(t, &map)
}

fn infer(t: &Term, ctx: &HashMap<String, Term>, defs: &HashMap<String, Term>, c: &mut usize) -> Result<Term, String> {
    match t {
        Term::Type(u) => u.checked_add(1).map(Term::Type).ok_or_else(|| "Universe level overflow".to_string()),
        Term::Nat => Ok(Term::Type(0)),
        Term::Zero => Ok(Term::Nat),
        Term::Var(x) => ctx.get(x).cloned().ok_or_else(|| format!("Unbound var: {}", split_internal_name(x).0)),
        Term::Succ(n) => {
            let mut cur = n.as_ref();
            while let Term::Succ(inner) = cur {
                cur = inner.as_ref();
            }
            check(cur, &Term::Nat, ctx, defs, c)?;
            Ok(Term::Nat)
        }
        Term::Pi(x, a, b) => {
            let u1 = expect_type(a, ctx, defs, c)?;
            let mut ctx2 = ctx.clone();
            ctx2.insert(x.clone(), (**a).clone());
            let u2 = expect_type(b, &ctx2, defs, c)?;
            Ok(Term::Type(u1.max(u2)))
        }
        Term::Lam(x, a, body) => {
            expect_type(a, ctx, defs, c)?;
            let mut ctx2 = ctx.clone();
            ctx2.insert(x.clone(), (**a).clone());
            let b = infer(body, &ctx2, defs, c)?;
            Ok(Term::Pi(x.clone(), a.clone(), Box::new(b)))
        }
        Term::App(f, a) => match whnf(&infer(f, ctx, defs, c)?, defs, c) {
            Term::Pi(x, dom, cod) => {
                check(a, &dom, ctx, defs, c)?;
                Ok(subst(&cod, &x, a, c))
            }
            other => Err(format!("Expected Pi type in App, got {}", pretty_single(&other))),
        },
        Term::NatRec(p, base, step, n) => {
            let p_ty = whnf(&infer(p, ctx, defs, c)?, defs, c);
            match &p_ty {
                Term::Pi(_, dom, cod) if def_eq(dom, &Term::Nat, defs, c) => match whnf(cod, defs, c) {
                    Term::Type(_) => {}
                    other => return Err(format!("NatRec motive must return Type, got {}", pretty_single(&other))),
                },
                other => return Err(format!("NatRec motive must have type Nat -> Type u, got {}", pretty_single(other))),
            };
            check(base, &Term::App(p.clone(), Box::new(Term::Zero)), ctx, defs, c)?;
            // Binder names must not capture free variables of the motive `p`.
            *c += 1;
            let k = format!("_k;{}", *c);
            let ih = format!("_ih;{}", *c);
            let step_ty = Term::Pi(
                k.clone(), Box::new(Term::Nat),
                Box::new(Term::Pi(
                    ih, Box::new(Term::App(p.clone(), Box::new(Term::Var(k.clone())))),
                    Box::new(Term::App(p.clone(), Box::new(Term::Succ(Box::new(Term::Var(k)))))),
                )),
            );
            check(step, &step_ty, ctx, defs, c)?;
            check(n, &Term::Nat, ctx, defs, c)?;
            Ok(Term::App(p.clone(), n.clone()))
        }
        Term::Eq(a, x, y) => {
            let u = expect_type(a, ctx, defs, c)?;
            check(x, a, ctx, defs, c)?;
            check(y, a, ctx, defs, c)?;
            Ok(Term::Type(u))
        }
        Term::Refl(a, x) => {
            expect_type(a, ctx, defs, c)?;
            check(x, a, ctx, defs, c)?;
            Ok(Term::Eq(a.clone(), x.clone(), x.clone()))
        }
        Term::EqRec(a, x, p, px, y, eq) => {
            expect_type(a, ctx, defs, c)?;
            check(x, a, ctx, defs, c)?;
            check(y, a, ctx, defs, c)?;
            match &whnf(&infer(p, ctx, defs, c)?, defs, c) {
                Term::Pi(_, dom, cod) if def_eq(dom, a, defs, c) => match whnf(cod, defs, c) {
                    Term::Type(_) => {}
                    other @ Term::Pi(..) => {
                        return Err(format!(
                            "EqRec motive must return Type, got {} (EqRec takes a 1-argument motive `(Lam z {} <Type>)`, not a path argument)",
                            pretty_single(&other),
                            pretty_single(a),
                        ));
                    }
                    other => {
                        return Err(format!(
                            "EqRec motive must return Type, got {} (expected `(-> {} (Type u))`)",
                            pretty_single(&other),
                            pretty_single(a),
                        ));
                    }
                },
                other => {
                    return Err(format!(
                        "EqRec motive must have type A -> Type u (expected domain {}, got {})",
                        pretty_single(a),
                        pretty_single(other),
                    ));
                }
            }
            check(px, &Term::App(p.clone(), x.clone()), ctx, defs, c)?;
            check(eq, &Term::Eq(a.clone(), x.clone(), y.clone()), ctx, defs, c)?;
            Ok(Term::App(p.clone(), y.clone()))
        }
    }
}

fn expect_type(t: &Term, ctx: &HashMap<String, Term>, defs: &HashMap<String, Term>, c: &mut usize) -> Result<usize, String> {
    match whnf(&infer(t, ctx, defs, c)?, defs, c) {
        Term::Type(u) => Ok(u),
        other => Err(format!("Expected Type, got {}", pretty_single(&other))),
    }
}

fn check(t: &Term, expected: &Term, ctx: &HashMap<String, Term>, defs: &HashMap<String, Term>, c: &mut usize) -> Result<(), String> {
    let actual = infer(t, ctx, defs, c)?;
    if def_eq(&actual, expected, defs, c) {
        Ok(())
    } else {
        let exp_s = pretty_single(expected);
        let act_s = pretty_single(&actual);
        let exp_hint = reduction_hint(expected, &exp_s, defs, c);
        let act_hint = reduction_hint(&actual, &act_s, defs, c);
        // Each line is numbered on its own: `x#1` on one line need not be `x#1` on the other.
        Err(format!(
            "Type mismatch:\n  expected: {}{}\n  actual:   {}{}",
            exp_s, exp_hint, act_s, act_hint,
        ))
    }
}

/// The caller-facing protocol, answered by `xiryu-tt --protocol` (a proof file literally named
/// `--protocol` is passed as `./--protocol`).
const PROTOCOL: &str = "xiryu-tt protocol 2";

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() == 2 && args[1] == "--protocol" {
        println!("{}", PROTOCOL);
        process::exit(0);
    }
    if args.len() != 2 {
        eprintln!("Usage: xiryu-tt <proof.xrytt>");
        eprintln!("       xiryu-tt --protocol");
        process::exit(2);
    }
    let src = fs::read_to_string(&args[1]).unwrap_or_else(|e| { eprintln!("{}", e); process::exit(2); });
    let tokens = tokenize(&src);
    let mut pos = 0;
    let mut ctx = HashMap::new();
    let mut defs = HashMap::new();
    let mut counter = 0;

    while pos < tokens.len() {
        if tokens[pos] != "(" || tokens.get(pos + 1).map(|s| s.as_str()) != Some("def") {
            eprintln!("Expected (def name type term)");
            process::exit(1);
        }
        pos += 2;
        let name = match tokens.get(pos).map(|s| s.as_str()) {
            Some(n) if n != "(" && n != ")" && !n.chars().all(|c| c.is_ascii_digit()) => n.to_string(),
            _ => {
                eprintln!("Expected (def name type term)");
                process::exit(1);
            }
        };
        pos += 1;
        let ty = parse_term(&tokens, &mut pos).unwrap_or_else(|e| { eprintln!("Parse error: {}", e); process::exit(1); });
        let body = parse_term(&tokens, &mut pos).unwrap_or_else(|e| { eprintln!("Parse error: {}", e); process::exit(1); });
        let ty = rename_binders(&ty, &HashMap::new(), &mut counter);
        let body = rename_binders(&body, &HashMap::new(), &mut counter);
        if tokens.get(pos).map(|s| s.as_str()) != Some(")") {
            eprintln!("Expected ')' after def");
            process::exit(1);
        }
        pos += 1;

        if ctx.contains_key(&name) {
            // Redefinition would silently change the meaning of earlier theorem statements.
            eprintln!("REJECTED [{}]: duplicate definition", name);
            process::exit(1);
        }
        if let Err(e) = expect_type(&ty, &ctx, &defs, &mut counter).and_then(|_| check(&body, &ty, &ctx, &defs, &mut counter)) {
            eprintln!("REJECTED [{}]: {}", name, e);
            process::exit(1);
        }
        println!("QED [{}]", name);
        ctx.insert(name.clone(), ty);
        defs.insert(name, body);
    }
    println!("VERIFIED (ALL THEOREMS QED)");
}
