use super::*;

fn uri(path: &Path) -> String {
    let mut text = path.to_string_lossy().into_owned();
    if cfg!(windows) {
        text = text.replace('\\', "/")
    }
    let mut out = String::new();
    if path.is_absolute() {
        out.push_str("file:");
        if !cfg!(windows) || !text.starts_with("//") {
            out.push_str("//");
            if cfg!(windows) {
                out.push('/')
            }
        }
    }
    for (i, c) in text.bytes().enumerate() {
        if c.is_ascii_alphanumeric()
            || b"/-._~".contains(&c)
            || cfg!(windows) && i == 1 && c == b':'
        {
            out.push(c as char)
        } else {
            out += &format!("%{c:02X}")
        }
    }
    out
}

fn rule(rules: &mut Vec<Json>, id: &str, msg: &str, hint: &str, props: Option<Json>) -> usize {
    if let Some(i) = rules
        .iter()
        .position(|r| r.get("id").and_then(Json::as_str) == Some(id))
    {
        return i;
    }
    let mut value = obj! {
        "id": s(id),
        "name": s(id),
        "shortDescription": obj! {"text": s(msg)},
        "help": obj! {"text": s(hint)},
        "defaultConfiguration": obj! {"level": s("error")},
    };
    if let (Json::Object(fields), Some(props)) = (&mut value, props) {
        fields.push(("properties".into(), props))
    }
    rules.push(value);
    rules.len() - 1
}

fn pretty(v: &Json, level: usize) -> String {
    let (left, right, items) = match v {
        Json::Array(a) if !a.is_empty() => (
            "[",
            "]",
            a.iter().map(|x| pretty(x, level + 1)).collect::<Vec<_>>(),
        ),
        Json::Object(fields) if !fields.is_empty() => (
            "{",
            "}",
            fields
                .iter()
                .map(|(k, v)| format!("{}: {}", s(k).to_json_string(), pretty(v, level + 1)))
                .collect(),
        ),
        _ => return v.to_json_string(),
    };
    let space = "  ".repeat(level);
    format!(
        "{left}\n{space}  {}\n{space}{right}",
        items.join(&format!(",\n{space}  "))
    )
}

pub(super) fn write(
    a: &Args,
    p: Option<&Pack>,
    fs: &[Finding],
    code: usize,
    error: Option<&str>,
    ws: &[Waiver],
) -> Result<(), String> {
    let mut rules = vec![];
    if let Some(p) = p {
        for c in &p.checks {
            rule(
                &mut rules,
                &c.id,
                &c.msg,
                &c.hint,
                Some(obj! {"xiryuProperty": s(&c.prop),"xiryuPack": s(&p.name)}),
            );
        }
    }
    let mut results = vec![];
    for f in fs {
        let index = match f.status.as_str() {
            "VERIFIED" | "NOT_APPLICABLE" => continue,
            "WAIVER EXPIRED" => rule(
                &mut rules,
                "xiryu-guard/waiver-expired",
                "A waiver has expired",
                "renew the waiver with a new reason and date, or fix the finding",
                None,
            ),
            "VIOLATION" | "WAIVED" => rule(&mut rules, &f.check, &f.msg, &f.hint, None),
            _ => rule(
                &mut rules,
                "xiryu-guard/no-verdict",
                "No verdict: the input could not be extracted or checked",
                "fix the input or the pack; guard fails closed",
                None,
            ),
        };
        let id = rules[index].get("id").and_then(Json::as_str).unwrap();
        let (label, line) = f.location.as_ref().map_or((&f.unit, 1), |(k, n)| (k, *n));
        let mut text = format!("{}{}", f.msg, f.entity_label());
        if &f.unit != label {
            text += &format!(" (unit {})", f.unit)
        }
        if !matches!(f.status.as_str(), "VIOLATION" | "WAIVED") {
            text = format!("{}: {text}", f.status)
        }
        if !f.hint.is_empty() {
            text += &format!(". Next: {}", f.hint)
        }
        let path = Path::new(label);
        let artifact = if path.is_absolute() {
            obj! {"uri": s(uri(path))}
        } else {
            obj! {"uri": s(uri(path)),"uriBaseId": s("%SRCROOT%")}
        };
        let location = obj! {
            "physicalLocation": obj! {"artifactLocation": artifact,"region": obj! {"startLine": num(line)}},
        };
        let fingerprint = crate::sha256::sha256_hex(
            format!("{id}|{}|{}|{}", f.check, f.unit, f.entity).as_bytes(),
        );
        let mut r = obj! {
            "ruleId": s(id),
            "ruleIndex": num(index),
            "level": s("error"),
            "message": obj! {"text": s(text)},
            "locations": Json::Array(vec![location]),
            "partialFingerprints": obj! {"xiryuGuard/v1": s(fingerprint)},
            "properties": obj! {"xiryuStatus": s(&f.status),"xiryuUnit": s(&f.unit)},
        };
        if let (Some(i), Json::Object(fields)) = (f.waived, &mut r) {
            let w = &ws[i];
            let mut reason = w.reason.clone();
            if !w.expires.is_empty() {
                reason += &format!(" (expires {})", w.expires)
            }
            fields.push((
                "suppressions".into(),
                Json::Array(vec![
                    obj! {"kind": s("external"),"status": s("accepted"),"justification": s(reason)},
                ]),
            ))
        }
        results.push(r)
    }
    let driver = obj! {
        "name": s("xiryu-guard"),
        "version": s(VERSION),
        "informationUri": s("https://github.com/CAPHTECH/xiryu"),
        "rules": Json::Array(rules),
    };
    let notes = error
        .into_iter()
        .map(|e| obj! {"level": s("error"),"message": obj! {"text": s(e)}})
        .collect();
    let inv = obj! {
        "executionSuccessful": Json::Bool(code<=1),
        "exitCode": num(code),
        "toolExecutionNotifications": Json::Array(notes),
    };
    let cwd = std::env::current_dir().map_err(|e| e.to_string())?;
    let mut run = obj! {
        "tool": obj! {"driver": driver},
        "originalUriBaseIds": obj! {"%SRCROOT%": obj! {"uri": s(uri(&cwd)+"/")}},
        "results": Json::Array(results),
        "invocations": Json::Array(vec![inv]),
    };
    if let (Some(p), Json::Object(fields)) = (p, &mut run) {
        fields.push((
            "properties".into(),
            obj! {"xiryuPack": s(&p.name),"xiryuPackSource": s(&p.source),"waivers": opt(&a.waivers)},
        ))
    }
    let doc = obj! {
        "$schema": s("https://json.schemastore.org/sarif-2.1.0.json"),
        "version": s("2.1.0"),
        "runs": Json::Array(vec![run]),
    };
    let path = Path::new(&a.sarif);
    let tmp = PathBuf::from(format!("{}.tmp", a.sarif));
    let err = |e: std::io::Error| format!("cannot write {}: {}", a.sarif, py_strerror(&e));
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir).map_err(err)?
    }
    fs::write(&tmp, pretty(&doc, 0) + "\n")
        .and_then(|()| fs::rename(&tmp, path))
        .map_err(err)
}
