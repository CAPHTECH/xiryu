//! `obs.toml`: how the implementation's JSON state maps to the abstract state. Fail-closed: a value no
//! mapping reads, or a mapping without a value, is never passed over.
use std::collections::BTreeSet;

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use super::expr::{self, eval, is_ident, path_text, Allow, Env, Expr, Func, JPath, Root, Scalar, Seg, MAX_AGGREGATE_STEPS};
use super::model::State;
use super::names::{Names, Target};
use super::value::{too_large, Fault, V};
use super::ConfErr;
use crate::trace_json::{jrepr, PyVal};

pub const OBS_SCHEMA: &str = "xiryu-obs/v1";
const MAX_HIDDEN_ASSIGNMENTS: usize = 4096;
const MAX_REPORTED: usize = 10;

struct Ghost {
    name: String,
    target: Target,
    init: Expr,
    next: Expr,
}

struct ObjectMap {
    name: String,
    path: JPath,
    value: Expr,
    default: Option<Expr>,
    cells: Vec<(String, usize, String)>,
}

/// Which JSON leaves the projection accounts for.
#[derive(Default)]
struct Coverage {
    /// Paths that cover everything below them.
    subtree: Vec<Vec<Seg>>,
    exact: Vec<Vec<Seg>>,
    /// Containers that may be empty.
    empty: Vec<Vec<Seg>>,
}

pub struct Obs {
    scalars: Vec<(usize, Expr)>,
    objects: Vec<ObjectMap>,
    /// Unobserved variables, in declaration order.
    pub hidden: Vec<usize>,
    ghosts: Vec<Ghost>,
    pub rank: Option<Expr>,
    reject_unmapped: bool,
    /// `ignore` entries that match every value at their depth.
    broad: Vec<String>,
    cover: Coverage,
}

pub type Ghosts = Vec<(String, Scalar)>;

pub struct Image {
    /// Abstract values; hidden variables are left at 0.
    pub state: State,
    pub ghosts: Ghosts,
    pub rank: Option<i128>,
}

