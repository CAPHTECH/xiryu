//! Parsed .xry for Python trace and conformance consumers (Issue #137 P7).
//! Use the forge's flat, postorder ast_nodes encoding so expression depth does
//! not become JSON nesting depth. Keep source metadata outside the SAT model.
use crate::cnf::{BoolAst, DeclKind, MapKey, Spec, Val};
use crate::json::Json;
use crate::xry_parser::{parse_with_metadata, ActionMetadata, XryLine, MAX_CLAUSES_PER_TRANSITION};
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

#[derive(Default)]
struct Nodes(Vec<Json>);
impl Nodes {
    fn add(&mut self, node: &BoolAst) -> Json {
        use BoolAst::*;
        let row = match node {
            Const(v) => vec![s("const"), Json::Bool(*v)],
            Lit {
                positive,
                is_next,
                atom_idx,
            } => vec![
                s("lit"),
                Json::Bool(*positive),
                Json::Bool(*is_next),
                n(*atom_idx),
            ],
            ActionTaken {
                positive,
                name,
                act_idx,
            } => vec![s("act"), Json::Bool(*positive), s(name), n(*act_idx)],
            Not(x) => vec![s("not"), self.add(x)],
            And(xs) => vec![s("and"), self.list(xs)],
            Or(xs) => vec![s("or"), self.list(xs)],
            Imp(l, r) => vec![s("imp"), self.add(l), self.add(r)],
            Iff { lhs, rhs, negated } => {
                vec![s("iff"), self.add(lhs), self.add(rhs), Json::Bool(*negated)]
            }
        };
        self.0.push(Json::Array(row));
        n(self.0.len() - 1)
    }
    fn list(&mut self, v: &[BoolAst]) -> Json {
        Json::Array(v.iter().map(|a| self.add(a)).collect())
    }
    fn pairs(&mut self, v: &[(BoolAst, BoolAst)]) -> Json {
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
        ("ast_nodes".into(), Json::Array(nodes.0)),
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
