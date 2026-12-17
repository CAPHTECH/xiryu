//! Parsed .xry for Python trace and conformance consumers (Issue #137 P7).
//! Use the forge's flat, postorder ast_nodes encoding so expression depth does
//! not become JSON nesting depth. Keep source metadata outside the SAT model.
use crate::cnf::{BoolAst, DeclKind, MapKey, Spec, Val};
use crate::json::Json;
use crate::xry_parser::{parse_with_metadata, ActionMetadata, XryLine, MAX_CLAUSES_PER_TRANSITION};
use std::collections::HashMap;
use std::path::Path;
use xiryu_decl_ir::expr::resolve_includes;

fn s(v: &str) -> Json {
    Json::Str(v.to_owned())
}
fn n(v: usize) -> Json {
    Json::Int(v as i64)
}
fn opt(v: &Option<String>) -> Json {
    v.as_deref().map_or(Json::Null, s)
}
fn kind(k: DeclKind) -> Json {
    s(match k {
        DeclKind::Bool => "bool",
        DeclKind::Enum => "enum",
        DeclKind::Int => "int",
    })
}
fn values(v: &[Val]) -> Json {
    Json::Array(v.iter().map(Val::to_json).collect())
}
fn key(k: &MapKey) -> Json {
    match k {
        MapKey::Int(i) => Json::Int(*i),
        MapKey::Label(label) => s(label),
    }
}
fn strings(items: &[String]) -> Json {
    Json::Array(items.iter().map(|v| s(v)).collect())
}

#[derive(Hash, PartialEq, Eq)]
enum NodeKey<'a> {
    Const(bool),
    Lit(bool, bool, usize),
    Act(bool, &'a str, usize),
    Not(usize),
    And(Vec<usize>),
    Or(Vec<usize>),
    Imp(usize, usize),
    Iff(usize, usize, bool),
}

#[derive(Default)]
struct Nodes<'a> {
    rows: Vec<Json>,
    memo: HashMap<NodeKey<'a>, usize>,
}
impl<'a> Nodes<'a> {
    fn intern(&mut self, key: NodeKey<'a>, build: impl FnOnce() -> Vec<Json>) -> usize {
        if let Some(&idx) = self.memo.get(&key) {
            return idx;
        }
        let idx = self.rows.len();
        self.rows.push(Json::Array(build()));
        self.memo.insert(key, idx);
        idx
    }
    fn add_idx(&mut self, node: &'a BoolAst) -> usize {
        use BoolAst::*;
        match node {
            Const(v) => self.intern(NodeKey::Const(*v), || vec![s("const"), Json::Bool(*v)]),
            Lit {
                positive,
                is_next,
                atom_idx,
            } => self.intern(NodeKey::Lit(*positive, *is_next, *atom_idx), || {
                vec![
                    s("lit"),
                    Json::Bool(*positive),
                    Json::Bool(*is_next),
                    n(*atom_idx),
                ]
            }),
            ActionTaken {
                positive,
                name,
                act_idx,
            } => self.intern(NodeKey::Act(*positive, name.as_str(), *act_idx), || {
                vec![s("act"), Json::Bool(*positive), s(name), n(*act_idx)]
            }),
            Not(x) => {
                let xi = self.add_idx(x);
                self.intern(NodeKey::Not(xi), || vec![s("not"), n(xi)])
            }
            And(xs) => {
                let idxs: Vec<usize> = xs.iter().map(|a| self.add_idx(a)).collect();
                if let Some(&idx) = self.memo.get(&NodeKey::And(idxs.clone())) {
                    return idx;
                }
                let row = vec![s("and"), Json::Array(idxs.iter().map(|&i| n(i)).collect())];
                let idx = self.rows.len();
                self.rows.push(Json::Array(row));
                self.memo.insert(NodeKey::And(idxs), idx);
                idx
            }
            Or(xs) => {
                let idxs: Vec<usize> = xs.iter().map(|a| self.add_idx(a)).collect();
                if let Some(&idx) = self.memo.get(&NodeKey::Or(idxs.clone())) {
                    return idx;
                }
                let row = vec![s("or"), Json::Array(idxs.iter().map(|&i| n(i)).collect())];
                let idx = self.rows.len();
                self.rows.push(Json::Array(row));
                self.memo.insert(NodeKey::Or(idxs), idx);
                idx
            }
            Imp(l, r) => {
                let li = self.add_idx(l);
                let ri = self.add_idx(r);
                self.intern(NodeKey::Imp(li, ri), || vec![s("imp"), n(li), n(ri)])
            }
            Iff { lhs, rhs, negated } => {
                let li = self.add_idx(lhs);
                let ri = self.add_idx(rhs);
                self.intern(NodeKey::Iff(li, ri, *negated), || {
                    vec![s("iff"), n(li), n(ri), Json::Bool(*negated)]
                })
            }
        }
    }
    fn add(&mut self, node: &'a BoolAst) -> Json {
        n(self.add_idx(node))
    }
    fn list(&mut self, v: &'a [BoolAst]) -> Json {
        Json::Array(v.iter().map(|a| self.add(a)).collect())
    }
    fn pairs(&mut self, v: &'a [(BoolAst, BoolAst)]) -> Json {
        Json::Array(
            v.iter()
                .map(|(a, b)| Json::Array(vec![self.add(a), self.add(b)]))
                .collect(),
        )
    }
}

