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

/// Binder / definition names: any token except the parentheses.
fn parse_name(tokens: &[String], pos: &mut usize) -> Result<String, String> {
    let x = tokens.get(*pos).ok_or("Expected var")?;
    if x == "(" || x == ")" {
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
                "Pi" => {
                    let x = parse_name(tokens, pos)?;
                    let a = parse_term(tokens, pos)?;
                    let b = parse_term(tokens, pos)?;
                    Term::Pi(x, Box::new(a), Box::new(b))
                }
                "Lam" => {
                    let x = parse_name(tokens, pos)?;
                    let a = parse_term(tokens, pos)?;
                    let b = parse_term(tokens, pos)?;
                    Term::Lam(x, Box::new(a), Box::new(b))
                }
                "App" => {
                    let f = parse_term(tokens, pos)?;
                    let a = parse_term(tokens, pos)?;
                    Term::App(Box::new(f), Box::new(a))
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
        other => Ok(Term::Var(other.to_string())),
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
        (Term::Succ(n1), Term::Succ(n2)) => def_eq(n1, n2, defs, c),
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

fn infer(t: &Term, ctx: &HashMap<String, Term>, defs: &HashMap<String, Term>, c: &mut usize) -> Result<Term, String> {
    match t {
        Term::Type(u) => u.checked_add(1).map(Term::Type).ok_or_else(|| "Universe level overflow".to_string()),
        Term::Nat => Ok(Term::Type(0)),
        Term::Zero => Ok(Term::Nat),
        Term::Var(x) => ctx.get(x).cloned().ok_or_else(|| format!("Unbound var: {}", x)),
        Term::Succ(n) => {
            check(n, &Term::Nat, ctx, defs, c)?;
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
            other => Err(format!("Expected Pi type in App, got {:?}", other)),
        },
        Term::NatRec(p, base, step, n) => {
            let p_ty = whnf(&infer(p, ctx, defs, c)?, defs, c);
            match p_ty {
                Term::Pi(_, dom, cod) if def_eq(&dom, &Term::Nat, defs, c) => match whnf(&cod, defs, c) {
                    Term::Type(_) => {}
                    _ => return Err("NatRec motive must return Type".into()),
                },
                _ => return Err("NatRec motive must have type Nat -> Type u".into()),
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
            match whnf(&infer(p, ctx, defs, c)?, defs, c) {
                Term::Pi(_, dom, cod) if def_eq(&dom, a, defs, c) => match whnf(&cod, defs, c) {
                    Term::Type(_) => {}
                    _ => return Err("EqRec motive must return Type".into()),
                },
                _ => return Err("EqRec motive must have type A -> Type u".into()),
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
        other => Err(format!("Expected Type, got {:?}", other)),
    }
}

fn check(t: &Term, expected: &Term, ctx: &HashMap<String, Term>, defs: &HashMap<String, Term>, c: &mut usize) -> Result<(), String> {
    let actual = infer(t, ctx, defs, c)?;
    if def_eq(&actual, expected, defs, c) {
        Ok(())
    } else {
        Err(format!("Type mismatch:\n  expected: {:?}\n  actual:   {:?}", expected, actual))
    }
}

/// The caller-facing protocol, answered by `xiryu-tt --protocol` (a proof file literally named
/// `--protocol` is passed as `./--protocol`).
const PROTOCOL: &str = "xiryu-tt protocol 1";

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
            Some(n) if n != "(" && n != ")" => n.to_string(),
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
