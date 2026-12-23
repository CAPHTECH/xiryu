//! Reading a saved `xiryu-conformance/v1` report of serial cases.
use std::collections::HashSet;

use super::model::{Model, State};
use super::ConfErr;
use crate::json::Json;

/// The value at `path`.
pub fn at<'a>(doc: &'a Json, path: &[&str]) -> Result<&'a Json, ConfErr> {
    path.iter().try_fold(doc, |v, k| v.get(k)).ok_or_else(|| ConfErr::msg(format!("missing field {}", path.join("."))))
}
pub fn string<'a>(doc: &'a Json, path: &[&str]) -> Result<&'a str, ConfErr> {
    at(doc, path)?.as_str().ok_or_else(|| ConfErr::msg(format!("{} is not a string", path.join("."))))
}
pub fn list<'a>(doc: &'a Json, path: &[&str]) -> Result<&'a [Json], ConfErr> {
    at(doc, path)?.as_array().ok_or_else(|| ConfErr::msg(format!("{} is not a list", path.join("."))))
}
pub fn index(doc: &Json, path: &[&str]) -> Result<usize, ConfErr> {
    let n = at(doc, path)?.as_i64().and_then(|n| usize::try_from(n).ok());
    n.ok_or_else(|| ConfErr::msg(format!("{} is not a count", path.join("."))))
}

/// The same text for equal values, whatever the order of their fields.
pub fn canonical(v: &Json) -> String {
    match v {
        Json::Array(xs) => format!("[{}]", xs.iter().map(canonical).collect::<Vec<_>>().join(",")),
        Json::Object(ps) => {
            let mut ps: Vec<_> = ps.iter().collect();
            ps.sort_by(|a, b| a.0.cmp(&b.0));
            let each = ps.into_iter().map(|(k, v)| format!("{}:{}", Json::Str(k.clone()).to_json_string(), canonical(v)));
            format!("{{{}}}", each.collect::<Vec<_>>().join(","))
        }
        _ => v.to_json_string(),
    }
}

/// What makes two failures the same: reason, action, states and the forbidden conditions observed.
pub fn failure(report: &Json) -> Result<Json, ConfErr> {
    let violation = report.get("violation").filter(|v| **v != Json::Null);
    let failed = report.get("status").and_then(Json::as_str) == Some("CONFORMANCE_VIOLATED");
    let Some(v) = violation.filter(|v| failed && v.get("episode").is_some_and(|e| *e != Json::Null)) else {
        return ConfErr::fail("expected a single-episode implementation violation");
    };
    let Some(last) = list(v, &["log"])?.last() else { return ConfErr::fail("the violation has no log") };
    let reason = at(v, &["reason_code"])?;
    let action = last.get("action").cloned().unwrap_or(Json::Null);
    let mut key = vec![reason.clone(), action, at(v, &["observed"])?.clone(), at(v, &["prev_belief_sample"])?.clone()];
    if reason.as_str() == Some("FORBID_REACHED") {
        let case = list(report, &["plan", "results"])?.get(index(v, &["episode"])?);
        let Some(row) = case.map(|c| list(c, &["observations"])).transpose()?.and_then(<[Json]>::last) else {
            return ConfErr::fail("the violation has no observation");
        };
        key.extend([at(row, &["forbids"])?.clone(), at(row, &["state"])?.clone()]);
    }
    Ok(Json::Array(key))
}

/// Per attempted action, how often it was refused and applied.
pub type Outcomes = Vec<(usize, [usize; 2])>;

fn action(m: &Model, row: &Json) -> Result<usize, ConfErr> {
    let name = string(row, &["action"])?;
    m.names.actions.iter().position(|a| a == name).ok_or_else(|| ConfErr::msg(format!("unknown action {name}")))
}

/// The outcomes in a successful report of exactly this plan, and whether it checked properties.
pub fn outcomes(m: &Model, report: &Json, plan: &Json, sha256: &str) -> Result<(Outcomes, bool), ConfErr> {
    if !matches!(report.get("plan"), Some(Json::Object(_))) {
        return ConfErr::fail("expected conformance JSON with a fixed plan");
    }
    if string(report, &["schema"])? != "xiryu-conformance/v1" || string(report, &["status"])? != "CONFORMS"
        || at(report, &["exit_code"])?.as_i64() != Some(0) || at(report, &["plan", "sha256"])?.as_str() != Some(sha256)
        || canonical(at(report, &["plan", "document"])?) != canonical(plan)
    {
        return ConfErr::fail("expected a successful conformance report for this exact base plan");
    }
    let (cases, results) = (list(plan, &["cases"])?, list(report, &["plan", "results"])?);
    let mut found: Outcomes = vec![];
    let mut fits = cases.len() == results.len();
    for (case, result) in cases.iter().zip(results) {
        let (steps, rows) = (list(case, &["steps"])?, list(result, &["observations"])?);
        fits = fits && at(result, &["id"])? == at(case, &["id"])? && string(result, &["status"])? == "PASS"
            && at(result, &["purpose"])? == at(case, &["purpose"])? && rows.len() == steps.len() + 1
            && rows[0].get("op").and_then(Json::as_str) == Some("reset")
            && rows[1..].iter().zip(steps).all(|(r, s)| r.get("action").is_some() && r.get("action") == s.get("action"));
        if !fits {
            break;
        }
        for row in rows {
            at(row, &["state"])?;
            at(row, &["candidates"])?;
        }
        for row in &rows[1..] {
            let a = action(m, row)?;
            let i = found.iter().position(|o| o.0 == a).unwrap_or_else(|| {
                found.push((a, [0, 0]));
                found.len() - 1
            });
            match string(row, &["outcome"])? {
                "applied" => found[i].1[1] += 1,
                "rejected" => found[i].1[0] += 1,
                _ => return ConfErr::fail("invalid step in conformance evidence"),
            }
        }
    }
    if !fits {
        return ConfErr::fail("report does not match the base cases");
    }
    match at(report, &["settings", "check_properties"])? {
        Json::Bool(b) if *b || plan.get("check_properties") != Some(&Json::Bool(true)) => Ok((found, *b)),
        _ => ConfErr::fail("incompatible property settings"),
    }
}

