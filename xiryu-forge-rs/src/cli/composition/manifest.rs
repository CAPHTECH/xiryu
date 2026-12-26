use super::*;
use crate::compose::import_impl::DefaultComposeImportPolicy;
use crate::compose::import_spec::{ComposeImportPolicy, ExternalActionPlan};
use crate::compose::{Action, Domain, Kind, Pattern, Rule};
use crate::json::parse_json;

fn object(value: &Json) -> Result<&[(String, Json)], String> {
    let Json::Object(entries) = value else {
        return Err("expected object".into());
    };
    let mut names = BTreeSet::new();
    for (key, _) in entries {
        if key.trim().is_empty() || !names.insert(key) {
            return Err(format!("empty or duplicate key {key:?}"));
        }
    }
    Ok(entries)
}

fn array(value: &Json) -> Result<&[Json], String> {
    value.as_array().ok_or("expected array".into())
}

fn string(value: &Json) -> Result<&str, String> {
    value.as_str().ok_or("expected string".into())
}

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

fn json(v: TomlVal) -> Result<Json, String> {
    Ok(match v {
        TomlVal::Table(t) => Json::Object(
            t.into_iter()
                .map(|(k, v)| Ok((k, json(v)?)))
                .collect::<Result<_, String>>()?,
        ),
        TomlVal::Array(a) => Json::Array(a.into_iter().map(json).collect::<Result<_, _>>()?),
        TomlVal::Bool(b) => Json::Bool(b),
        TomlVal::Int(i) => Json::Int(i),
        TomlVal::Str(s) => Json::Str(s),
        _ => return Err("unsupported TOML manifest value".into()),
    })
}

fn encode(key: &str, v: &Json, columns: &Columns) -> Result<Value, String> {
    if let Some(VarValues::Strings(names)) = columns.get(key) {
        let name = string(v)?;
        let i = names
            .iter()
            .position(|n| n == name)
            .ok_or_else(|| format!("unknown label {name} for {key}"))?;
        return Ok(Value::Int(i as i64));
    }
    match v {
        Json::Bool(b) => Ok(Value::Bool(*b)),
        Json::Int(n) => {
            if let Some(VarValues::Ints(values)) = columns.get(key) {
                if !values.contains(n) {
                    return Err(format!("out of range value {n} for {key}"));
                }
            }
            Ok(Value::Int(*n))
        }
        _ => Err(format!(
            "expected boolean, integer or declared enum for {key}"
        )),
    }
}

fn pattern(value: &Json, columns: &Columns) -> Result<Pattern, String> {
    let mut result = vec![];
    for (key, v) in object(value)? {
        result.push((key.clone(), encode(key, v, columns)?));
    }
    result.sort();
    Ok(result)
}

fn declarative(
    owner: &str,
    config: &Json,
    base: &Path,
    columns: &mut Columns,
    product: &mut Product,
) -> Result<(), String> {
    if object(config)?.len() != 2 {
        return Err("expected domain and spec".into());
    }
    let domain = string(config.get("domain").ok_or("missing domain")?)?;
    let path = base.join(string(config.get("spec").ok_or("missing spec")?)?);
    let schema = if domain.ends_with(".toml") {
        base.join(domain).to_string_lossy().into_owned()
    } else {
        domain.to_owned()
    };
    let local = super::super::diff::component::load(owner, &path, &schema)?;
    for (k, names) in local.columns {
        columns.insert(format!("{owner}.{k}"), names);
    }
    let mut d = Domain {
        name: owner.into(),
        states: local.states.len(),
        initial: (0..local.initial).collect(),
        ..Default::default()
    };
    for state in &local.states {
        for (k, v) in object(state)? {
            d.public.entry(k.clone()).or_default().push(encode(
                &format!("{owner}.{k}"),
                v,
                columns,
            )?);
        }
    }
    for (name, edges) in local.edges {
        d.actions.push(Action {
            name,
            edges,
            ..Default::default()
        });
    }
    for state in local.bad {
        let mut fields = object(&state)?.to_vec();
        fields.sort_by(|a, b| a.0.cmp(&b.0));
        let name = format!(
            "{owner}/forbid/{}",
            Json::Object(fields.clone()).to_json_string()
        );
        for (k, _) in &mut fields {
            *k = format!("{owner}.{k}");
        }
        product.rules.push(Rule {
            name,
            kind: Kind::Guarantee(owner.into()),
            forbidden: pattern(&Json::Object(fields), columns)?,
        });
    }
    product.domains.push(d);
    Ok(())
}

fn action<'a>(product: &'a mut Product, key: &str) -> Result<&'a mut Action, String> {
    key.split_once('.')
        .and_then(|(owner, name)| {
            product
                .domains
                .iter_mut()
                .find(|d| d.name == owner)?
                .actions
                .iter_mut()
                .find(|a| a.name == name)
        })
        .ok_or_else(|| format!("unknown operation {key}"))
}

pub(super) fn load(path: &Path) -> Result<(Product, Columns, ExternalActionPlan), String> {
    let read = |p: &Path| std::fs::read_to_string(p).map_err(|e| format!("{}: {e}", p.display()));
    let text = read(path)?;
    let root = if path.extension().is_some_and(|x| x == "toml") {
        json(parse_toml(&text).map_err(|e| e.to_string())?)?
    } else {
        parse_json(&text)?
    };
    let mut columns = Columns::new();
    let base = path.parent().unwrap();
    let fields = object(&root)?;
    let mut product = Product::default();
    let mut requested_external = Vec::new();
    for (owner, file) in object(root.get("components").ok_or("missing components")?)? {
        if matches!(file, Json::Object(_)) {
            declarative(owner, file, base, &mut columns, &mut product)
                .map_err(|e| format!("{owner}: {e}"))?;
            continue;
        }
        let source = read(&base.join(string(file)?))?;
        product.domains.push(Domain::observed(owner, &source)?);
    }
    product.domains.sort_by(|a, b| a.name.cmp(&b.name));
    for (key, value) in fields {
        match key.as_str() {
            "components" => (),
            "external" => {
                for op in array(value)? {
                    requested_external.push(string(op)?.to_owned());
                }
            }
            "initial" => product.initial = pattern(value, &columns)?,
            "guards" => {
                for (op, p) in object(value)? {
                    action(&mut product, op)?.guard = pattern(p, &columns)?;
                }
            }
            "require" => {
                for op in array(value)? {
                    action(&mut product, string(op)?)?.required = true;
                }
            }
            "sync" => {
                for group in array(value)? {
                    let mut names = vec![];
                    for op in array(group)? {
                        names.push(string(op)?.to_owned());
                    }
                    names.sort();
                    product.sync.push(names);
                }
            }
            "forbid" => {
                for (name, p) in object(value)? {
                    product.rules.push(Rule {
                        name: name.clone(),
                        kind: Kind::Safety,
                        forbidden: pattern(p, &columns)?,
                    });
                }
            }
            _ => return Err(format!("unknown manifest field {key}")),
        }
    }
    if product.rules.is_empty()
        && !product
            .domains
            .iter()
            .any(|d| d.actions.iter().any(|a| a.required))
    {
        return Err("provide at least one forbid rule or required operation".into());
    }
    let declared_ops: BTreeSet<String> = product
        .domains
        .iter()
        .flat_map(|d| d.actions.iter().map(|a| format!("{}.{}", d.name, a.name)))
        .collect();
    let external = DefaultComposeImportPolicy
        .validate_external_actions(&declared_ops, &requested_external)
        .map_err(|e| e.to_string())?;
    Ok((product, columns, external))
}