fn encode(spec: &Spec, metadata: &[ActionMetadata]) -> Json {
    let mut nodes = Nodes::default();
    let decls = spec
        .decls
        .iter()
        .map(|d| Json::Array(vec![s(&d.name), kind(d.kind), values(&d.values)]))
        .collect();
    let maps = spec
        .maps
        .iter()
        .map(|m| {
            let (key_kind, keys_json) = if m.arity() == 1 {
                (
                    s(if m.axis_int_keys(0) { "int" } else { "label" }),
                    Json::Array(m.key_domains[0].iter().map(key).collect()),
                )
            } else {
                let mut tuples: Vec<Json> = Vec::with_capacity(m.cells.len());
                let mut idx = vec![0usize; m.arity()];
                loop {
                    let t: Vec<Json> = idx
                        .iter()
                        .enumerate()
                        .map(|(a, &i)| key(&m.key_domains[a][i]))
                        .collect();
                    tuples.push(Json::Array(t));
                    let mut pos = m.arity();
                    while pos > 0 {
                        pos -= 1;
                        idx[pos] += 1;
                        if idx[pos] < m.key_domains[pos].len() {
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
                (s("tuple"), Json::Array(tuples))
            };
            let key_domains = Json::Array(
                m.key_domains
                    .iter()
                    .enumerate()
                    .map(|(a, dom)| {
                        Json::Array(vec![
                            s(if m.axis_int_keys(a) { "int" } else { "label" }),
                            Json::Array(dom.iter().map(key).collect()),
                        ])
                    })
                    .collect(),
            );
            Json::Array(vec![
                s(&m.name),
                n(m.decl_index),
                Json::Bool(m.is_set),
                key_kind,
                keys_json,
                kind(m.value_kind),
                values(&m.values),
                strings(&m.cells),
                n(m.line_no),
                opt(&m.file),
                key_domains,
            ])
        })
        .collect();
    let mut origins = Vec::new();
    let actions = spec
        .actions
        .iter()
        .zip(metadata)
        .map(|(a, meta)| {
            if let Some(o) = spec.action_origins.get(&a.name) {
                let (key_json, param_json) = if o.keys.len() == 1 {
                    (
                        key(&o.keys[0]),
                        opt(&meta.parameters.first().cloned()),
                    )
                } else {
                    (
                        Json::Array(o.keys.iter().map(key).collect()),
                        strings(&meta.parameters),
                    )
                };
                origins.push((
                    a.name.clone(),
                    Json::Array(vec![
                        s(&o.template),
                        key_json,
                        n(o.line_no),
                        opt(&o.file),
                        param_json,
                    ]),
                ));
            }
            Json::Array(vec![
                s(&a.name),
                nodes.add(&a.guard),
                nodes.add(&a.effect),
                strings(&meta.frame),
                n(meta.line_no),
                opt(&meta.file),
            ])
        })
        .collect();
    let inits = spec
        .init_origins
        .iter()
        .map(|v| {
            v.as_ref().map_or(Json::Null, |o| {
                Json::Array(vec![s("default"), s(&o.map), n(o.line_no), opt(&o.file)])
            })
        })
        .collect();
    Json::Object(vec![
        ("schema".into(), s("xiryu-spec-ir/v1")),
        ("mode".into(), s(spec.mode.as_str())),
        ("steps".into(), n(spec.steps)),
        ("decls".into(), Json::Array(decls)),
        ("maps".into(), Json::Array(maps)),
        (
            "public_names".into(),
            Json::Object(
                spec.public_names
                    .iter()
                    .map(|(k, v)| (k.clone(), s(v)))
                    .collect(),
            ),
        ),
        ("actions".into(), Json::Array(actions)),
        ("action_origins".into(), Json::Object(origins)),
        ("init_origins".into(), Json::Array(inits)),
        ("inits".into(), nodes.list(&spec.inits)),
        ("rules".into(), nodes.list(&spec.rules)),
        ("transitions".into(), nodes.list(&spec.transitions)),
        ("forbids".into(), nodes.list(&spec.forbids)),
        ("eventuallies".into(), nodes.list(&spec.eventuallies)),
        (
            "always_eventuallies".into(),
            nodes.pairs(&spec.always_eventuallies),
        ),
        ("justices".into(), nodes.list(&spec.justices)),
        ("compassions".into(), nodes.pairs(&spec.compassions)),
        ("ast_nodes".into(), Json::Array(nodes.rows)),
    ])
}

pub fn parse(payload: &Json) -> Result<Json, (&'static str, String)> {
    let field = |k| payload.get(k).and_then(Json::as_str);
    let text = field("spec_text").ok_or_else(|| ("tool", "missing spec_text".to_string()))?;
    let resolved = resolve_includes(
        text,
        "include",
        true,
        field("base_dir").map(Path::new),
        field("source_name"),
    )
    .map_err(|e| ("spec", e.message))?;
    let lines = resolved
        .iter()
        .map(|l| XryLine {
            text: &l.text,
            file: l.file.as_deref(),
            line_no: l.line_no,
        })
        .collect::<Vec<_>>();
    let mut metadata = Vec::new();
    let spec = parse_with_metadata(&lines, MAX_CLAUSES_PER_TRANSITION, Some(&mut metadata))
        .map_err(|e| {
            let kind = if e.contains("Expression nesting depth ") {
                "limit"
            } else {
                "spec"
            };
            (kind, e)
        })?;
    Ok(encode(&spec, &metadata))
}
