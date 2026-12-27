//! Names shown to users and accepted from them, against the variables and actions of the parsed spec.
use std::collections::{HashMap, HashSet};

use xiryu_decl_ir::{DeclarativeSpec, VarValues};

use super::expr::is_ident;
use super::ConfErr;
use crate::cli::display_name;
use crate::cnf::{Decl, DeclKind, Spec, Val};

/// The finite type of an abstract variable or a ghost.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Target {
    Bool,
    Int(i64, i64),
    /// Names shown per value, and every accepted name with the value it denotes.
    Enum { shown: Vec<String>, accept: Vec<(String, usize)> },
}

impl Target {
    pub fn lookup(&self, name: &str) -> Option<usize> {
        match self {
            Target::Enum { accept, .. } => accept.iter().find(|(n, _)| n == name).map(|a| a.1),
            _ => None,
        }
    }
    pub fn plain_enum(values: Vec<String>) -> Target {
        let accept = values.iter().cloned().enumerate().map(|(i, v)| (v, i)).collect();
        Target::Enum { shown: values, accept }
    }
}

impl std::fmt::Display for Target {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Target::Bool => f.write_str("bool"),
            Target::Int(lo, hi) => write!(f, "int {lo}..{hi}"),
            Target::Enum { shown, .. } => write!(f, "enum {{{}}}", shown.join(", ")),
        }
    }
}

/// A map, set or record field with one key, projected by `object(...)`.
#[derive(Debug, Clone)]
pub struct WholeMap {
    pub name: String,
    /// Key text, declaration index and public cell name.
    pub cells: Vec<(String, usize, String)>,
}

pub struct Names {
    pub vars: Vec<String>,
    pub actions: Vec<String>,
    pub targets: Vec<Target>,
    pub var_in: HashMap<String, usize>,
    pub action_in: HashMap<String, usize>,
    /// Variable names in projection messages: the emitted `.xry` names of a declarative spec.
    pub labels: Vec<String>,
    pub whole: Vec<WholeMap>,
    pub multi: HashSet<String>,
    pub records: HashSet<String>,
}

fn target(d: &Decl) -> Target {
    let int = |v: Option<&Val>| match v {
        Some(Val::Int(i)) => *i,
        _ => 0,
    };
    match d.kind {
        DeclKind::Bool => Target::Bool,
        DeclKind::Int => Target::Int(int(d.values.first()), int(d.values.last())),
        DeclKind::Enum => Target::plain_enum(d.values.iter().map(|v| match v {
            Val::Enum(s) => s.clone(),
            Val::Int(i) => i.to_string(),
            Val::Bool(b) => b.to_string(),
        }).collect()),
    }
}

fn index(names: &[String]) -> HashMap<String, usize> {
    names.iter().cloned().enumerate().map(|(i, n)| (n, i)).collect()
}

fn strings(v: &VarValues) -> Vec<String> {
    match v {
        VarValues::Strings(s) => s.clone(),
        VarValues::Ints(i) => i.iter().map(i64::to_string).collect(),
        VarValues::Empty => vec![],
    }
}

/// `prefix<digits>` after `prefix`, and what follows.
fn number<'a>(s: &'a str, prefix: &str) -> Option<&'a str> {
    let rest = s.strip_prefix(prefix)?;
    let end = rest.find(|c: char| !c.is_ascii_digit()).unwrap_or(rest.len());
    (end > 0).then(|| &rest[end..])
}

/// `name[keys]` or `name[keys].field`.
fn cell(display: &str) -> Option<(&str, &str, Option<&str>)> {
    let (name, rest) = display.split_once('[')?;
    let (keys, tail) = rest.split_once(']')?;
    let field = match tail {
        "" => None,
        _ => Some(tail.strip_prefix('.').filter(|f| is_ident(f))?),
    };
    (is_ident(name) && !keys.is_empty() && !keys.contains('[')).then_some((name, keys, field))
}

impl Names {
    /// Names of an `.xry` spec: map cells and indexed actions by their public names.
    pub fn xry(spec: &Spec) -> Names {
        let public = |n: &str| spec.public_names.get(n).map_or(n, String::as_str).to_owned();
        let vars: Vec<String> = spec.decls.iter().map(|d| public(&d.name)).collect();
        let actions: Vec<String> = spec.actions.iter().map(|a| public(&a.name)).collect();
        let at: HashMap<&str, usize> = spec.decls.iter().enumerate().map(|(i, d)| (d.name.as_str(), i)).collect();
        let (single, multi): (Vec<_>, Vec<_>) = spec.maps.iter().partition(|m| m.arity() == 1);
        let whole = single.into_iter().map(|m| WholeMap {
            name: m.name.clone(),
            cells: m.single_keys().iter().zip(&m.cells).map(|(k, c)| (k.to_string(), at[c.as_str()], public(c))).collect(),
        }).collect();
        Names {
            targets: spec.decls.iter().map(target).collect(),
            var_in: index(&vars),
            action_in: index(&actions),
            labels: vars.clone(),
            vars,
            actions,
            whole,
            multi: multi.into_iter().map(|m| m.name.clone()).collect(),
            records: HashSet::new(),
        }
    }