/// A projection that produced no abstract state.
pub enum Miss {
    /// The observed state is outside the projection: `INVALID_TRACE`.
    Step(&'static str, String),
    Error(String),
}

type L<T> = Result<T, ConfErr>;

fn bad<T>(m: impl Into<String>) -> L<T> {
    ConfErr::fail(m)
}

fn ghost_target(at: &str, t: &TomlVal) -> L<Target> {
    let has = |k: &str| t.get(k).is_some();
    match t.get("type").and_then(TomlVal::as_str) {
        Some("bool") if has("range") || has("values") => {
            bad(format!("{at}: `range`/`values` are not allowed for type \"bool\""))
        }
        Some("bool") => Ok(Target::Bool),
        Some("int") if has("values") => bad(format!("{at}: `values` is not allowed for type \"int\"")),
        Some("int") => {
            let ends = t.get("range").and_then(TomlVal::as_array).unwrap_or(&[]);
            match ends {
                [TomlVal::Int(lo), TomlVal::Int(hi)] if lo <= hi => {
                    if hi.checked_sub(*lo).is_none_or(|w| w > 1_000_000) {
                        return bad(format!("{at}: int range wider than 1000000"));
                    }
                    Ok(Target::Int(*lo, *hi))
                }
                _ => bad(format!("{at}: type \"int\" needs `range = [lo, hi]` with integers lo <= hi")),
            }
        }
        Some("enum") if has("range") => bad(format!("{at}: `range` is not allowed for type \"enum\"")),
        Some("enum") => {
            let given = t.get("values").and_then(TomlVal::as_array).unwrap_or(&[]);
            let names: Vec<String> = given.iter().filter_map(TomlVal::as_str).filter(|v| is_ident(v)).map(str::to_owned).collect();
            let unique: BTreeSet<&String> = names.iter().collect();
            if names.is_empty() || names.len() != given.len() || unique.len() != names.len() {
                return bad(format!("{at}: type \"enum\" needs `values` = a non-empty list of distinct identifiers"));
            }
            Ok(Target::plain_enum(names))
        }
        _ => bad(format!("{at}: `type` must be \"bool\", \"int\" or \"enum\"")),
    }
}

/// Bare names are legal only as case results of an enum, and only for its declared values.
fn check_symbols(x: &Expr, target: &Target, at: &str, result: bool) -> L<()> {
    match x {
        Expr::Sym(s) if !result || !matches!(target, Target::Enum { .. }) => {
            bad(format!("{at}: bare identifier '{s}' is only allowed as a case result of an enum"))
        }
        Expr::Sym(s) if target.lookup(s).is_none() => bad(format!("{at}: '{s}' is not a value of {target}")),
        Expr::Case(branches) => {
            for (cond, value) in branches {
                if let Some(c) = cond {
                    check_symbols(c, target, at, false)?;
                }
                check_symbols(value, target, at, result)?;
            }
            Ok(())
        }
        _ => x.children().into_iter().try_for_each(|c| check_symbols(c, target, at, false)),
    }
}

/// Reject an `object(...)` default that can never fit the target.
fn check_default(x: &Expr, target: &Target, at: &str, ghosts: &[Ghost]) -> L<()> {
    if !x.walk().iter().any(|n| matches!(n, Expr::Path(_) | Expr::Ghost(_))) {
        let (none, work) = (PyVal::Null, std::cell::Cell::new(MAX_AGGREGATE_STEPS));
        let mut env = Env { cur: &none, prev: None, ghosts: &[], elems: vec![], work: &work };
        return match eval(x, &mut env).and_then(|v| to_target(&v, target, at)) {
            Ok(_) => Ok(()),
            Err(Fault::Undefined(e) | Fault::Type(e) | Fault::NotTotal(e) | Fault::Limit(e)) => {
                bad(format!("{at}: invalid default value: {e}"))
            }
        };
    }
    let kind = match x {
        Expr::And(_) | Expr::Or(_) | Expr::Not(_) | Expr::Cmp(..) => "bool",
        Expr::Call(Func::Exists | Func::IsNull | Func::Any | Func::All | Func::Contains, _) => "bool",
        Expr::Arith(..) | Expr::Neg(_) | Expr::Call(Func::Len | Func::Count | Func::Clamp, _) => "number",
        Expr::Ghost(g) => {
            let own = ghosts.iter().find(|x| x.name == *g).map(|x| &x.target);
            return match own {
                Some(t) if std::mem::discriminant(t) != std::mem::discriminant(target) => {
                    bad(format!("{at}: ghost.{g} has type {t}, expected {target}"))
                }
                _ => Ok(()),
            };
        }
        _ => return Ok(()),
    };
    if matches!((kind, target), ("bool", Target::Bool) | ("number", Target::Int(..))) {
        return Ok(());
    }
    bad(format!("{at}: default expression produces {kind}, expected {target}"))
}

impl Coverage {
    fn read(&mut self, x: &Expr) {
        for n in x.walk() {
            if let Expr::Path(JPath { root: Root::Cur, segs, .. }) = n {
                self.subtree.push(segs.clone());
            }
        }
    }
    /// The containers passed on the way from `prefix` to `full`.
    fn passed(&mut self, prefix: usize, full: &[Seg]) {
        for k in prefix..full.len() {
            self.empty.push(full[..k].to_vec());
        }
    }
    /// `@` paths inside `object(...)` cover only the leaves they read, never sibling fields (Issue #119 5.6).
    fn element(&mut self, x: &Expr, prefix: Option<&[Seg]>) {
        match (x, prefix) {
            (Expr::Path(p), _) if p.root == Root::Cur => self.subtree.push(p.segs.clone()),
            (Expr::Path(p), Some(pre)) if p.root == Root::Elem => {
                let full = [pre, &p.segs].concat();
                self.passed(pre.len(), &full);
                self.exact.push(full);
            }
            (Expr::Call(f, args), _) if f.per_element() || *f == Func::Contains => {
                let own = match (&args[0], prefix) {
                    (Expr::Path(p), Some(pre)) if p.root == Root::Elem => {
                        let full = [pre, &p.segs].concat();
                        self.passed(pre.len(), &full);
                        self.empty.push(full.clone());
                        Some([&full[..], &[Seg::Wild]].concat())
                    }
                    _ => {
                        self.element(&args[0], prefix);
                        None
                    }
                };
                if *f == Func::Contains {
                    self.exact.extend(own);
                    self.element(&args[1], prefix);
                } else {
                    self.element(&args[1], own.as_deref());
                }
            }
            _ => x.children().into_iter().for_each(|c| self.element(c, prefix)),
        }
    }
    /// The leaves no mapping reads and no `ignore` entry covers, in document order.
    fn missed(&self, raw: &PyVal) -> Vec<String> {
        let mut out = vec![];
        let mut stack: Vec<(Vec<Seg>, &PyVal)> = vec![(vec![], raw)];
        while let Some((path, node)) = stack.pop() {
            let fits = |p: &[Seg]| p.iter().zip(&path).all(|(a, b)| *a == Seg::Wild || a == b);
            if self.subtree.iter().any(|p| p.len() <= path.len() && fits(p)) {
                continue;
            }
            let below = |s: Seg| [&path[..], &[s]].concat();
            match node {
                PyVal::Dict(ps) if !ps.is_empty() => {
                    stack.extend(ps.iter().rev().map(|(k, v)| (below(Seg::Key(k.clone())), v)));
                }
                PyVal::List(xs) if !xs.is_empty() => {
                    stack.extend(xs.iter().enumerate().rev().map(|(i, v)| (below(Seg::Index(i)), v)));
                }
                _ => {
                    let exact = |ps: &[Vec<Seg>]| ps.iter().any(|p| p.len() == path.len() && fits(p));
                    let container = matches!(node, PyVal::Dict(_) | PyVal::List(_));
                    if !exact(&self.exact) && !(container && exact(&self.empty)) {
                        out.push(path_text("$", &path));
                    }
                }
            }
        }
        out
    }
}

fn is_object_call(src: &str) -> bool {
    src.trim_start().strip_prefix("object").is_some_and(|r| r.trim_start().starts_with('('))
}

impl Obs {
    pub fn load(text: &str, source: &str, names: &Names) -> L<Obs> {
        let doc = parse_toml(text.strip_prefix('\u{feff}').unwrap_or(text))
            .map_err(|e| ConfErr::msg(format!("{source}: invalid TOML ({} at line {})", e.msg, e.line)))?;
        let top = doc.as_table().unwrap_or(&[]);
        const KEYS: [&str; 9] =
            ["schema", "hidden", "rank", "@rank", "unmapped_fields", "ignore", "map", "ghost", "partition_by"];
        let extra: BTreeSet<&str> = top.iter().map(|e| e.0.as_str()).filter(|k| !KEYS.contains(k)).collect();
        if !extra.is_empty() {
            let shown: Vec<&str> = extra.into_iter().collect();
            return bad(format!("{source}: unknown top-level key(s) {}", shown.join(", ")));
        }
        if doc.get("schema").and_then(TomlVal::as_str) != Some(OBS_SCHEMA) {
            return bad(format!("{source}: `schema = \"{OBS_SCHEMA}\"` is required"));
        }
        Self::load_from_doc(&doc, source, names, true, vec![])
    }

