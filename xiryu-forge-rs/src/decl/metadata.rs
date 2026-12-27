//! Data used by Python annotation, trace and template consumers. Keep both executable
//! translations in their independent crates and expose no expression AST here.
use super::{DeclarativeSchema, DeclarativeSpec, Json};
use xiryu_decl_ir::VarValues;

fn strings(items: &[String]) -> Json {
    Json::Array(items.iter().cloned().map(Json::Str).collect())
}

fn names<'a>(items: impl Iterator<Item = &'a String>) -> Json {
    let mut keys: Vec<_> = items.cloned().collect();
    keys.sort();
    strings(&keys)
}

fn map<'a>(items: impl Iterator<Item = (&'a String, &'a String)>) -> Json {
    let mut entries: Vec<_> = items
        .map(|(k, v)| (k.clone(), Json::Str(v.clone())))
        .collect();
    entries.sort_by(|a, b| a.0.cmp(&b.0));
    Json::Object(entries)
}

pub(super) fn schema(s: &DeclarativeSchema) -> Json {
    let examples = s
        .examples
        .iter()
        .map(|e| {
            Json::Object(vec![
                ("name".into(), Json::Str(e.name.clone())),
                ("expect".into(), Json::Str(e.expect.clone())),
                ("spec".into(), Json::Str(e.spec.clone())),
                (
                    "auto_steps".into(),
                    e.auto_steps.map_or(Json::Null, |v| Json::Int(v as i64)),
                ),
                (
                    "expect_error".into(),
                    e.expect_error.clone().map_or(Json::Null, Json::Str),
                ),
            ])
        })
        .collect();
    Json::Object(vec![
        ("ok".into(), Json::Bool(true)),
        ("name".into(), Json::Str(s.name.clone())),
        ("default_mode".into(), Json::Str(s.default_mode.clone())),
        (
            "features".into(),
            Json::Object(vec![
                ("flags_init_false".into(), Json::Bool(s.features.flags_init_false)),
                ("pools".into(), Json::Bool(s.features.pools)),
                ("queues".into(), Json::Bool(s.features.queues)),
                ("bags".into(), Json::Bool(s.features.bags)),
                ("maps".into(), Json::Bool(s.features.maps)),
                ("sequences".into(), Json::Bool(s.features.sequences)),
            ]),
        ),
        ("keywords".into(), map(s.keywords.iter())),
        (
            "surface_to_canonical".into(),
            map(s.surface_to_canonical.iter()),
        ),
        (
            "properties".into(),
            map(s.properties.iter().map(|(k, v)| (k, &v.kind))),
        ),
        ("expr_macros".into(), names(s.expr_macros.keys())),
        ("effect_macros".into(), names(s.effect_macros.keys())),
        ("step_macros".into(), names(s.step_macros.keys())),
        ("own_expr_macros".into(), strings(&s.own_expr_macros)),
        ("own_effect_macros".into(), strings(&s.own_effect_macros)),
        ("own_step_macros".into(), strings(&s.own_step_macros)),
        ("defaults_forbids".into(), strings(&s.defaults_forbids)),
        ("examples".into(), Json::Array(examples)),
    ])
}

fn values(v: &VarValues) -> Json {
    match v {
        VarValues::Empty => Json::Array(vec![]),
        VarValues::Strings(v) => strings(v),
        VarValues::Ints(v) => Json::Array(v.iter().copied().map(Json::Int).collect()),
    }
}

pub(super) fn spec(s: &DeclarativeSpec) -> Json {
    let decls = s
        .decls
        .iter()
        .map(|d| {
            Json::Object(vec![
                ("domain_name".into(), Json::Str(d.domain_name.clone())),
                ("xry_name".into(), Json::Str(d.xry_name.clone())),
                ("kind".into(), Json::Str(d.kind.as_str().into())),
                ("values".into(), values(&d.values)),
                ("xry_values".into(), values(&d.xry_values)),
                ("is_internal".into(), Json::Bool(d.is_internal)),
                (
                    "is_container_internal".into(),
                    Json::Bool(d.is_container_internal),
                ),
                (
                    "display_name".into(),
                    match &d.display_name {
                        Some(dn) => Json::Str(dn.clone()),
                        None => Json::Null,
                    },
                ),
            ])
        })
        .collect();
    let actions = s
        .actions
        .iter()
        .map(|a| {
            Json::Object(vec![
                ("xry_name".into(), Json::Str(a.xry_name.clone())),
                ("label".into(), Json::Str(a.label.clone())),
                ("modified".into(), strings(&a.modified)),
            ])
        })
        .collect();
    Json::Object(vec![
        ("decls".into(), Json::Array(decls)),
        ("actions".into(), Json::Array(actions)),
        ("states".into(), strings(&s.states)),
        ("roles".into(), strings(&s.roles)),
        ("records".into(), strings(&s.records)),
        ("users".into(), names(s.users.iter().map(|(k, _)| k))),
        ("forbid_count".into(), Json::Int(s.forbids.len() as i64)),
        (
            "eventually_count".into(),
            Json::Int(s.eventuallies.len() as i64),
        ),
        (
            "always_eventually_count".into(),
            Json::Int(s.always_eventuallies.len() as i64),
        ),
    ])
}
