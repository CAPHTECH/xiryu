//! `xiryu-contracts/v1`: the pre- and postconditions of every action, exported without verification.
use std::collections::HashMap;
use std::slice::Iter;

use xiryu_decl_ir::SourceLine;

use super::model::{Atoms, Model};
use super::report::{int, obj, text};
use super::ConfErr;
use crate::cnf::{BoolAst, DeclKind, InitOrigin, MapKey, Spec};
use crate::json::Json;
use crate::xry_parser::{strip_inline_comment, ActionMetadata};

pub const SCHEMA: &str = "xiryu-contracts/v1";

/// A line of the spec, comment removed, with its location.
#[derive(Clone, Copy)]
struct Line<'a> {
    text: &'a str,
    at: &'a SourceLine,
}
type Fields = Vec<(&'static str, Json)>;

impl<'a> Line<'a> {
    fn place(&self) -> Fields {
        vec![("file", self.at.file.clone().map_or(Json::Null, Json::Str)), ("line", int(self.at.line_no))]
    }
    /// The rest of the line if it is a directive of one of these kinds.
    fn after(&self, kinds: &[&'static str]) -> Option<(&'static str, &'a str)> {
        kinds.iter().find_map(|k| Some((*k, self.text.strip_prefix(k)?.strip_prefix(' ')?.trim())))
    }
}

/// The texts and the parsed formulas come from different tables: they must agree, or nothing is exported.
fn misaligned() -> ConfErr {
    ConfErr::msg("internal error: directive texts do not line up with the parsed spec (no export)")
}

struct Export<'a> {
    atoms: Atoms<'a>,
    lines: Vec<Line<'a>>,
    at: HashMap<(Option<&'a str>, usize), Line<'a>>,
}

impl<'a> Export<'a> {
    fn new(spec: &'a Spec, source: &'a [SourceLine]) -> Self {
        let lines: Vec<Line<'a>> = source.iter().map(|at| Line { text: strip_inline_comment(&at.text).trim(), at }).collect();
        let at = lines.iter().map(|l| ((l.at.file.as_deref(), l.at.line_no), *l)).collect();
        Export { atoms: Atoms::new(spec), lines, at }
    }
    fn line(&self, file: &Option<String>, line: usize) -> Result<Line<'a>, ConfErr> {
        self.at.get(&(file.as_deref(), line)).copied().ok_or_else(misaligned)
    }

    fn ast(&self, x: &BoolAst) -> Json {
        let list = |xs: &[BoolAst]| Json::Array(xs.iter().map(|x| self.ast(x)).collect());
        let two = |a: &BoolAst, b: &BoolAst| Json::Array(vec![self.ast(a), self.ast(b)]);
        let not = |sure: bool, j: Json| if sure { j } else { obj(vec![("not", j)]) };
        let spec = self.atoms.spec;
        match x {
            BoolAst::Const(b) => obj(vec![("const", Json::Bool(*b))]),
            BoolAst::Lit { positive, is_next, atom_idx } => {
                let (var, value) = self.atoms.owner[*atom_idx];
                let d = &spec.decls[var];
                let mut f = vec![("var", text(spec.public_name(&d.name))), ("next", Json::Bool(*is_next))];
                if d.kind != DeclKind::Bool {
                    f.push(("eq", d.values[value as usize].to_json()));
                }
                not(*positive, obj(f))
            }
            BoolAst::ActionTaken { positive, name, .. } => {
                not(*positive, obj(vec![("action_taken", text(spec.public_name(name)))]))
            }
            BoolAst::Not(a) => obj(vec![("not", self.ast(a))]),
            BoolAst::And(xs) => obj(vec![("and", list(xs))]),
            BoolAst::Or(xs) => obj(vec![("or", list(xs))]),
            BoolAst::Imp(a, b) => obj(vec![("implies", two(a, b))]),
            BoolAst::Iff { lhs, rhs, negated } => not(!negated, obj(vec![("iff", two(lhs, rhs))])),
        }
    }
    fn item(&self, shown: &str, extra: Fields, line: Line<'_>, x: &BoolAst) -> Json {
        obj([vec![("text", text(shown))], extra, line.place(), vec![("ast", self.ast(x))]].concat())
    }

    /// One entry per formula, in the order of the directives of these kinds.
    fn items(&self, kinds: &[&'static str], xs: &[BoolAst], with_kind: bool) -> Result<Json, ConfErr> {
        let found: Vec<_> = self.lines.iter().filter_map(|l| l.after(kinds).map(|(k, t)| (k, t, *l))).collect();
        if found.len() != xs.len() {
            return Err(misaligned());
        }
        let entry = |((k, t, l), x): (&(&'static str, &str, Line<'a>), &BoolAst)| {
            self.item(t, if with_kind { vec![("kind", text(*k))] } else { vec![] }, *l, x)
        };
        Ok(Json::Array(found.iter().zip(xs).map(entry).collect()))
    }

    /// `init` lines, and the map defaults that also constrain the initial state.
    fn inits(&self) -> Result<Json, ConfErr> {
        let spec = self.atoms.spec;
        let mut written = self.lines.iter().filter_map(|l| l.after(&["init"]).map(|(_, t)| (t, *l)));
        let mut origins: Iter<'_, Option<InitOrigin>> = spec.init_origins.iter();
        let mut out = vec![];
        for x in &spec.inits {
            out.push(if let Some(o) = origins.next().ok_or_else(misaligned)? {
                let line = self.line(&o.file, o.line_no)?;
                if !spec.maps.iter().any(|m| m.name == o.map && m.line_no == o.line_no && m.file == o.file) {
                    return Err(misaligned());
                }
                self.item(line.text, vec![("default_of", text(o.map.clone()))], line, x)
            } else {
                let (shown, line) = written.next().ok_or_else(misaligned)?;
                self.item(shown, vec![], line, x)
            });
        }
        if origins.next().is_some() || written.next().is_some() {
            return Err(misaligned());
        }
        Ok(Json::Array(out))
    }

    fn action(&self, m: &Model, i: usize, meta: &ActionMetadata) -> Result<Json, ConfErr> {
        let spec = self.atoms.spec;
        let a = &spec.actions[i];
        let line = self.line(&meta.file, meta.line_no)?;
        let split = line.after(&["action"]).and_then(|(_, t)| t.split_once(':')).and_then(|(_, t)| t.split_once("=>"));
        let (guard, effect) = split.ok_or_else(misaligned)?;
        let mut f = vec![("name", text(spec.public_name(&a.name))), ("role", text(m.roles[i].clone()))];
        if let Some(o) = spec.action_origins.get(&a.name) {
            if (o.line_no, &o.file) != (meta.line_no, &meta.file) || o.keys.len() != meta.parameters.len() {
                return Err(misaligned());
            }
            // The texts are the template's; `binding` says what its parameters stand for.
            let key = |k: &MapKey| match k {
                MapKey::Int(n) => Json::Int(*n),
                MapKey::Label(s) => text(s.clone()),
            };
            let binding = meta.parameters.iter().cloned().zip(o.keys.iter().map(key)).collect();
            f.extend([("template", text(o.template.clone())), ("binding", Json::Object(binding))]);
        }
        f.extend(line.place());
        let side = |t: &str, x: &BoolAst| obj(vec![("text", text(t.trim())), ("ast", self.ast(x))]);
        let vars = |xs: Vec<usize>| Json::Array(xs.into_iter().map(|v| text(spec.public_name(&spec.decls[v].name))).collect());
        let (writes, reads) = m.footprint(i);
        f.extend([
            ("pre", side(guard, &a.guard)),
            ("post", side(effect, &a.effect)),
            ("writes", vars(writes)),
            ("reads", vars(reads)),
            ("frame", Json::Array(meta.frame.iter().map(|n| text(spec.public_name(n))).collect())),
        ]);
        Ok(obj(f))
    }
}

/// `label`: the spec as named on the command line. `m` was built from `spec`.
pub(crate) fn export(spec: &Spec, source: &[SourceLine], meta: &[ActionMetadata], m: &Model, label: &str) -> Result<Json, ConfErr> {
    let ex = Export::new(spec, source);
    let variable = |d: &crate::cnf::Decl| {
        let mut f = vec![("name", text(spec.public_name(&d.name)))];
        let values: Vec<Json> = d.values.iter().map(|v| v.to_json()).collect();
        match (d.kind, values.first(), values.last()) {
            (DeclKind::Int, Some(lo), Some(hi)) => {
                f.extend([("type", text("int")), ("range", Json::Array(vec![lo.clone(), hi.clone()]))]);
            }
            (DeclKind::Enum, ..) => f.extend([("type", text("enum")), ("values", Json::Array(values))]),
            _ => f.push(("type", text("bool"))),
        }
        obj(f)
    };
    let actions = meta.iter().enumerate().map(|(i, x)| ex.action(m, i, x)).collect::<Result<_, _>>()?;
    Ok(obj(vec![
        ("schema", text(SCHEMA)),
        ("spec", text(label)),
        ("assurance", text(
            "the spec's own action relations, exported without verification; run `xiryu check` (DRAT) on the spec \
             and `xiryu refine` against the requirements first -- an external verifier proving these contracts \
             for code inherits only what was proved about the spec",
        )),
        ("semantics", text(
            "post relates the pre-state (next=false) and post-state (next=true) and already includes the frame \
             (every `frame` variable unchanged); every `trans` must also hold on each step and every `assume` in \
             every state; each `forbid` ast is the bad-state predicate (an `invariant` text is negated); int \
             comparisons are lowered to value literals ({var, eq})",
        )),
        ("mode", text(spec.mode.as_str())),
        ("steps", int(spec.steps)),
        ("variables", Json::Array(spec.decls.iter().map(variable).collect())),
        ("init", ex.inits()?),
        ("assume", ex.items(&["rule", "assume"], Model::written_rules(spec), false)?),
        ("trans", ex.items(&["trans"], &spec.transitions, false)?),
        ("forbid", ex.items(&["forbid", "invariant"], &spec.forbids, true)?),
        ("actions", Json::Array(actions)),
    ]))
}