    pub(crate) fn load_from_doc(
        doc: &TomlVal,
        source: &str,
        names: &Names,
        allow_hidden_and_rank: bool,
        extra_cover: Vec<Vec<Seg>>,
    ) -> L<Obs> {
        let list = |key: &str, what: &str| -> L<Vec<&str>> {
            let Some(v) = doc.get(key) else { return Ok(vec![]) };
            let all: Option<Vec<&str>> = v.as_array().and_then(|xs| xs.iter().map(TomlVal::as_str).collect());
            all.map_or_else(|| bad(format!("{source}: `{key}` must be a list of {what}")), Ok)
        };

        if !allow_hidden_and_rank {
            if doc.get("hidden").is_some() {
                return bad(format!(
                    "{source}: `hidden` is not supported in `xiryu-trace-map/v1` (every variable must be mapped; \
                     use `xiryu trace refine` with `obs.toml` for hidden variables)"
                ));
            }
            if doc.get("rank").is_some() || doc.get("@rank").is_some() {
                return bad(format!(
                    "{source}: `rank` is not supported in `xiryu-trace-map/v1` (use `xiryu trace refine` with `obs.toml`)"
                ));
            }
        }
        let mut hidden = BTreeSet::new();
        for h in list("hidden", "abstract variable names")? {
            if names.whole.iter().any(|w| w.name == h) || names.multi.contains(h) || names.records.contains(h) {
                return bad(format!(
                    "{source}: '{h}' is a whole `map` / `set`; `hidden` must name its cells one by one (`{h}[key]`) \
                     (whole-map `hidden` is not supported; Issue #119 Phase 3 covers `[map]` `object(...)` only)"
                ));
            }
            let Some(&i) = names.var_in.get(h) else {
                return bad(format!("{source}: `hidden` names undeclared abstract variable '{h}'"));
            };
            if !hidden.insert(i) {
                return bad(format!("{source}: duplicate name in `hidden`"));
            }
        }
        let reject_unmapped = match doc.get("unmapped_fields").map(TomlVal::as_str) {
            None | Some(Some("reject")) => true,
            Some(Some("allow")) => false,
            _ => return bad(format!("{source}: `unmapped_fields` must be \"reject\" or \"allow\"")),
        };

        let mut tables: Vec<&(String, TomlVal)> = match doc.get("ghost") {
            None => vec![],
            Some(TomlVal::Table(t)) => t.iter().collect(),
            Some(_) => return bad(format!("{source}: `ghost` must be a table of `[ghost.NAME]` tables")),
        };
        tables.sort_by(|a, b| a.0.cmp(&b.0));
        let known: BTreeSet<String> = tables.iter().map(|t| t.0.clone()).collect();
        let mut ghosts = vec![];
        for (name, t) in tables {
            let at = format!("{source} [ghost.{name}]");
            if !is_ident(name) {
                return bad(format!("{at}: ghost name must be an identifier"));
            }
            let Some(fields) = t.as_table() else { return bad(format!("{at}: must be a table")) };
            let extra: BTreeSet<&str> = fields.iter().map(|e| e.0.as_str())
                .filter(|k| !["type", "range", "values", "init", "next"].contains(k)).collect();
            if !extra.is_empty() {
                return bad(format!("{at}: unknown key(s) {}", extra.into_iter().collect::<Vec<_>>().join(", ")));
            }
            let target = ghost_target(&format!("obs [ghost.{name}]"), t)?;
            let text = |k: &str| t.get(k).and_then(TomlVal::as_str)
                .map_or_else(|| bad(format!("{at}: `{k}` expression (string) is required")), Ok);
            let (init, next) = (text("init")?, text("next")?);
            let init = expr::parse(init, &format!("{at} init"), Allow::default())?;
            let next = expr::parse(next, &format!("{at} next"), Allow { ghosts: Some(&known), prev: true, wild: false })?;
            check_symbols(&init, &target, &format!("{at} init"), true)?;
            check_symbols(&next, &target, &format!("{at} next"), true)?;
            ghosts.push(Ghost { name: name.clone(), target, init, next });
        }

        let Some(map) = doc.get("map").and_then(TomlVal::as_table) else {
            return bad(format!("{source}: `[map]` table is required"));
        };
        let allow = Allow { ghosts: Some(&known), prev: false, wild: false };
        let mut scalars: Vec<(usize, Expr)> = vec![];
        let mut objects: Vec<ObjectMap> = vec![];
        for (given, x) in map {
            let at = format!("{source} [map] {given}");
            let Some(src) = x.as_str() else { return bad(format!("{at}: mapping must be an expression string")) };
            if let Some(w) = names.whole.iter().find(|w| w.name == *given) {
                if !is_object_call(src) {
                    return bad(format!(
                        "{at}: '{given}' is a whole `map` / `set`; project it with `object($..., ...)` \
                         (Issue #119 Phase 3) or name its cells one by one (`{given}[key]`)"
                    ));
                }
                let o = expr::parse_object(src, &at, allow)?;
                for (_, i, label) in &w.cells {
                    let other = if scalars.iter().any(|s| s.0 == *i) || objects.iter().any(|o| o.cells.iter().any(|c| c.1 == *i)) {
                        "per-cell mapping for"
                    } else if hidden.contains(i) {
                        "`hidden` cell"
                    } else {
                        continue;
                    };
                    return bad(format!("{at}: cannot mix whole-map `object(...)` with {other} '{label}'"));
                }
                let target = &names.targets[w.cells[0].1];
                check_symbols(&o.value, target, &at, true)?;
                if let Some(d) = &o.default {
                    let at = format!("{at} default");
                    check_symbols(d, target, &at, true)?;
                    check_default(d, target, &at, &ghosts)?;
                }
                objects.push(ObjectMap { name: w.name.clone(), path: o.path, value: o.value, default: o.default, cells: w.cells.clone() });
                continue;
            }
            if names.multi.contains(given) {
                return bad(format!(
                    "{at}: '{given}' is a multi-argument `map` / `rel`; `object(...)` supports 1-arg maps only \
                     — name its cells one by one (`{given}[k1,k2]`)"
                ));
            }
            if names.records.contains(given) {
                return bad(format!(
                    "{at}: '{given}' is a record-valued `map` / `pool`; project each field separately \
                     (`\"{given}.<field>\" = 'object(...)'`) or name its cells one by one"
                ));
            }
            let Some(&i) = names.var_in.get(given) else {
                return bad(format!("{at}: undeclared abstract variable '{given}'"));
            };
            if let Some(o) = objects.iter().find(|o| o.cells.iter().any(|c| c.1 == i)) {
                return bad(format!("{at}: cannot mix per-cell mapping '{given}' with whole-map `object(...)` for '{}'", o.name));
            }
            if scalars.iter().any(|s| s.0 == i) {
                return bad(format!("{at}: variable is mapped twice"));
            }
            if hidden.contains(&i) {
                return bad(format!("{at}: variable is both mapped and listed in `hidden`"));
            }
            if is_object_call(src) {
                return bad(format!(
                    "{at}: `object(...)` is only allowed for a 1-arg `map` / `set` (or 1-arg record-map field), not '{given}'"
                ));
            }
            let x = expr::parse(src, &at, allow)?;
            check_symbols(&x, &names.targets[i], &at, true)?;
            scalars.push((i, x));
        }
        let mut seen = hidden.clone();
        seen.extend(scalars.iter().map(|s| s.0));
        seen.extend(objects.iter().flat_map(|o| o.cells.iter().map(|c| c.1)));
        let missing: Vec<&str> = (0..names.vars.len()).filter(|i| !seen.contains(i)).map(|i| names.vars[i].as_str()).collect();
        if !missing.is_empty() {
            return bad(format!("{source}: abstract variable(s) neither mapped nor `hidden`: {}", missing.join(", ")));
        }
        let combinations = hidden.iter().try_fold(1usize, |n, &i| {
            n.checked_mul(names.targets[i].size()).filter(|n| *n <= MAX_HIDDEN_ASSIGNMENTS)
        });
        if combinations.is_none() {
            let m = format!("{source}: hidden variables span more than {MAX_HIDDEN_ASSIGNMENTS} abstract valuations");
            return Err(ConfErr::Limit("hidden_assignment_limit", m));
        }

        let rank = match (doc.get("rank"), doc.get("@rank")) {
            (Some(_), Some(_)) => return bad(format!("{source}: give either `rank` or `\"@rank\"`, not both")),
            (None, None) => None,
            (Some(v), None) | (None, Some(v)) => {
                let Some(src) = v.as_str() else { return bad(format!("{source}: `rank` must be an integer expression string")) };
                let at = format!("{source} rank");
                let x = expr::parse(src, &at, allow)?;
                check_symbols(&x, &Target::Int(0, 0), &at, true)?;
                Some(x)
            }
        };

        let mut cover = Coverage::default();
        cover.subtree.extend(extra_cover);
        scalars.iter().for_each(|s| cover.read(&s.1));
        ghosts.iter().for_each(|g| [&g.init, &g.next].into_iter().for_each(|x| cover.read(x)));
        rank.iter().for_each(|x| cover.read(x));
        for o in &objects {
            cover.empty.push(o.path.segs.clone());
            cover.element(&o.value, Some(&[&o.path.segs[..], &[Seg::Wild]].concat()));
            o.default.iter().for_each(|x| cover.read(x));
        }
        if let Some(v) = doc.get("partition_by") {
            let Some(src) = v.as_str() else { return bad(format!("{source}: `partition_by` must be a JSON path string")) };
            match expr::parse(src, &format!("{source} partition_by"), Allow::default())? {
                Expr::Path(p) if p.root == Root::Cur && !p.segs.is_empty() => cover.subtree.push(p.segs),
                _ => return bad(format!("{source}: `partition_by` must be a `$.field...` path (not `$` itself)")),
            }
        }
        let mut broad = vec![];
        for p in list("ignore", "JSON path strings")? {
            let shown = crate::py_text::py_repr(p);
            match expr::parse(p, &format!("{source} ignore {shown}"), Allow { wild: true, ..Default::default() })? {
                Expr::Path(p) if p.root == Root::Cur => {
                    if p.segs.iter().all(|s| *s == Seg::Wild) {
                        broad.push(shown);
                    }
                    cover.subtree.push(p.segs);
                }
                _ => return bad(format!("{source}: ignore entry {shown} must be a `$...` path")),
            }
        }
        Ok(Obs { scalars, objects, hidden: hidden.into_iter().collect(), ghosts, rank, reject_unmapped, broad, cover })
    }