    /// Names of a declarative spec: domain labels, with the emitted names also accepted.
    pub fn domain(decl: &DeclarativeSpec, spec: &Spec) -> Result<Names, ConfErr> {
        let at: HashMap<&str, usize> = spec.decls.iter().enumerate().map(|(i, d)| (d.name.as_str(), i)).collect();
        let act: HashMap<&str, usize> = spec.actions.iter().enumerate().map(|(i, a)| (a.name.as_str(), i)).collect();
        let eff_decls = decl.effective_decls();
        let eff_actions = decl.effective_action_entries();
        if eff_decls.len() != at.len() || eff_decls.iter().any(|v| !at.contains_key(v.xry_name.as_str())) {
            return ConfErr::fail("declarative variables do not match the emitted `.xry` (no verdict)");
        }
        if eff_actions.len() != act.len() || eff_actions.iter().any(|(xry_name, _, _)| !act.contains_key(xry_name.as_str())) {
            return ConfErr::fail("declarative actions do not match the emitted `.xry` (no verdict)");
        }
        fn add(t: &mut HashMap<String, usize>, key: &str, val: usize, what: &str) -> Result<(), ConfErr> {
            match t.insert(key.to_owned(), val) {
                Some(old) if old != val => ConfErr::fail(format!("--domain: {what} name '{key}' is ambiguous")),
                _ => Ok(()),
            }
        }
        let mut n = Names {
            vars: vec![String::new(); at.len()],
            actions: vec![String::new(); act.len()],
            targets: spec.decls.iter().map(target).collect(),
            var_in: HashMap::new(),
            action_in: HashMap::new(),
            labels: spec.decls.iter().map(|d| d.name.clone()).collect(),
            whole: vec![],
            multi: HashSet::new(),
            records: HashSet::new(),
        };
        let mut groups: Vec<WholeMap> = vec![];
        for v in &eff_decls {
            let (i, shown) = (at[v.xry_name.as_str()], display_name(v));
            for key in [&shown, &v.domain_name, &v.xry_name] {
                add(&mut n.var_in, key, i, "variable")?;
            }
            if spec.decls[i].kind == DeclKind::Enum {
                let Target::Enum { shown: emitted, .. } = &n.targets[i] else { continue };
                let (domain, xry) = (strings(&v.values), strings(&v.xry_values));
                let mut names = vec![String::new(); emitted.len()];
                let mut accept: Vec<(String, usize)> = vec![];
                let pairs = domain.iter().zip(&xry).chain(xry.iter().zip(&xry));
                for (given, value) in pairs {
                    let Some(k) = emitted.iter().position(|e| e == value) else {
                        return ConfErr::fail(format!("values of '{shown}' do not match the emitted `.xry` (no verdict)"));
                    };
                    match accept.iter().find(|a| a.0 == *given) {
                        Some(a) if a.1 != k => {
                            return ConfErr::fail(format!("--domain: value of {shown} name '{given}' is ambiguous"))
                        }
                        Some(_) => {}
                        None => accept.push((given.clone(), k)),
                    }
                    if names[k].is_empty() {
                        names[k].clone_from(given);
                    }
                }
                n.targets[i] = Target::Enum { shown: names, accept };
            }
            Self::group(&mut n, &mut groups, &v.xry_name, &shown, i);
            n.vars[i] = shown;
        }
        for (xry_name, label, _) in &eff_actions {
            let i = act[xry_name.as_str()];
            add(&mut n.action_in, label, i, "action")?;
            add(&mut n.action_in, xry_name, i, "action")?;
            n.actions[i].clone_from(label);
        }
        groups.retain(|g| {
            let keys: HashSet<&str> = g.cells.iter().map(|c| c.0.as_str()).collect();
            keys.len() == g.cells.len()
                && !n.var_in.contains_key(&g.name)
                && g.cells.iter().all(|c| n.targets[c.1] == n.targets[g.cells[0].1])
        });
        n.whole = groups;
        Ok(n)
    }

    /// Collect the cells of maps and pools, recognised by their emitted names.
    fn group(n: &mut Names, groups: &mut Vec<WholeMap>, xry: &str, shown: &str, i: usize) {
        let Some((name, keys, field)) = cell(shown) else { return };
        let key = number(xry, "mp_").and_then(|r| number(r, "_k"));
        let map = |rest: &str| rest.is_empty() || number(rest, "_f") == Some("");
        let single = key.is_some_and(map) || number(xry, "pl_").is_some_and(|r| r.starts_with('_'));
        if single && !keys.contains(',') {
            let full = match field {
                Some(f) => {
                    n.records.insert(name.to_owned());
                    format!("{name}.{f}")
                }
                None => name.to_owned(),
            };
            let entry = (keys.to_owned(), i, shown.to_owned());
            match groups.iter_mut().find(|g| g.name == full) {
                Some(g) => g.cells.push(entry),
                None => groups.push(WholeMap { name: full, cells: vec![entry] }),
            }
        } else if key.is_some() {
            n.multi.insert(name.to_owned());
            if let Some(f) = field {
                n.multi.insert(format!("{name}.{f}"));
            }
        }
    }
}
