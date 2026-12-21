use super::*;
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

fn pattern(value: &Json) -> Result<Pattern, String> {
    let mut result = vec![];
    for (key, v) in object(value)? {
        result.push((
            key.clone(),
            Value::Bool(
                v.as_bool()
                    .ok_or_else(|| format!("expected boolean for {key}"))?,
            ),
        ));
    }
    result.sort();
    Ok(result)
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

pub(super) fn load(path: &Path) -> Result<Product, String> {
    let read = |p: &Path| std::fs::read_to_string(p).map_err(|e| format!("{}: {e}", p.display()));
    let root = parse_json(&read(path)?)?;
    let fields = object(&root)?;
    let mut product = Product::default();
    for (owner, file) in object(root.get("components").ok_or("missing components")?)? {
        let source = read(&path.parent().unwrap().join(string(file)?))?;
        product.domains.push(Domain::observed(owner, &source)?);
    }
    product.domains.sort_by(|a, b| a.name.cmp(&b.name));
    for (key, value) in fields {
        match key.as_str() {
            "components" => (),
            "initial" => product.initial = pattern(value)?,
            "guards" => {
                for (op, p) in object(value)? {
                    action(&mut product, op)?.guard = pattern(p)?;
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
                        forbidden: pattern(p)?,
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
    Ok(product)
}