    /// Every variable in the order states are reported: as mapped, then the hidden ones.
    pub fn order(&self) -> Vec<usize> {
        let cells = self.objects.iter().flat_map(|o| o.cells.iter().map(|c| c.1));
        self.scalars.iter().map(|s| s.0).chain(cells).chain(self.hidden.iter().copied()).collect()
    }

    pub fn ghost_names(&self) -> Vec<&str> {
        self.ghosts.iter().map(|g| g.name.as_str()).collect()
    }

    /// What can weaken a pass of this projection, by its text alone: code, severity and detail.
    pub fn audit(&self, names: &Names) -> Vec<(&'static str, &'static str, String)> {
        // A ghost depends on the implementation if it reads a snapshot, directly or through another such ghost.
        let mut live: BTreeSet<&str> = BTreeSet::new();
        let reads = |x: &Expr, live: &BTreeSet<&str>, element: bool| x.walk().iter().any(|n| match n {
            Expr::Path(p) => element || p.root != Root::Elem,
            Expr::Ghost(g) => live.contains(g.as_str()),
            _ => false,
        });
        for _ in &self.ghosts {
            for g in &self.ghosts {
                if reads(&g.init, &live, false) || reads(&g.next, &live, false) {
                    live.insert(&g.name);
                }
            }
        }
        let mut out = vec![];
        let constant = |what: &str| ("CONSTANT_PROJECTION", "warning", format!(
            "[map] {what} reads no JSON value (directly or through a ghost): its value never depends on the implementation"
        ));
        out.extend(self.scalars.iter().filter(|s| !reads(&s.1, &live, false)).map(|s| constant(&names.vars[s.0])));
        out.extend(self.objects.iter().filter(|o| o.default.is_none() && !reads(&o.value, &live, true)).map(|o| constant(&o.name)));
        if self.rank.as_ref().is_some_and(|r| !reads(r, &live, false)) {
            let detail = "`rank` reads no JSON value: StutterDecreases is decided by a constant";
            out.push(("CONSTANT_PROJECTION", "warning", detail.into()));
        }
        if !self.hidden.is_empty() {
            let shown: Vec<&str> = self.hidden.iter().map(|&h| names.vars[h].as_str()).collect();
            out.push(("HIDDEN_VARIABLES", "info", format!("not observed (belief tracking): {}", shown.join(", "))));
            let (n, all) = (shown.len(), names.vars.len());
            if 2 * n > all {
                let detail = format!("{n} of {all} abstract variables are `hidden` (more than half are not observed)");
                out.push(("EXCESSIVE_HIDDEN", "warning", detail));
            }
        }
        if !self.reject_unmapped {
            out.push(("UNMAPPED_ALLOW", "warning", "unmapped_fields = \"allow\": JSON values no mapping reads are not reported".into()));
        }
        out.extend(self.broad.iter().map(|p| {
            ("BROAD_IGNORE", "warning", format!("ignore {p} matches every value at its depth (the whole snapshot below it is unchecked)"))
        }));
        out
    }

