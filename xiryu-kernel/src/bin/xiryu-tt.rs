use std::collections::HashMap;
#[cfg(not(kani))]
use std::collections::HashSet;
use std::env;
use std::fs;
use std::process;

/// Name-keyed map for contexts, definitions and binder scopes. Normal builds use `HashMap`;
/// under Kani it is an association list (`kani_map`), because CBMC cannot finish SipHash /
/// B-tree code (the Kani harnesses therefore verify the checker logic over that map model,
/// not `HashMap` itself).
#[cfg(not(kani))]
type Map<V> = HashMap<String, V>;
#[cfg(not(kani))]
type NameSet = HashSet<String>;
#[cfg(kani)]
type Map<V> = kani_map::VecMap<V>;
#[cfg(kani)]
type NameSet = kani_map::VecSet;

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
fn rename_binders(t: &Term, scope: &Map<String>, c: &mut usize) -> Term {
    let r = |t: &Term, c: &mut usize| Box::new(rename_binders(t, scope, c));
    match t {
        Term::Type(u) => Term::Type(*u),
        Term::Nat => Term::Nat,
        Term::Zero => Term::Zero,
        Term::Var(x) => Term::Var(scope.get(x).cloned().unwrap_or_else(|| x.clone())),
        Term::Pi(x, a, b) | Term::Lam(x, a, b) => {
            let a2 = r(a, c);
            let nx = fresh_name(x, fresh(c));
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

/// Next value of the shared fresh-name counter (used by `rename_binders`, `subst`, `def_eq`
/// and the `NatRec` step type). Fail-closed: the counter never wraps. If it would overflow,
/// two binders could receive the same generated name (capture), so the checker stops with
/// an internal error and exit code 2 (no verdict: an internal limit, not a rejected proof)
/// instead of continuing.
fn fresh(c: &mut usize) -> usize {
    match next_fresh(*c) {
        Some(n) => {
            *c = n;
            n
        }
        None => {
            eprintln!("ERROR: internal error: fresh-name counter overflow (no verdict)");
            process::exit(2);
        }
    }
}

/// The generated name `base;n`. `;` starts a comment in the surface syntax, so no user token
/// can equal a generated name.
fn fresh_name(base: &str, n: usize) -> String {
    format!("{};{}", base, n)
}

/// The successor of the counter value, or `None` on overflow.
fn next_fresh(c: usize) -> Option<usize> {
    c.checked_add(1)
}

fn free_vars(t: &Term, out: &mut NameSet) {
    match t {
        Term::Type(_) | Term::Nat | Term::Zero => {}
        Term::Var(x) => { out.insert(x.clone()); }
        Term::Pi(x, a, b) | Term::Lam(x, a, b) => {
            free_vars(a, out);
            let mut inner = NameSet::new();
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
            let mut fv = NameSet::new();
            free_vars(val, &mut fv);
            if fv.contains(x) {
                let nx = fresh_name(x, fresh(counter));
                let b_ren = subst(b, x, &Term::Var(nx.clone()), counter);
                Term::Pi(nx, a2, Box::new(subst(&b_ren, var, val, counter)))
            } else {
                Term::Pi(x.clone(), a2, Box::new(subst(b, var, val, counter)))
            }
        }
        Term::Lam(x, a, b) => {
            let a2 = Box::new(subst(a, var, val, counter));
            if x == var { return Term::Lam(x.clone(), a2, b.clone()); }
            let mut fv = NameSet::new();
            free_vars(val, &mut fv);
            if fv.contains(x) {
                let nx = fresh_name(x, fresh(counter));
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

fn whnf(t: &Term, defs: &Map<Term>, c: &mut usize) -> Term {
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

fn def_eq(t1: &Term, t2: &Term, defs: &Map<Term>, c: &mut usize) -> bool {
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
            let fv = Term::Var(fresh_name("_eq", fresh(c)));
            let nb1 = subst(b1, x1, &fv, c);
            let nb2 = subst(b2, x2, &fv, c);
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
    let mut fv = NameSet::new();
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

fn whnf_hint(t: &Term, defs: &Map<Term>, c: &mut usize, b: &mut Budget) -> Term {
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

fn normalize_hint(t: &Term, defs: &Map<Term>, c: &mut usize, b: &mut Budget) -> Term {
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
fn reduction_hint(t: &Term, shown: &str, defs: &Map<Term>, c: &mut usize) -> String {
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

fn infer(t: &Term, ctx: &Map<Term>, defs: &Map<Term>, c: &mut usize) -> Result<Term, String> {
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
            let n_fresh = fresh(c);
            let k = fresh_name("_k", n_fresh);
            let ih = fresh_name("_ih", n_fresh);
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

fn expect_type(t: &Term, ctx: &Map<Term>, defs: &Map<Term>, c: &mut usize) -> Result<usize, String> {
    match whnf(&infer(t, ctx, defs, c)?, defs, c) {
        Term::Type(u) => Ok(u),
        other => Err(format!("Expected Type, got {}", pretty_single(&other))),
    }
}

fn check(t: &Term, expected: &Term, ctx: &Map<Term>, defs: &Map<Term>, c: &mut usize) -> Result<(), String> {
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
    let mut ctx = Map::new();
    let mut defs = Map::new();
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
        let ty = rename_binders(&ty, &Map::new(), &mut counter);
        let body = rename_binders(&body, &Map::new(), &mut counter);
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
    if tokens.is_empty() {
        // No def was checked (empty, whitespace- or comment-only input; with any token the loop
        // above either exited or checked at least one def): an empty proof is not evidence of
        // anything, so stop without a verdict instead of claiming VERIFIED (issue #74).
        eprintln!("ERROR: no definitions to check (no verdict)");
        process::exit(2);
    }
    println!("VERIFIED (ALL THEOREMS QED)");
}

/// Association-list stand-ins for `HashMap<String, V>` / `HashSet<String>`, used only under
/// Kani (same observable map/set semantics for the operations the checker uses: keys unique,
/// `insert` overwrites, lookup by name).
#[cfg(kani)]
mod kani_map {
    #[derive(Clone, Debug)]
    pub struct VecMap<V>(Vec<(String, V)>);

    impl<V> VecMap<V> {
        pub fn new() -> Self {
            VecMap(Vec::new())
        }
        #[cfg(any(feature = "kani-unbound-succ", feature = "kani-bounded-terms"))]
        pub(super) fn is_empty(&self) -> bool {
            self.0.is_empty()
        }
        pub fn get(&self, k: &str) -> Option<&V> {
            self.0.iter().find(|(x, _)| x == k).map(|(_, v)| v)
        }
        pub fn contains_key(&self, k: &str) -> bool {
            self.get(k).is_some()
        }
        pub fn insert(&mut self, k: String, v: V) {
            match self.0.iter_mut().find(|(x, _)| *x == k) {
                Some(slot) => slot.1 = v,
                None => self.0.push((k, v)),
            }
        }
    }

    #[derive(Clone, Debug)]
    pub struct VecSet(Vec<String>);

    impl VecSet {
        pub fn new() -> Self {
            VecSet(Vec::new())
        }
        pub fn contains(&self, k: &str) -> bool {
            self.0.iter().any(|x| x == k)
        }
        pub fn insert(&mut self, k: String) {
            if !self.contains(&k) {
                self.0.push(k);
            }
        }
        pub fn remove(&mut self, k: &str) {
            self.0.retain(|x| x != k);
        }
        pub fn extend(&mut self, other: VecSet) {
            for k in other.0 {
                self.insert(k);
            }
        }
    }
}

#[cfg(kani)]
mod kani_proofs {
    //! Bounded (Kani/CBMC) proofs for the dependent-type checker; bounds are stated per harness.
    //!
    //! Cost model (measured): CBMC cannot constant-fold the discriminant of a `Term` read
    //! back from a `Box` (even a concrete one), so every recursive function, derived `Clone`
    //! and drop glue over `Term` explores all match arms (~22 recursive calls per level) down to
    //! the unwind bound. Hence: symbolic terms of depth <= 1, unwind bounds as tight as the
    //! unwinding checks allow, and `mem::forget` on harness-owned terms (drop glue is not the
    //! subject of any claim). See the "bounded soundness" section for earlier attempts.
    //! `prove_unbound_nonempty` guards against any `Term` clone with an unconditional panic.
    //!
    //! Running: `cd xiryu-kernel && cargo kani` runs the default harnesses of both binaries, one
    //! at a time (`Cargo.toml` enables the `stubbing` feature for `kani::stub` via
    //! `[package.metadata.kani]`). One harness:
    //!   cargo kani --bin xiryu-tt --exact --harness kani_proofs::<name>
    //! The two `rename_binders` harnesses use unwind 6 (string comparison and the 2-entry
    //! scope map need more than 2 iterations).
    //!
    //! Default stubs (std / display code only). The optional successor proof also substitutes
    //! the separately verified leaf judgment for `check`, with assertions on every argument.
    //! - `pretty_single` / `reduction_hint` -> "" : they only build the text of an `Err`; every
    //!   `Err` propagates unchanged to a rejection (`?` / `main`); their real code uses `HashMap`.
    //! - `std::fmt::format` -> "" : `core::fmt`'s dynamic dispatch makes CBMC explore every
    //!   `Display`/`Debug` impl (a concrete 2-binder rename did not finish in 180 s). After the
    //!   `fresh_name` refactor every remaining `format!` in infer/check/def_eq/subst only builds
    //!   `Err` text, so this does not change any accept/reject decision.
    //! - `fresh_name` -> `stub_fresh_name`, which builds the same `base;n` string (decimal `n`)
    //!   without `core::fmt`.
    use super::*;

    // ---------------------------------------------------------------- helpers

    fn stub_pretty_single(_t: &Term) -> String {
        String::new()
    }

    fn stub_reduction_hint(_t: &Term, _shown: &str, _defs: &Map<Term>, _c: &mut usize) -> String {
        String::new()
    }

    fn stub_format(_args: std::fmt::Arguments<'_>) -> String {
        String::new()
    }

    /// `base;n` with `n` in decimal, like `format!("{};{}", base, n)`, without `core::fmt`.
    fn stub_fresh_name(base: &str, n: usize) -> String {
        let mut s = String::from(base);
        s.push(';');
        let mut digits = [0u8; 20];
        let mut len = 0;
        let mut m = n;
        loop {
            digits[len] = b'0' + (m % 10) as u8;
            len += 1;
            m /= 10;
            if m == 0 {
                break;
            }
        }
        while len > 0 {
            len -= 1;
            s.push(digits[len] as char);
        }
        s
    }

    /// Stand-in for `std::process::exit` (Kani otherwise reports any call to `exit` as a
    /// failure): checks the exit code is 2 (internal error, no verdict), records that it was
    /// reached, and ends the path, exactly like the real `exit` never returns.
    fn stub_exit(code: i32) -> ! {
        assert!(code == 2, "fail-closed internal-error exit must use code 2");
        kani::cover!(true, "exit(2) reached");
        kani::assume(false);
        unreachable!()
    }

    fn v(x: &str) -> Term {
        Term::Var(x.to_string())
    }

    fn bx(t: Term) -> Box<Term> {
        Box::new(t)
    }

    /// Fixed user names {"x", "y"}.
    fn name(i: usize) -> String {
        if i == 0 { "x".to_string() } else { "y".to_string() }
    }

    /// The 5 leaves: Type 0, Nat, Zero, Var x, Var y.
    const LEAVES: usize = 5;
    fn leaf(i: usize) -> Term {
        match i {
            0 => Term::Type(0),
            1 => Term::Nat,
            2 => Term::Zero,
            3 => v("x"),
            _ => v("y"),
        }
    }

    /// Symbolic leaf: Type 0, Nat, Zero, Var x, Var y.
    fn any_leaf() -> Term {
        let k: usize = kani::any();
        kani::assume(k < LEAVES);
        leaf(k)
    }

    /// Symbolic user name in {x, y}.
    fn any_name() -> String {
        name(if kani::any() { 0 } else { 1 })
    }

    /// Symbolic term of depth <= 1 over ALL constructors: a leaf, or one of Pi / Lam (name in
    /// {x,y}), App, Succ, Refl, Eq, NatRec, EqRec whose children are symbolic leaves.
    fn any_term1() -> Term {
        let k: u8 = kani::any();
        let l = || bx(any_leaf());
        match k {
            0 => Term::Pi(any_name(), l(), l()),
            1 => Term::Lam(any_name(), l(), l()),
            2 => Term::App(l(), l()),
            3 => Term::Succ(l()),
            4 => Term::Refl(l(), l()),
            5 => Term::Eq(l(), l(), l()),
            6 => Term::NatRec(l(), l(), l(), l()),
            7 => Term::EqRec(l(), l(), l(), l(), l(), l()),
            _ => any_leaf(),
        }
    }

    /// Node count of a term of depth <= 1 (non-recursive, so it adds no unwinding cost).
    fn count_nodes1(t: &Term) -> usize {
        1 + match t {
            Term::Type(_) | Term::Nat | Term::Zero | Term::Var(_) => 0,
            Term::Succ(_) => 1,
            Term::Pi(..) | Term::Lam(..) | Term::App(..) | Term::Refl(..) => 2,
            Term::Eq(..) => 3,
            Term::NatRec(..) => 4,
            Term::EqRec(..) => 6,
        }
    }

    // ---------------------------------------------------------------- counters / arithmetic

    /// `fresh` / `next_fresh` for every symbolic starting counter `c: usize` (incl. `usize::MAX`):
    /// below `usize::MAX` the counter advances by exactly 1 and the new value is returned; at
    /// `usize::MAX` `next_fresh` is `None` and `fresh` never returns but calls `exit(2)` (cover
    /// "exit(2) reached" must be SATISFIED), i.e. the counter never wraps and no name is reused.
    #[kani::proof]
    #[kani::stub(std::process::exit, stub_exit)]
    fn prove_fresh_never_wraps() {
        let start: usize = kani::any();
        assert_eq!(next_fresh(start), if start == usize::MAX { None } else { Some(start + 1) });
        let mut c = start;
        let r = fresh(&mut c);
        assert!(start != usize::MAX, "fresh returned at usize::MAX (wrapped)");
        assert!(r == start + 1 && c == r);
        kani::cover!(start == usize::MAX - 1);
    }

    /// `as_nat_literal` on `Succ^n(tail)` for symbolic `n <= 3` and a symbolic leaf `tail`
    /// (Type 0 / Nat / Zero / Var x|y): never panics/overflows; returns `Some(n)` iff `tail` is
    /// `Zero`, else `None`. (Fully symbolic term: as_nat_literal is a loop, not a recursion.)
    #[kani::proof]
    #[kani::unwind(5)]
    fn prove_as_nat_literal() {
        let n: usize = kani::any();
        kani::assume(n <= 3);
        let tail = any_leaf();
        let tail_is_zero = matches!(tail, Term::Zero);
        let mut t = tail;
        for i in 0..3 {
            if i < n {
                t = Term::Succ(Box::new(t));
            }
        }
        assert_eq!(as_nat_literal(&t), if tail_is_zero { Some(n) } else { None });
        std::mem::forget(t); // drop glue over a symbolic Term is not what is being checked
    }

    /// `size_le(t, limit)` for every symbolic term `t` of depth <= 1 (`any_term1`, all
    /// constructors, <= 7 nodes) and a symbolic `limit: usize` (incl. 0 and `usize::MAX`):
    /// never panics/underflows and returns exactly `count_nodes1(t) <= limit` (node count).
    #[kani::proof]
    #[kani::unwind(2)]
    fn prove_size_le_exact() {
        let t = any_term1();
        let limit: usize = kani::any();
        assert_eq!(size_le(&t, limit), count_nodes1(&t) <= limit);
        std::mem::forget(t);
    }

    /// `hint_step` with a symbolic `Budget` (fuel, nodes: any usize incl. 0 and `usize::MAX`;
    /// aborted: any bool) on each of the childless terms Nat, Zero, Var x (concrete roots):
    /// never panics/underflows; returns `Some` iff `fuel > 0 && !aborted`, and then consumes
    /// exactly one unit of fuel and leaves `nodes` / `aborted` unchanged; otherwise the budget
    /// is unchanged. Not covered: the size-abort branch (a term > HINT_MAX_NODES = 1000 nodes
    /// is far beyond CBMC here; the depth-1 version over all constructors ran out of memory at
    /// 25 GB, 2.8M SSA steps).
    #[kani::proof]
    #[kani::unwind(2)]
    fn prove_hint_step_budget() {
        let fuel: usize = kani::any();
        let nodes: usize = kani::any();
        let aborted: bool = kani::any();
        let run = |t: Term| {
            let mut b = Budget { fuel, nodes, aborted };
            let r = hint_step(t, &mut b);
            if fuel > 0 && !aborted {
                assert!(r.is_some() && b.fuel == fuel - 1 && b.nodes == nodes && !b.aborted);
            } else {
                assert!(r.is_none() && b.fuel == fuel && b.nodes == nodes && b.aborted == aborted);
            }
            std::mem::forget(r);
        };
        let k: u8 = kani::any();
        match k {
            0 => run(Term::Nat),
            1 => run(Term::Zero),
            _ => run(v("x")),
        }
    }

    // ---------------------------------------------------------------- universes

    /// `infer(Type u)` for every symbolic `u: usize` (incl. `usize::MAX`), empty ctx/defs:
    /// returns exactly `Type(u + 1)` when `u < usize::MAX`, the "Universe level overflow" error
    /// when `u == usize::MAX`, and never panics.
    #[kani::proof]
    #[kani::unwind(2)]
    fn prove_infer_type_universe() {
        let u: usize = kani::any();
        let mut c = 0usize;
        let r = infer(&Term::Type(u), &Map::new(), &Map::new(), &mut c);
        match &r {
            Ok(Term::Type(w)) => {
                assert!(u < usize::MAX && *w == u + 1);
            }
            Ok(_) => panic!("infer(Type u) returned a non-universe"),
            Err(_) => {
                assert!(u == usize::MAX);
            }
        }
        std::mem::forget(r); // merged Ok/Err: drop glue is not what is being checked
    }

    /// No `Type u : Type u`. (a) for every symbolic `u < usize::MAX`, `def_eq(Type(u+1), Type u)`
    /// is false; with `prove_infer_type_universe` and the body of `check` (infer, then def_eq
    /// against the expected type) this gives rejection for every `u`. (b) end-to-end
    /// `check(Type u, Type u)` is rejected for the concrete u in {0, 1, usize::MAX - 1,
    /// usize::MAX}. (A symbolic-u end-to-end `check` did not finish in 170 s: the merged
    /// Ok/Err result makes CBMC explore `Term::clone` over every variant.)
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_type_not_in_itself() {
        let u: usize = kani::any();
        kani::assume(u < usize::MAX);
        let mut c = 0usize;
        assert!(!def_eq(&Term::Type(u + 1), &Term::Type(u), &Map::new(), &mut c));
        let rejected = |w: usize, c: &mut usize| check(&Term::Type(w), &Term::Type(w), &Map::new(), &Map::new(), c).is_err();
        assert!(rejected(0, &mut c));
        assert!(rejected(1, &mut c));
        assert!(rejected(usize::MAX - 1, &mut c));
        assert!(rejected(usize::MAX, &mut c));
    }

    /// Empty context and definitions. Use CBMC path splitting to avoid merging
    /// the inferred universe with the overflow error (TT_MODEL_GAP.md §4).
    #[cfg(feature = "kani-symbolic-universes")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_universe_pair() {
        let u: usize = kani::any();
        let v: usize = kani::any();
        let mut c = 0usize;
        let r = check(&Term::Type(u), &Term::Type(v), &Map::new(), &Map::new(), &mut c);
        assert!(r.is_ok() == (u < usize::MAX && v == u + 1), "wrong universe judgment");
        kani::cover!(r.is_ok());
        kani::cover!(u == v && r.is_err());
        kani::cover!(u == usize::MAX && r.is_err());
        std::mem::forget(r);
    }

    // ---------------------------------------------------------------- binders

    /// Shadowing, concrete: `(Lam x x x)` renamed under an enclosing scope `{x -> "x;0"}`
    /// (i.e. inside an outer binder `x`), counter 0: the new binder name contains ';' and
    /// differs from the outer "x;0"; the DOMAIN `x` (outside the new binder's scope) refers to
    /// the OUTER binder "x;0"; the BODY `x` refers to the NEW (inner) binder.
    /// (The depth-2 version `(Lam x y (Lam x x x))` with an empty scope ran out of memory at
    /// the 25 GB limit with unwind 3.)
    /// Unwind 6: string comparison of generated names needs more than 2 iterations.
    #[kani::proof]
    #[kani::unwind(6)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_rename_binders_shadowing() {
        let t = Term::Lam("x".to_string(), bx(v("x")), bx(v("x")));
        let mut scope = Map::new();
        scope.insert("x".to_string(), "x;0".to_string());
        let mut c = 0usize;
        let r = rename_binders(&t, &scope, &mut c);
        match &r {
            Term::Lam(n, dom, body) => {
                assert!(n.contains(';') && n != "x;0");
                assert!(matches!(dom.as_ref(), Term::Var(s) if s == "x;0"));
                assert!(matches!(body.as_ref(), Term::Var(s) if s == n));
            }
            _ => panic!("shape changed"),
        }
        std::mem::forget(r);
        std::mem::forget(t);
    }

    /// `rename_binders` on `(Lam n (Var d) (Var b))` for every choice of names n, d, b in
    /// {x, y} (8 terms; `Pi` takes the same match arm), under an enclosing scope
    /// `{x -> "x;0"}` (an outer binder `x`; `y` is free), counter 0: the shape is preserved,
    /// the new binder gets a generated name containing ';' distinct from "x;0", the domain
    /// refers to the OUTER scope (x -> "x;0", y stays free), the body refers to the innermost
    /// binder (the new one when b == n, shadowing the outer x; else as in the outer scope), and
    /// free `y` is never captured. (Depth-1 terms over Nat/Var x/Var y with symbolic root
    /// children ran out of memory at 25 GB, 4.5M SSA steps.)
    #[kani::proof]
    #[kani::unwind(6)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_rename_binders_bounded() {
        let (n, d, b) = (any_name(), any_name(), any_name());
        let t = Term::Lam(n.clone(), bx(Term::Var(d.clone())), bx(Term::Var(b.clone())));
        let mut scope = Map::new();
        scope.insert("x".to_string(), "x;0".to_string());
        let mut c = 0usize;
        let r = rename_binders(&t, &scope, &mut c);
        // Expected meaning: the outer scope maps x -> "x;0"; y is free.
        let outer = |s: &str| if s == "x" { "x;0".to_string() } else { s.to_string() };
        match &r {
            Term::Lam(nn, dom, body) => {
                assert!(nn.contains(';') && nn != "x;0", "binder name not fresh");
                assert!(matches!(dom.as_ref(), Term::Var(s) if *s == outer(&d)), "domain not resolved in the outer scope");
                let expect_body = if b == n { nn.clone() } else { outer(&b) };
                assert!(matches!(body.as_ref(), Term::Var(s) if *s == expect_body), "body not bound to its innermost binder");
            }
            _ => panic!("rename_binders changed the term's shape"),
        }
        std::mem::forget(r);
        std::mem::forget(t);
    }

    /// Real check -> infer. With the formatting stub, the error string is empty.
    #[cfg(feature = "kani-unbound-succ")]
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_unbound_leaf() {
        let t = Term::Var(any_name());
        let mut c = 0;
        let r = check(&t, &Term::Nat, &Map::new(), &Map::new(), &mut c);
        assert!(matches!(&r, Err(e) if e.is_empty()), "wrong leaf judgment");
        assert!(c == 0, "fresh counter changed");
        kani::cover!(matches!(&t, Term::Var(s) if s == "x") && r.is_err());
        kani::cover!(matches!(&t, Term::Var(s) if s == "y") && r.is_err());
        std::mem::forget(t);
    }

    /// Match exactly the input domain and observable result of prove_unbound_leaf.
    /// A call outside that domain must fail verification.
    #[cfg(feature = "kani-unbound-succ")]
    fn unbound_leaf(t: &Term, expected: &Term, ctx: &Map<Term>, defs: &Map<Term>, c: &mut usize) -> Result<(), String> {
        assert!(matches!(t, Term::Var(s) if s == "x" || s == "y"));
        assert!(matches!(expected, Term::Nat));
        assert!(ctx.is_empty() && defs.is_empty() && *c == 0);
        kani::cover!(matches!(t, Term::Var(s) if s == "x"));
        kani::cover!(matches!(t, Term::Var(s) if s == "y"));
        Err(String::new())
    }

    /// Real infer on Succ^n(Var x/y), using the leaf judgment above. Run both proofs.
    #[cfg(feature = "kani-unbound-succ")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    #[kani::stub(crate::check, unbound_leaf)]
    fn prove_unbound_succ() {
        let mut c = 0;
        let depth: u8 = kani::any();
        kani::assume(1 <= depth && depth <= 3);
        let mut inner = Term::Var(any_name());
        if depth >= 2 { inner = Term::Succ(bx(inner)); }
        if depth == 3 { inner = Term::Succ(bx(inner)); }
        let t = Term::Succ(bx(inner));
        let r = infer(&t, &Map::new(), &Map::new(), &mut c);
        assert!(r.is_err(), "unbound successor accepted");
        assert!(c == 0, "fresh counter changed");
        kani::cover!(depth == 1 && r.is_err());
        kani::cover!(depth == 2 && r.is_err());
        kani::cover!(depth == 3 && r.is_err());
        std::mem::forget(r);
        std::mem::forget(t);
    }

    // #37: independent checks of the actual operations on bounded inputs.
    // They do not establish the enclosing def_eq(Eq, Eq) or a complete check.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_infer_refl_zero() {
        let p = Term::Refl(bx(Term::Nat), bx(Term::Zero));
        let mut c = 0;
        let r = infer(&p, &Map::new(), &Map::new(), &mut c);
        assert!(matches!(&r, Ok(Term::Eq(a, x, y)) if matches!(**a, Term::Nat)
            && matches!(**x, Term::Zero) && matches!(**y, Term::Zero)), "wrong reflexivity type");
        assert!(c == 0);
        kani::cover!(r.is_ok());
        std::mem::forget(p);
        std::mem::forget(r);
    }

    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_refl_components() {
        let defs = &Map::new();
        let mut c = 0;
        assert!(def_eq(&Term::Nat, &Term::Nat, defs, &mut c));
        assert!(c == 0);
        assert!(def_eq(&Term::Zero, &Term::Zero, defs, &mut c));
        assert!(c == 0);
        let one = Term::Succ(bx(Term::Zero));
        assert!(!def_eq(&Term::Zero, &one, defs, &mut c), "zero equals one");
        assert!(c == 0);
        kani::cover!(c == 0);
        std::mem::forget(one);
    }

    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_whnf_zero_one() {
        let goal = Term::Eq(bx(Term::Nat), bx(Term::Zero), bx(Term::Succ(bx(Term::Zero))));
        let mut c = 0;
        let r = whnf(&goal, &Map::new(), &mut c);
        assert!(matches!(&r, Term::Eq(a, x, y) if matches!(**a, Term::Nat)
            && matches!(**x, Term::Zero)
            && matches!(&**y, Term::Succ(n) if matches!(**n, Term::Zero))), "wrong normal form");
        assert!(c == 0);
        kani::cover!(matches!(r, Term::Eq(..)));
        std::mem::forget(r);
        std::mem::forget(goal);
    }

    /// The scope and counter are those left by an enclosing binder of the same name.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(4)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name)]
    fn prove_pi_shadowing() {
        let x: bool = kani::any();
        let (n, outer, inner) = if x { ("x", "x;1", "x;2") } else { ("y", "y;1", "y;2") };
        let mut scope = Map::new();
        scope.insert(n.to_string(), outer.to_string());
        let t = Term::Pi(n.to_string(), bx(v(n)), bx(v(n)));
        let mut c = 1;
        let r = rename_binders(&t, &scope, &mut c);
        assert!(c == 2, "unexpected fresh counter");
        match &r {
            Term::Pi(m, dom, body) => {
                assert!(m == inner, "wrong fresh name");
                assert!(matches!(&**dom, Term::Var(d) if d == outer), "domain captured");
                assert!(matches!(&**body, Term::Var(b) if b == m), "body escaped");
                kani::cover!(x);
                kani::cover!(!x);
            }
            _ => panic!("binder lost"),
        }
        std::mem::forget(t);
        std::mem::forget(r);
    }

    /// A failed lookup never clones a context entry. Reject *any* Term clone on this path.
    #[cfg(feature = "kani-bounded-terms")]
    fn no_lookup_hit(_: &Term) -> Term {
        panic!("unexpected Term clone on a lookup miss")
    }

    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, no_lookup_hit)]
    fn prove_unbound_nonempty() {
        let x: bool = kani::any();
        let (bound, free) = if x { ("x", "y") } else { ("y", "x") };
        let mut ctx = Map::new();
        ctx.insert(bound.to_string(), Term::Nat);
        let mut defs = Map::new();
        defs.insert(bound.to_string(), Term::Zero);
        assert!(matches!(ctx.get(bound), Some(Term::Nat)));
        assert!(matches!(defs.get(bound), Some(Term::Zero)));
        let t = v(free);
        let mut c = 0;
        let ty = infer(&t, &ctx, &defs, &mut c);
        assert!(ty.is_err(), "free variable inferred");
        assert!(c == 0, "fresh counter changed");
        let r = check(&t, &Term::Nat, &ctx, &defs, &mut c);
        assert!(r.is_err(), "free variable accepted");
        assert!(c == 0, "fresh counter changed");
        kani::cover!(x && r.is_err());
        kani::cover!(!x && r.is_err());
        std::mem::forget(ty);
        std::mem::forget(ctx);
        std::mem::forget(defs);
    }

    // #37 compositional bounded proofs: non-recursive checked Term::clone stub (panics on any
    // unhandled variant so no path can be silently skipped) plus loop-free byte helpers keep
    // CBMC within modest unwind bounds without modifying the checker or VecMap.

    #[cfg(feature = "kani-bounded-terms")]
    fn clone_nat012_nonrec(t: &Term) -> Term {
        match t {
            Term::Nat => Term::Nat,
            Term::Zero => Term::Zero,
            Term::Succ(n) => match n.as_ref() {
                Term::Zero => Term::Succ(bx(Term::Zero)),
                Term::Succ(m) => match m.as_ref() {
                    Term::Zero => Term::Succ(bx(Term::Succ(bx(Term::Zero)))),
                    _ => panic!("unexpected deep Succ in clone_nat012_nonrec"),
                },
                _ => panic!("unexpected Succ child in clone_nat012_nonrec"),
            },
            _ => panic!("unexpected leaf in clone_nat012_nonrec"),
        }
    }

    #[cfg(feature = "kani-bounded-terms")]
    fn stub_clone_bounded(t: &Term) -> Term {
        match t {
            Term::Type(u) => Term::Type(*u),
            Term::Nat => Term::Nat,
            Term::Zero => Term::Zero,
            Term::Succ(_) => clone_nat012_nonrec(t),
            Term::Eq(a, x, y) => Term::Eq(
                bx(clone_nat012_nonrec(a)),
                bx(clone_nat012_nonrec(x)),
                bx(clone_nat012_nonrec(y)),
            ),
            Term::Var(s) => Term::Var(s.clone()),
            _ => panic!("unexpected Term variant in stub_clone_bounded"),
        }
    }

    #[cfg(feature = "kani-bounded-terms")]
    fn stub_fresh_name_small(base: &str, n: usize) -> String {
        match (base, n) {
            ("x", 1) => String::from("x;1"),
            ("x", 2) => String::from("x;2"),
            ("y", 1) => String::from("y;1"),
            ("y", 2) => String::from("y;2"),
            _ => panic!("unexpected fresh_name args in stub_fresh_name_small"),
        }
    }

    #[cfg(feature = "kani-bounded-terms")]
    fn eq_short_name(a: &str, b: &str) -> bool {
        let ab = a.as_bytes();
        let bb = b.as_bytes();
        if ab.len() != bb.len() {
            return false;
        }
        match ab.len() {
            1 => ab[0] == bb[0],
            3 => ab[0] == bb[0] && ab[1] == bb[1] && ab[2] == bb[2],
            _ => panic!("unexpected name length in eq_short_name"),
        }
    }

    /// Real `infer(Var v)` in nonempty `{b : Nat}`, `{b := 0}` for all symbolic `b, v in {x, y}`:
    /// succeeds with `Ok(Nat)` iff `v == b`, rejects with `Err("")` iff `v != b`, counter stays 0.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, stub_clone_bounded)]
    fn prove_infer_var_nonempty() {
        let b_is_x: bool = kani::any();
        let v_is_x: bool = kani::any();
        let bound = if b_is_x { "x" } else { "y" };
        let var = if v_is_x { "x" } else { "y" };
        let mut ctx = Map::new();
        ctx.insert(bound.to_string(), Term::Nat);
        let mut defs = Map::new();
        defs.insert(bound.to_string(), Term::Zero);
        let t = v(var);
        let mut c = 0usize;
        let r = infer(&t, &ctx, &defs, &mut c);
        if b_is_x == v_is_x {
            assert!(matches!(&r, Ok(Term::Nat)), "bound variable failed to infer Nat");
        } else {
            assert!(matches!(&r, Err(e) if e.is_empty()), "unbound variable inferred");
        }
        assert!(c == 0, "fresh counter changed");
        kani::cover!(b_is_x && v_is_x && r.is_ok());
        kani::cover!(!b_is_x && !v_is_x && r.is_ok());
        kani::cover!(b_is_x && !v_is_x && r.is_err());
        kani::cover!(!b_is_x && v_is_x && r.is_err());
        std::mem::forget(r);
        std::mem::forget(t);
        std::mem::forget(ctx);
        std::mem::forget(defs);
    }

    /// Real `def_eq(Nat, Nat)` in nonempty `{b := 0}` for symbolic `b in {x, y}`: true, counter 0.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, stub_clone_bounded)]
    fn prove_def_eq_nat_nonempty() {
        let b_is_x: bool = kani::any();
        let bound = if b_is_x { "x" } else { "y" };
        let mut defs = Map::new();
        defs.insert(bound.to_string(), Term::Zero);
        let mut c = 0usize;
        assert!(def_eq(&Term::Nat, &Term::Nat, &defs, &mut c), "Nat != Nat");
        assert!(c == 0, "fresh counter changed");
        kani::cover!(b_is_x);
        kani::cover!(!b_is_x);
        std::mem::forget(defs);
    }

    /// Exact contract of `prove_infer_var_nonempty` restricted to the bound case `v == b`.
    #[cfg(feature = "kani-bounded-terms")]
    fn stub_infer_bound_var_nonempty(
        t: &Term,
        ctx: &Map<Term>,
        defs: &Map<Term>,
        c: &mut usize,
    ) -> Result<Term, String> {
        assert!(*c == 0);
        let var = match t {
            Term::Var(s) if s == "x" || s == "y" => s.as_str(),
            _ => panic!("unexpected term in stub_infer_bound_var_nonempty"),
        };
        let ok_x = var == "x"
            && matches!(ctx.get("x"), Some(Term::Nat))
            && ctx.get("y").is_none()
            && matches!(defs.get("x"), Some(Term::Zero))
            && defs.get("y").is_none();
        let ok_y = var == "y"
            && matches!(ctx.get("y"), Some(Term::Nat))
            && ctx.get("x").is_none()
            && matches!(defs.get("y"), Some(Term::Zero))
            && defs.get("x").is_none();
        assert!(ok_x || ok_y, "bound var domain violated");
        Ok(Term::Nat)
    }

    /// Exact contract of `prove_def_eq_nat_nonempty`.
    #[cfg(feature = "kani-bounded-terms")]
    fn stub_def_eq_nat_nonempty(t1: &Term, t2: &Term, defs: &Map<Term>, c: &mut usize) -> bool {
        assert!(matches!(t1, Term::Nat) && matches!(t2, Term::Nat) && *c == 0);
        let b_x = matches!(defs.get("x"), Some(Term::Zero)) && defs.get("y").is_none();
        let b_y = matches!(defs.get("y"), Some(Term::Zero)) && defs.get("x").is_none();
        assert!(b_x || b_y, "defs domain violated");
        true
    }

    /// Real `check(Var b, Nat)` in `{b : Nat}`, `{b := 0}` for symbolic `b in {x, y}` using the
    /// verified `infer` and `def_eq` leaves above. Combined with `prove_unbound_nonempty`, this
    /// establishes `check(Var v, Nat)` for all 4 `(b, v) in {x, y}^2`.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::infer, stub_infer_bound_var_nonempty)]
    #[kani::stub(crate::def_eq, stub_def_eq_nat_nonempty)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    fn prove_check_bound_var_nonempty() {
        let b_is_x: bool = kani::any();
        let bound = if b_is_x { "x" } else { "y" };
        let mut ctx = Map::new();
        ctx.insert(bound.to_string(), Term::Nat);
        let mut defs = Map::new();
        defs.insert(bound.to_string(), Term::Zero);
        let t = v(bound);
        let mut c = 0usize;
        let r = check(&t, &Term::Nat, &ctx, &defs, &mut c);
        assert!(r.is_ok(), "bound variable rejected by check");
        assert!(c == 0, "fresh counter changed");
        kani::cover!(b_is_x && r.is_ok());
        kani::cover!(!b_is_x && r.is_ok());
        std::mem::forget(r);
        std::mem::forget(t);
        std::mem::forget(ctx);
        std::mem::forget(defs);
    }

    /// Combined contract of `prove_check_bound_var_nonempty` (`v == b`) and
    /// `prove_unbound_nonempty` (`v != b`) over `{b : Nat}`, `{b := 0}`.
    #[cfg(feature = "kani-bounded-terms")]
    fn stub_check_var_nonempty(
        t: &Term,
        expected: &Term,
        ctx: &Map<Term>,
        defs: &Map<Term>,
        c: &mut usize,
    ) -> Result<(), String> {
        assert!(matches!(expected, Term::Nat) && *c == 0);
        let var = match t {
            Term::Var(s) if s == "x" || s == "y" => s.as_str(),
            _ => panic!("unexpected term in stub_check_var_nonempty"),
        };
        let b_x = matches!(ctx.get("x"), Some(Term::Nat))
            && ctx.get("y").is_none()
            && matches!(defs.get("x"), Some(Term::Zero))
            && defs.get("y").is_none();
        let b_y = matches!(ctx.get("y"), Some(Term::Nat))
            && ctx.get("x").is_none()
            && matches!(defs.get("y"), Some(Term::Zero))
            && defs.get("x").is_none();
        assert!(b_x || b_y, "ctx/defs domain violated");
        if (b_x && var == "x") || (b_y && var == "y") {
            Ok(())
        } else {
            Err(String::new())
        }
    }

    /// Real `infer(Succ^n(Var v))` for `n in {1, 2, 3}` and all symbolic `b, v in {x, y}` in
    /// `{b : Nat}`, `{b := 0}`, using the verified `check(Var v, Nat)` leaf contract above.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::check, stub_check_var_nonempty)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    fn prove_succ_nonempty() {
        let b_is_x: bool = kani::any();
        let v_is_x: bool = kani::any();
        let depth: u8 = kani::any();
        kani::assume(1 <= depth && depth <= 3);
        let bound = if b_is_x { "x" } else { "y" };
        let var = if v_is_x { "x" } else { "y" };
        let mut ctx = Map::new();
        ctx.insert(bound.to_string(), Term::Nat);
        let mut defs = Map::new();
        defs.insert(bound.to_string(), Term::Zero);
        let mut inner = v(var);
        if depth >= 2 {
            inner = Term::Succ(bx(inner));
        }
        if depth == 3 {
            inner = Term::Succ(bx(inner));
        }
        let t = Term::Succ(bx(inner));
        let mut c = 0usize;
        let r = infer(&t, &ctx, &defs, &mut c);
        assert!(r.is_ok() == (b_is_x == v_is_x), "wrong successor judgment in nonempty context");
        if b_is_x == v_is_x {
            assert!(matches!(&r, Ok(Term::Nat)), "expected Nat");
        }
        assert!(c == 0, "fresh counter changed");
        kani::cover!(b_is_x == v_is_x && depth == 1);
        kani::cover!(b_is_x == v_is_x && depth == 3);
        kani::cover!(b_is_x != v_is_x && depth == 3);
        std::mem::forget(r);
        std::mem::forget(t);
        std::mem::forget(ctx);
        std::mem::forget(defs);
    }

    /// Real `whnf(Eq Nat x y)` for all symbolic `x, y in {0, 1}` in empty defs: unchanged, counter 0.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, stub_clone_bounded)]
    fn prove_whnf_eq_sym() {
        let x_one: bool = kani::any();
        let y_one: bool = kani::any();
        let x = if x_one { Term::Succ(bx(Term::Zero)) } else { Term::Zero };
        let y = if y_one { Term::Succ(bx(Term::Zero)) } else { Term::Zero };
        let t = Term::Eq(bx(Term::Nat), bx(x), bx(y));
        let mut c = 0usize;
        let defs = Map::new();
        let r = whnf(&t, &defs, &mut c);
        assert!(c == 0, "fresh counter changed");
        match &r {
            Term::Eq(a, rx, ry) => {
                assert!(matches!(a.as_ref(), Term::Nat), "type changed");
                assert!(
                    matches!(rx.as_ref(), Term::Succ(k) if matches!(k.as_ref(), Term::Zero)) == x_one
                        && matches!(rx.as_ref(), Term::Zero) == !x_one,
                    "left endpoint changed"
                );
                assert!(
                    matches!(ry.as_ref(), Term::Succ(k) if matches!(k.as_ref(), Term::Zero)) == y_one
                        && matches!(ry.as_ref(), Term::Zero) == !y_one,
                    "right endpoint changed"
                );
            }
            _ => panic!("whnf changed Eq head"),
        }
        kani::cover!(!x_one && !y_one);
        kani::cover!(!x_one && y_one);
        kani::cover!(x_one && !y_one);
        kani::cover!(x_one && y_one);
        std::mem::forget(r);
        std::mem::forget(t);
    }

    /// Real `expect_type(Nat)` in empty ctx/defs: returns `Ok(0)`, counter stays 0.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, stub_clone_bounded)]
    fn prove_expect_type_nat() {
        let mut c = 0usize;
        let r = expect_type(&Term::Nat, &Map::new(), &Map::new(), &mut c);
        assert!(matches!(r, Ok(0)), "expect_type(Nat) != Ok(0)");
        assert!(c == 0, "fresh counter changed");
        kani::cover!(matches!(r, Ok(0)));
    }

    /// Real `infer(Zero)` and `check(Zero, Nat)` in empty ctx/defs: `Ok(Nat)` and `Ok(())`, counter 0.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, stub_clone_bounded)]
    fn prove_check_zero_nat() {
        let mut c = 0usize;
        let ty = infer(&Term::Zero, &Map::new(), &Map::new(), &mut c);
        assert!(matches!(&ty, Ok(Term::Nat)) && c == 0, "infer(Zero) != Ok(Nat)");
        let r = check(&Term::Zero, &Term::Nat, &Map::new(), &Map::new(), &mut c);
        assert!(r.is_ok() && c == 0, "check(Zero, Nat) failed");
        kani::cover!(r.is_ok());
        std::mem::forget(ty);
    }

    /// Exact contract of `prove_check_zero_nat`.
    #[cfg(feature = "kani-bounded-terms")]
    fn stub_check_zero_nat(
        t: &Term,
        expected: &Term,
        ctx: &Map<Term>,
        defs: &Map<Term>,
        c: &mut usize,
    ) -> Result<(), String> {
        assert!(matches!(t, Term::Zero) && matches!(expected, Term::Nat));
        assert!(ctx.is_empty() && defs.is_empty() && *c == 0);
        Ok(())
    }

    /// Real `infer(Succ^d(Zero))` for symbolic `d in {1, 2}` using verified `check(Zero, Nat)`.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(3)]
    #[kani::stub(crate::check, stub_check_zero_nat)]
    #[kani::stub(std::fmt::format, stub_format)]
    fn prove_infer_succ_zero() {
        let d: u8 = kani::any();
        kani::assume(d == 1 || d == 2);
        let mut inner = Term::Zero;
        if d == 2 {
            inner = Term::Succ(bx(inner));
        }
        let t = Term::Succ(bx(inner));
        let mut c = 0usize;
        let r = infer(&t, &Map::new(), &Map::new(), &mut c);
        assert!(matches!(&r, Ok(Term::Nat)) && c == 0, "infer(Succ^d(Zero)) != Ok(Nat)");
        kani::cover!(d == 1);
        kani::cover!(d == 2);
        std::mem::forget(r);
        std::mem::forget(t);
    }

    /// Combined contract of `prove_check_zero_nat` (`d == 0`) and `prove_infer_succ_zero` (`d in {1, 2}`).
    #[cfg(feature = "kani-bounded-terms")]
    fn stub_infer_nat_012(
        t: &Term,
        ctx: &Map<Term>,
        defs: &Map<Term>,
        c: &mut usize,
    ) -> Result<Term, String> {
        assert!(ctx.is_empty() && defs.is_empty() && *c == 0);
        assert!(matches!(as_nat_literal(t), Some(0 | 1 | 2)));
        Ok(Term::Nat)
    }

    /// Exact contract of `prove_refl_components` (`def_eq(Nat, Nat) == true`, empty defs, counter 0).
    #[cfg(feature = "kani-bounded-terms")]
    fn stub_def_eq_nat_empty(t1: &Term, t2: &Term, defs: &Map<Term>, c: &mut usize) -> bool {
        assert!(matches!(t1, Term::Nat) && matches!(t2, Term::Nat) && defs.is_empty() && *c == 0);
        true
    }

    /// Real `check(n, Nat)` for symbolic `n in {0, 1, 2}` using verified `infer(n)` and `def_eq(Nat, Nat)`.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(4)]
    #[kani::stub(crate::infer, stub_infer_nat_012)]
    #[kani::stub(crate::def_eq, stub_def_eq_nat_empty)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    fn prove_check_nat_bounded() {
        let d: u8 = kani::any();
        kani::assume(d <= 2);
        let mut n = Term::Zero;
        if d >= 1 {
            n = Term::Succ(bx(n));
        }
        if d == 2 {
            n = Term::Succ(bx(n));
        }
        let mut c = 0usize;
        let r = check(&n, &Term::Nat, &Map::new(), &Map::new(), &mut c);
        assert!(r.is_ok() && c == 0, "check(n, Nat) failed");
        kani::cover!(d == 0);
        kani::cover!(d == 1);
        kani::cover!(d == 2);
        std::mem::forget(n);
    }

    #[cfg(feature = "kani-bounded-terms")]
    fn stub_expect_type_nat(
        t: &Term,
        ctx: &Map<Term>,
        defs: &Map<Term>,
        c: &mut usize,
    ) -> Result<usize, String> {
        assert!(matches!(t, Term::Nat) && ctx.is_empty() && defs.is_empty() && *c == 0);
        Ok(0)
    }

    #[cfg(feature = "kani-bounded-terms")]
    fn stub_check_nat_bounded(
        t: &Term,
        expected: &Term,
        ctx: &Map<Term>,
        defs: &Map<Term>,
        c: &mut usize,
    ) -> Result<(), String> {
        assert!(matches!(expected, Term::Nat) && ctx.is_empty() && defs.is_empty() && *c == 0);
        assert!(matches!(as_nat_literal(t), Some(0 | 1 | 2)));
        Ok(())
    }

    /// Real `infer(Refl Nat n)` for symbolic `n in {0, 1, 2}` (depth <= 3) using verified
    /// `expect_type(Nat)` and `check(n, Nat)`: returns `Ok(Eq Nat n n)`, counter stays 0.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(4)]
    #[kani::stub(crate::expect_type, stub_expect_type_nat)]
    #[kani::stub(crate::check, stub_check_nat_bounded)]
    #[kani::stub(<crate::Term as std::clone::Clone>::clone, stub_clone_bounded)]
    #[kani::stub(std::fmt::format, stub_format)]
    fn prove_infer_refl_bounded() {
        let d: u8 = kani::any();
        kani::assume(d <= 2);
        let mut n = Term::Zero;
        if d >= 1 {
            n = Term::Succ(bx(n));
        }
        if d == 2 {
            n = Term::Succ(bx(n));
        }
        let p = Term::Refl(bx(Term::Nat), bx(n));
        let mut c = 0usize;
        let r = infer(&p, &Map::new(), &Map::new(), &mut c);
        match &r {
            Ok(Term::Eq(a, x, y)) => {
                assert!(matches!(a.as_ref(), Term::Nat), "wrong Refl type");
                assert!(as_nat_literal(x) == Some(d as usize), "wrong left endpoint");
                assert!(as_nat_literal(y) == Some(d as usize), "wrong right endpoint");
            }
            _ => panic!("infer(Refl Nat n) failed"),
        }
        assert!(c == 0, "fresh counter changed");
        kani::cover!(d == 0);
        kani::cover!(d == 1);
        kani::cover!(d == 2);
        std::mem::forget(r);
        std::mem::forget(p);
    }

    /// Real `rename_binders(Lam n2 (Var d) (Var b))` under symbolic enclosing `{n1 -> n1;1}`,
    /// `c = 1`, for all 16 combinations of `(n1, n2, d, b) in {x, y}^4`: domain uses the outer
    /// scope, body uses the innermost binder, fresh name differs from outer, free names stay free.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(4)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name_small)]
    fn prove_rename_lam_shadowing_16() {
        let (n1, n2, d, b) = (any_name(), any_name(), any_name(), any_name());
        let outer = if eq_short_name(&n1, "x") { "x;1" } else { "y;1" };
        let mut scope = Map::new();
        scope.insert(n1.clone(), outer.to_string());
        let t = Term::Lam(n2.clone(), bx(Term::Var(d.clone())), bx(Term::Var(b.clone())));
        let mut c = 1usize;
        let r = rename_binders(&t, &scope, &mut c);
        assert!(c == 2, "unexpected fresh counter");
        match &r {
            Term::Lam(m2, dom, body) => {
                let exp_m2 = if eq_short_name(&n2, "x") { "x;2" } else { "y;2" };
                assert!(eq_short_name(m2, exp_m2), "inner binder did not get fresh ;2 name");
                assert!(!eq_short_name(m2, outer), "binder name collided with outer");
                let exp_d = if eq_short_name(&d, &n1) { outer } else { d.as_str() };
                assert!(matches!(dom.as_ref(), Term::Var(s) if eq_short_name(s, exp_d)), "domain scope wrong");
                let exp_b = if eq_short_name(&b, &n2) {
                    m2.as_str()
                } else if eq_short_name(&b, &n1) {
                    outer
                } else {
                    b.as_str()
                };
                assert!(matches!(body.as_ref(), Term::Var(s) if eq_short_name(s, exp_b)), "body scope wrong");
            }
            _ => panic!("binder lost"),
        }
        kani::cover!(eq_short_name(&n1, &n2) && eq_short_name(&d, &n1) && eq_short_name(&b, &n2));
        kani::cover!(!eq_short_name(&n1, &n2) && eq_short_name(&d, &n1) && eq_short_name(&b, &n1));
        kani::cover!(eq_short_name(&n1, &n2) && !eq_short_name(&d, &n1) && !eq_short_name(&b, &n2));
        std::mem::forget(r);
        std::mem::forget(t);
        std::mem::forget(scope);
    }

    /// Real `rename_binders(Pi n2 (Var d) (Var b))` under symbolic enclosing `{n1 -> n1;1}`,
    /// `c = 1`, for all 16 combinations of `(n1, n2, d, b) in {x, y}^4`.
    #[cfg(feature = "kani-bounded-terms")]
    #[kani::proof]
    #[kani::unwind(4)]
    #[kani::stub(std::fmt::format, stub_format)]
    #[kani::stub(crate::fresh_name, stub_fresh_name_small)]
    fn prove_rename_pi_shadowing_16() {
        let (n1, n2, d, b) = (any_name(), any_name(), any_name(), any_name());
        let outer = if eq_short_name(&n1, "x") { "x;1" } else { "y;1" };
        let mut scope = Map::new();
        scope.insert(n1.clone(), outer.to_string());
        let t = Term::Pi(n2.clone(), bx(Term::Var(d.clone())), bx(Term::Var(b.clone())));
        let mut c = 1usize;
        let r = rename_binders(&t, &scope, &mut c);
        assert!(c == 2, "unexpected fresh counter");
        match &r {
            Term::Pi(m2, dom, body) => {
                let exp_m2 = if eq_short_name(&n2, "x") { "x;2" } else { "y;2" };
                assert!(eq_short_name(m2, exp_m2), "inner binder did not get fresh ;2 name");
                assert!(!eq_short_name(m2, outer), "binder name collided with outer");
                let exp_d = if eq_short_name(&d, &n1) { outer } else { d.as_str() };
                assert!(matches!(dom.as_ref(), Term::Var(s) if eq_short_name(s, exp_d)), "domain scope wrong");
                let exp_b = if eq_short_name(&b, &n2) {
                    m2.as_str()
                } else if eq_short_name(&b, &n1) {
                    outer
                } else {
                    b.as_str()
                };
                assert!(matches!(body.as_ref(), Term::Var(s) if eq_short_name(s, exp_b)), "body scope wrong");
            }
            _ => panic!("binder lost"),
        }
        kani::cover!(eq_short_name(&n1, &n2) && eq_short_name(&d, &n1) && eq_short_name(&b, &n2));
        kani::cover!(!eq_short_name(&n1, &n2) && eq_short_name(&d, &n1) && eq_short_name(&b, &n1));
        kani::cover!(eq_short_name(&n1, &n2) && !eq_short_name(&d, &n1) && !eq_short_name(&b, &n2));
        std::mem::forget(r);
        std::mem::forget(t);
        std::mem::forget(scope);
    }

    // ---------------------------------------------------------------- bounded soundness
    //
    // NOT achieved (measured, 25 GB address-space limit, one harness at a time):
    // - "check never accepts Eq Nat 0 1" over every proof term of depth <= 1 (all
    //   constructors, root constructor split per branch, unwind 2): still in symbolic execution
    //   after 6.5 min / 6.7 GB; abandoned. A fixed candidate set (Refl Nat 0, Refl Nat 1,
    //   hypotheses h : Eq Nat 0 0 / Eq Nat 1 1) at unwind 2 was still exploring `Term::clone`
    //   (>2400 recursive unwindings) after 3 min; abandoned. Any `check` against the boxed goal
    //   clones / compares boxed terms, which hits the cost model in the module doc.
    // - "unbound variable never accepted" over depth-1 terms / over a candidate set with
    //   boxed children: same `Term::clone` blow-up. Even `infer(Var n)` with a context
    //   `{x : Nat}` did not finish in 3 min (cloning a `Term` stored in the context's heap
    //   buffer hits the same blow-up). The optional proof above handles guaranteed misses.

    /// An unbound variable is never accepted: for a symbolic `Var n` (n in {x, y}) in the
    /// empty context with empty defs, `infer` returns `Err`.
    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(crate::pretty_single, stub_pretty_single)]
    #[kani::stub(crate::reduction_hint, stub_reduction_hint)]
    #[kani::stub(std::fmt::format, stub_format)]
    fn prove_unbound_var_rejected() {
        let mut c = 0usize;
        let r = infer(&Term::Var(any_name()), &Map::new(), &Map::new(), &mut c);
        assert!(r.is_err(), "unbound variable accepted");
        std::mem::forget(r);
    }
}

#[cfg(test)]
mod tests {
    //! The fresh-name counter overflow cannot be reached through the CLI (2^64 renamings), so
    //! it is tested here: the test binary re-runs itself to call `fresh` at `usize::MAX` in a
    //! child process (no hook in the checker itself).
    use super::*;
    use std::process::Command;

    const CHILD_ENV: &str = "XIRYU_TT_TEST_FRESH_OVERFLOW_CHILD";

    /// Does something only in the child process started by `fresh_overflow_exits_2`.
    #[test]
    fn fresh_overflow_child() {
        if env::var_os(CHILD_ENV).is_none() {
            return;
        }
        let mut c = usize::MAX;
        let n = fresh(&mut c);
        panic!("fresh returned {n} at usize::MAX instead of exiting");
    }

    /// Below `usize::MAX` the counter advances by one; at `usize::MAX` the process stops with
    /// exit 2 (internal error, no verdict) and an `ERROR:` line, never exit 0/1 or a verdict.
    #[test]
    fn fresh_overflow_exits_2() {
        let mut c = usize::MAX - 1;
        assert_eq!(fresh(&mut c), usize::MAX);
        assert_eq!(c, usize::MAX);
        let out = Command::new(env::current_exe().unwrap())
            .args(["--exact", "tests::fresh_overflow_child", "--nocapture", "--test-threads=1"])
            .env(CHILD_ENV, "1")
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&out.stderr);
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert_eq!(out.status.code(), Some(2), "stdout: {stdout}\nstderr: {stderr}");
        assert!(stderr.contains("ERROR: internal error: fresh-name counter overflow (no verdict)"), "{stderr}");
        assert!(!stderr.contains("REJECTED") && !stdout.contains("VERIFIED") && !stdout.contains("QED"));
    }
}
