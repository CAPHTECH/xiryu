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
        .effective_decls()
        .into_iter()
        .map(|d| {
            Json::Object(vec![
                ("domain_name".into(), Json::Str(d.domain_name)),
                ("xry_name".into(), Json::Str(d.xry_name)),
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
                    match d.display_name {
                        Some(dn) => Json::Str(dn),
                        None => Json::Null,
                    },
                ),
            ])
        })
        .collect();
    let mut actions: Vec<Json> = s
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
    for seq in &s.sequences {
        let pc_xry = seq.pc_xry_name();
        for step in &seq.steps {
            let mut modified = step.modified.clone();
            if !modified.iter().any(|m| m == &pc_xry) {
                modified.push(pc_xry.clone());
            }
            actions.push(Json::Object(vec![
                (
                    "xry_name".into(),
                    Json::Str(seq.step_action_xry_name(&step.label)),
                ),
                (
                    "label".into(),
                    Json::Str(seq.step_action_label(&step.label)),
                ),
                ("modified".into(), strings(&modified)),
            ]));
        }
    }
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;

    #[test]
    fn spec_metadata_includes_sequence_pc_decl_and_step_actions() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("repo root")
            .to_path_buf();
        let schema_path = root.join("examples/declarative/sequence_flow.toml");
        let spec_path = root.join("examples/declarative/sequence_safe.dsl");
        let templates_dir = root.join("xiryu-forge/declarative_templates");
        let schema = load_declarative_schema_from_source(
            schema_path.to_str().expect("utf-8 schema path"),
            None,
            Some(&templates_dir),
        )
        .expect("load sequence_flow schema");
        let spec_text = std::fs::read_to_string(&spec_path).expect("read sequence_safe.dsl");
        let parsed = parse_declarative_spec(&schema, &spec_text, &ParseOptions::default())
            .expect("parse sequence_safe.dsl");

        let meta = spec(&parsed);
        let decls = meta
            .get("decls")
            .and_then(Json::as_array)
            .expect("decls array");
        let pc_decl = decls
            .iter()
            .find(|d| d.get("xry_name").and_then(Json::as_str) == Some("seq_2_tx_pc"))
            .expect("missing sequence PC decl seq_2_tx_pc");
        assert_eq!(
            pc_decl.get("domain_name").and_then(Json::as_str),
            Some("tx.pc")
        );
        assert_eq!(
            pc_decl.get("display_name").and_then(Json::as_str),
            Some("tx.pc")
        );
        assert_eq!(pc_decl.get("kind").and_then(Json::as_str), Some("enum"));
        let vals: Vec<&str> = pc_decl
            .get("values")
            .and_then(Json::as_array)
            .expect("pc values")
            .iter()
            .filter_map(Json::as_str)
            .collect();
        assert_eq!(vals, vec!["at_prepare", "at_commit", "done"]);
        let xry_vals: Vec<&str> = pc_decl
            .get("xry_values")
            .and_then(Json::as_array)
            .expect("pc xry_values")
            .iter()
            .filter_map(Json::as_str)
            .collect();
        assert_eq!(xry_vals, vec!["ev_at_prepare", "ev_at_commit", "ev_done"]);

        let actions = meta
            .get("actions")
            .and_then(Json::as_array)
            .expect("actions array");
        for (xry_name, label, extra_mod) in [
            ("sq_2_tx__prepare", "tx.prepare", "var_prepared"),
            ("sq_2_tx__commit", "tx.commit", "var_committed"),
        ] {
            let act = actions
                .iter()
                .find(|a| a.get("xry_name").and_then(Json::as_str) == Some(xry_name))
                .unwrap_or_else(|| panic!("missing sequence step action {xry_name}"));
            assert_eq!(act.get("label").and_then(Json::as_str), Some(label));
            let mods: Vec<&str> = act
                .get("modified")
                .and_then(Json::as_array)
                .expect("modified array")
                .iter()
                .filter_map(Json::as_str)
                .collect();
            assert!(
                mods.contains(&extra_mod),
                "{xry_name}: expected {extra_mod} in modified {mods:?}"
            );
            assert_eq!(
                mods.iter().filter(|m| **m == "seq_2_tx_pc").count(),
                1,
                "{xry_name}: expected seq_2_tx_pc exactly once in modified {mods:?}"
            );
        }
    }
}