    /// The abstract image of one snapshot. `prev`: the snapshot and ghosts before it, none after a reset.
    pub fn project(&self, raw: &PyVal, prev: Option<(&PyVal, &Ghosts)>, names: &Names, at: &str) -> Result<Image, Miss> {
        let not_total = |d: String| Miss::Step("MAP_NOT_TOTAL", d);
        let listed = |xs: Vec<String>| {
            let more = if xs.len() > MAX_REPORTED { format!(" (+{} more)", xs.len() - MAX_REPORTED) } else { String::new() };
            format!("{}{more}", xs[..xs.len().min(MAX_REPORTED)].join(", "))
        };
        let work = std::cell::Cell::new(MAX_AGGREGATE_STEPS);
        let mut found = vec![];
        for o in &self.objects {
            let env = Env { cur: raw, prev: None, ghosts: &[], elems: vec![], work: &work };
            let Ok(v) = env.resolve(&o.path) else {
                return Err(not_total(format!("map {}: object path {} is missing", o.name, o.path.text)));
            };
            let PyVal::Dict(entries) = v else {
                return Err(not_total(format!("map {}: object path {} must be a JSON object, got {}", o.name, o.path.text, V::from(v).kind())));
            };
            let mut extra: Vec<&String> = entries.iter().map(|e| &e.0).filter(|k| !o.cells.iter().any(|c| c.0 == **k)).collect();
            extra.sort();
            if !extra.is_empty() {
                let shown = listed(extra.into_iter().map(|k| jrepr(k)).collect());
                return Err(not_total(format!("map {}: unexpected key(s) in {} outside declared domain: {shown}", o.name, o.path.text)));
            }
            found.push(v);
        }
        if self.reject_unmapped {
            let missed = self.cover.missed(raw);
            if !missed.is_empty() {
                return Err(Miss::Step("UNMAPPED_FIELD", format!("JSON value(s) read by no mapping and not in `ignore`: {}", listed(missed))));
            }
        }
        let fault = |item: &str, f: Fault| match f {
            Fault::Undefined(p) => {
                Miss::Error(format!("{at}: {item}: JSON path {p} is undefined (guard it with exists()/coalesce())"))
            }
            Fault::Type(e) => Miss::Error(format!("{at}: {item}: type error: {e}")),
            Fault::NotTotal(e) => Miss::Step("MAP_NOT_TOTAL", format!("{item}: {e}")),
            Fault::Limit(e) => Miss::Error(format!("{at}: {item}: {e}")),
        };
        let mut ghosts: Ghosts = vec![];
        for g in &self.ghosts {
            let label = format!("ghost.{}", g.name);
            let (x, before, old, part) = match prev {
                None => (&g.init, None, &[][..], "init"),
                Some((p, old)) => (&g.next, Some(p), &old[..], "next"),
            };
            let mut env = Env { cur: raw, prev: before, ghosts: old, elems: vec![], work: &work };
            let i = eval(x, &mut env).and_then(|v| to_target(&v, &g.target, &label)).map_err(|f| fault(&format!("{label} {part}"), f))?;
            ghosts.push((g.name.clone(), g.target.scalar(i)));
        }
        let mut state: State = vec![0; names.vars.len()];
        for (i, x) in &self.scalars {
            let label = &names.labels[*i];
            let mut env = Env { cur: raw, prev: None, ghosts: &ghosts, elems: vec![], work: &work };
            state[*i] = eval(x, &mut env).and_then(|v| to_target(&v, &names.targets[*i], label)).map_err(|f| fault(&format!("map {label}"), f))?;
        }
        for (o, v) in self.objects.iter().zip(found) {
            if o.default.is_none() {
                let missing: Vec<String> = o.cells.iter().filter(|c| v.get(&c.0).is_none()).map(|c| jrepr(&c.0)).collect();
                if !missing.is_empty() {
                    return Err(not_total(format!(
                        "map {}: missing key(s) in {} (no `default` specified): {}", o.name, o.path.text, listed(missing)
                    )));
                }
            }
            for (key, i, label) in &o.cells {
                let mut env = Env { cur: raw, prev: None, ghosts: &ghosts, elems: vec![], work: &work };
                let (value, item) = match (v.get(key), &o.default) {
                    (Some(cell), _) => {
                        env.elems.push(cell);
                        (env.spend(1).and_then(|()| eval(&o.value, &mut env)), format!("map {label}"))
                    }
                    (None, Some(d)) => (eval(d, &mut env), format!("map {label} default")),
                    (None, None) => continue,
                };
                let value = value.map_err(|f| fault(&item, f))?;
                state[*i] = to_target(&value, &names.targets[*i], label).map_err(|f| match f {
                    Fault::Type(e) | Fault::NotTotal(e) => not_total(format!("map {label}: {e}")),
                    f => fault(&item, f),
                })?;
            }
        }
        let rank = self.rank.as_ref().map(|x| {
            let mut env = Env { cur: raw, prev: None, ghosts: &ghosts, elems: vec![], work: &work };
            let v = eval(x, &mut env)?;
            let Some(n) = v.num()? else {
                return Err(Fault::Type(format!("rank: expected an integer, got {}", v.kind())));
            };
            let Some(whole) = n.whole()? else { return Err(Fault::Type(format!("rank: non-integral number {n}"))) };
            if matches!(whole, i128::MIN | i128::MAX) {
                return Err(too_large());
            }
            Ok(whole)
        });
        let rank = rank.transpose().map_err(|f| fault("rank", f))?;
        Ok(Image { state, ghosts, rank })
    }
}

impl Target {
    pub fn size(&self) -> usize {
        match self {
            Target::Bool => 2,
            Target::Int(lo, hi) => usize::try_from(hi.abs_diff(*lo)).map_or(usize::MAX, |w| w.saturating_add(1)),
            Target::Enum { shown, .. } => shown.len(),
        }
    }
    fn scalar(&self, i: u32) -> Scalar {
        match self {
            Target::Bool => Scalar::Bool(i == 1),
            Target::Int(lo, _) => Scalar::Int(lo + i64::from(i)),
            Target::Enum { shown, .. } => Scalar::Name(shown[i as usize].clone()),
        }
    }
}

/// The index of `v` in the target's domain.
fn to_target(v: &V<'_>, target: &Target, what: &str) -> Result<u32, Fault> {
    match (target, v) {
        (Target::Bool, V::Bool(b)) => Ok(u32::from(*b)),
        (Target::Bool, _) => Err(Fault::Type(format!("{what}: expected bool, got {}", v.kind()))),
        (Target::Enum { .. }, V::Str(s)) => match target.lookup(s) {
            Some(i) => Ok(i as u32),
            None => Err(Fault::NotTotal(format!("{what}: value {} is outside {target}", jrepr(s)))),
        },
        (Target::Enum { .. }, _) => Err(Fault::Type(format!("{what}: expected an enum value (string), got {}", v.kind()))),
        (Target::Int(lo, hi), _) => {
            let Some(n) = v.num()? else {
                return Err(Fault::Type(format!("{what}: expected an integer, got {}", v.kind())));
            };
            let Some(i) = n.whole()? else {
                return Err(Fault::NotTotal(format!("{what}: non-integral number {n} is outside {target}")));
            };
            if i < i128::from(*lo) || i > i128::from(*hi) {
                let shown = if matches!(i, i128::MIN | i128::MAX) { n.to_string() } else { i.to_string() };
                return Err(Fault::NotTotal(format!(
                    "{what}: value {shown} is outside {target} (use clamp() only if saturation is intended)"
                )));
            }
            u32::try_from(i - i128::from(*lo)).map_err(|_| Fault::Limit(format!("{what}: int range too wide (no verdict)")))
        }
    }
}
