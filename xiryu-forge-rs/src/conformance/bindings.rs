//! Did each request use the object the plan meant? Drivers may report the aliases they created and used per reset
//! (`xiryu-bindings/v1`); concrete IDs never leave the driver.
use std::collections::HashMap;

use super::evidence::{at, index, list, string};
use super::report::{int, obj, text};
use super::ConfErr;
use crate::json::Json;

fn alias(v: Option<&Json>) -> Result<&str, ConfErr> {
    let fits = |s: &&str| {
        s.len() <= 32 && s.starts_with(|c: char| c.is_ascii_alphabetic()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    };
    v.and_then(Json::as_str).filter(fits).ok_or_else(|| ConfErr::msg("invalid alias"))
}

/// Check the reported uses against the results of the plan `sha256`.
pub fn analyze(doc: &Json, plan: &Json, sha256: &str, results: &[Json]) -> Result<Json, ConfErr> {
    let rows = list(doc, &["cases"]).ok().filter(|_| {
        string(doc, &["schema"]).is_ok_and(|s| s == "xiryu-bindings/v1") && string(doc, &["plan_sha256"]).is_ok_and(|s| s == sha256)
    });
    let Some(rows) = rows else { return ConfErr::fail("expected bindings for this plan") };
    let cases = list(plan, &["cases"])?;
    if rows.len() != cases.len() || results.len() != cases.len() {
        return ConfErr::fail("bindings must follow plan resets");
    }
    let (mut issues, mut links, mut uses) = (vec![], vec![], 0);
    for ((case, row), result) in cases.iter().zip(rows).zip(results) {
        let id = at(case, &["id"])?;
        if at(row, &["id"])? != id {
            return ConfErr::fail("bindings must follow plan resets");
        }
        let (steps, seen) = (list(case, &["steps"])?.len(), list(result, &["observations"])?);
        let mut created: HashMap<&str, usize> = HashMap::new();
        let mut last = 1;
        for event in list(row, &["events"])? {
            let step = index(event, &["step"]).ok().filter(|s| (last..=steps).contains(s));
            let Some(step) = step else { return ConfErr::fail("invalid binding step") };
            last = step;
            let Json::Object(fields) = event else { return ConfErr::fail("invalid binding event") };
            let mut kinds: Vec<&str> = fields.iter().map(|f| f.0.as_str()).collect();
            kinds.sort_unstable();
            match kinds[..] {
                ["create", "step"] => {
                    let name = alias(event.get("create"))?;
                    if seen.get(step).and_then(|r| r.get("outcome")).and_then(Json::as_str) != Some("applied") {
                        return ConfErr::fail("binding created on rejected action");
                    }
                    if created.insert(name, step).is_some() {
                        return ConfErr::fail("duplicate alias");
                    }
                }
                ["actual", "step", "use"] => {
                    let name = alias(event.get("use"))?;
                    uses += 1;
                    let actual = event.get("actual").and_then(Json::as_str);
                    let reason = match created.get(name) {
                        Some(&from) if from < step => {
                            if actual == Some(name) {
                                links.push(obj(vec![
                                    ("case", id.clone()), ("alias", text(name)), ("producer", int(from)), ("consumer", int(step)),
                                ]));
                                continue;
                            }
                            if actual.is_some_and(|a| created.contains_key(a)) { "wrong_binding" } else { "unknown_value" }
                        }
                        _ => "unbound",
                    };
                    issues.push(obj(vec![("case", id.clone()), ("step", int(step)), ("reason", text(reason))]));
                }
                _ => return ConfErr::fail("invalid binding event"),
            }
        }
    }
    let status = if !issues.is_empty() { "hold" } else if uses > 0 { "observed" } else { "unmeasured" };
    Ok(obj(vec![
        ("status", text(status)),
        ("scope", text("reported uses only")),
        ("matched", int(links.len())),
        ("uses", int(uses)),
        ("issues", Json::Array(issues)),
        ("links", Json::Array(links)),
    ]))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    fn check(events: &str) -> Result<Json, String> {
        let plan = parse_json(r#"{"cases":[{"id":"one","steps":[1,2,3,4]},{"id":"two","steps":[1]}]}"#).unwrap();
        let rows = r#"{"observations":[{},{"outcome":"applied"},{"outcome":"applied"},{"outcome":"rejected"},{"outcome":"applied"}]}"#;
        let results = parse_json(&format!("[{rows},{rows}]")).unwrap();
        let doc = format!(r#"{{"schema":"xiryu-bindings/v1","plan_sha256":"hash","cases":[{{"id":"one","events":[{events}]}},{{"id":"two","events":[{{"step":1,"use":"A","actual":null}}]}}]}}"#);
        analyze(&parse_json(&doc).unwrap(), &plan, "hash", results.as_array().unwrap()).map_err(|e| match e {
            ConfErr::Msg(m) => m,
            _ => "other".into(),
        })
    }

    #[test]
    fn uses_are_matched_with_their_producer() {
        let shown = check(
            r#"{"step":1,"create":"A"},{"step":2,"create":"B"},{"step":3,"use":"A","actual":"B"},{"step":4,"use":"A","actual":"A"},{"step":4,"use":"A","actual":"q"}"#,
        ).unwrap().to_json_string();
        assert_eq!(shown, concat!(
            r#"{"status":"hold","scope":"reported uses only","matched":1,"uses":4,"issues":[{"case":"one","step":3,"reason":"wrong_binding"},"#,
            r#"{"case":"one","step":4,"reason":"unknown_value"},{"case":"two","step":1,"reason":"unbound"}],"#,
            r#""links":[{"case":"one","alias":"A","producer":1,"consumer":4}]}"#,
        ));
    }

    #[test]
    fn malformed_reports_are_refused() {
        for (events, error) in [
            (r#"{"step":0,"create":"A"}"#, "invalid binding step"),
            (r#"{"step":5,"create":"A"}"#, "invalid binding step"),
            (r#"{"step":2,"create":"A"},{"step":1,"create":"B"}"#, "invalid binding step"),
            (r#"{"step":3,"create":"A"}"#, "binding created on rejected action"),
            (r#"{"step":1,"create":"A"},{"step":2,"create":"A"}"#, "duplicate alias"),
            (r#"{"step":1,"create":"1A"}"#, "invalid alias"),
            (r#"{"step":1,"create":"A","use":"A"}"#, "invalid binding event"),
        ] {
            assert_eq!(check(events).unwrap_err(), error, "{events}");
        }
    }
}