/// Fully known states, and the consecutive, unambiguous applied steps between them.
#[derive(Default)]
pub struct Seen {
    pub states: HashSet<State>,
    pub steps: HashSet<(State, usize, State)>,
    /// A state with the two actions applied from it in a row.
    pub pairs: HashSet<(State, usize, usize)>,
    pub refused: HashSet<(State, usize)>,
    pub starts: HashSet<State>,
    pub ambiguous: usize,
}

impl Seen {
    pub fn read(m: &Model, report: &Json) -> Result<Seen, ConfErr> {
        let mut seen = Seen::default();
        for case in list(report, &["plan", "results"])? {
            let mut previous: Option<State> = None;
            let mut last: Option<(State, usize)> = None;
            for (i, row) in list(case, &["observations"])?.iter().enumerate() {
                let current = known(m, row)?;
                match &current {
                    Some(s) => {
                        seen.states.insert(s.clone());
                        if i == 0 {
                            seen.starts.insert(s.clone());
                        }
                    }
                    None => seen.ambiguous += 1,
                }
                if i > 0 {
                    let applied = match string(row, &["outcome"])? {
                        "applied" => true,
                        "rejected" => false,
                        _ => return ConfErr::fail("invalid step in conformance evidence"),
                    };
                    let a = action(m, row)?;
                    if string(row, &["op"])? != "step" {
                        return ConfErr::fail("invalid step in conformance evidence");
                    }
                    if let (false, Some(p)) = (applied, &previous) {
                        if current.as_ref() != Some(p) {
                            return ConfErr::fail("rejected action changed confirmed state");
                        }
                        seen.refused.insert((p.clone(), a));
                    }
                    last = match (applied, previous, &current) {
                        (true, Some(p), Some(c)) => {
                            seen.steps.insert((p.clone(), a, c.clone()));
                            seen.pairs.extend(last.map(|(s, first)| (s, first, a)));
                            Some((p, a))
                        }
                        _ => None,
                    };
                }
                previous = current;
            }
        }
        Ok(seen)
    }
}

/// The state of an observation, if there is only one explanation.
fn known(m: &Model, row: &Json) -> Result<Option<State>, ConfErr> {
    let count = at(row, &["candidates"])?.as_i64().filter(|n| *n >= 1);
    let (Some(count), Json::Object(given)) = (count, at(row, &["state"])?) else {
        return ConfErr::fail("invalid observation in conformance evidence");
    };
    let mut state = vec![None; m.names.vars.len()];
    for (k, v) in given {
        let var = m.names.vars.iter().position(|n| n == k);
        let Some((var, value)) = var.and_then(|var| Some((var, m.index_of(var, v)?))) else {
            return ConfErr::fail("invalid observation in conformance evidence");
        };
        state[var] = Some(value);
    }
    if count > 1 {
        return Ok(None);
    }
    match state.into_iter().collect() {
        Some(state) => Ok(Some(state)),
        None => ConfErr::fail("singleton observation missing state fields"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn failures_differ_by_the_forbidden_conditions_observed() {
        let key = |reason: &str, forbid: &str| {
            let doc = format!(
                r#"{{"status":"CONFORMANCE_VIOLATED","violation":{{"episode":0,"reason_code":"{reason}","observed":{{}},"prev_belief_sample":null,"log":[{{"action":"go"}}]}},
                "plan":{{"results":[{{"observations":[{{"forbids":[],"state":{{}}}},{{"forbids":["{forbid}"],"state":{{}}}}]}}]}}}}"#
            );
            parse_json(&doc).ok().and_then(|d| failure(&d).ok()).map(|k| canonical(&k))
        };
        assert_eq!(key("FORBID_REACHED", "a").as_deref(), Some(r#"["FORBID_REACHED","go",{},null,["a"],{}]"#));
        assert_ne!(key("FORBID_REACHED", "a"), key("FORBID_REACHED", "b"));
        assert_eq!(key("GUARD_FALSE", "a"), key("GUARD_FALSE", "b"));
    }
}
