//! `xiryu-test-plan/v1`: serial cases, their results and the reduction of a failing one.
use std::collections::BTreeSet;

use super::child::strict_json;
use super::drive::{LogItem, Violation};
use super::model::{Model, State};
use super::ConfErr;
use crate::json::Json;
use crate::py_text::{py_repr, py_strip};
use crate::trace_json::{jrepr, PyVal};

pub const SCHEMA: &str = "xiryu-test-plan/v1";
pub const MAX_EPISODES: usize = 10_000;
pub const MAX_DEPTH: usize = 1_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Purpose {
    Probe,
    StrictProbe,
    RequiredPath,
    Witness,
    MustEnable,
    Boundary,
}

impl Purpose {
    const ALL: [(&'static str, Purpose); 6] = [
        ("probe", Purpose::Probe),
        ("strict_probe", Purpose::StrictProbe),
        ("required_path", Purpose::RequiredPath),
        ("witness", Purpose::Witness),
        ("must_enable", Purpose::MustEnable),
        ("boundary", Purpose::Boundary),
    ];
    pub fn name(self) -> &'static str {
        Self::ALL.iter().find(|p| p.1 == self).map_or("", |p| p.0)
    }
    /// The last request is checked in a given state.
    pub fn targeted(self) -> bool {
        matches!(self, Purpose::MustEnable | Purpose::Boundary)
    }
}

#[derive(Debug, Clone)]
pub struct Case {
    pub id: String,
    pub purpose: Purpose,
    pub before: Option<State>,
    pub steps: Vec<usize>,
}

#[derive(Clone)]
pub struct Plan {
    /// The document as read; none for a generated plan.
    pub document: Option<Vec<(String, PyVal)>>,
    pub sha256: Option<String>,
    pub check_properties: bool,
    pub cases: Vec<Case>,
}

/// One checked request (or the reset) of a case.
#[derive(Debug, Clone, PartialEq)]
pub struct Row {
    pub action: Option<usize>,
    pub applied: bool,
    pub candidates: usize,
    /// Per variable, the value every explanation shares.
    pub state: Vec<Option<u32>>,
    pub forbids: Vec<String>,
    pub certainly_enabled: Option<bool>,
}

pub struct CaseResult {
    pub status: &'static str,
    pub reason: Option<&'static str>,
    /// Step and requested action for a local violation (step zero is reset).
    pub(super) failure: Option<(usize, Option<usize>)>,
    pub planned: usize,
    pub rows: Vec<Row>,
}

impl CaseResult {
    pub fn new(planned: usize) -> Self {
        CaseResult { status: "NOT_RUN", reason: None, failure: None, planned, rows: vec![] }
    }
}

fn fields(v: &PyVal, required: &[&str], optional: &[&str], at: &str) -> Result<(), ConfErr> {
    if let PyVal::Dict(ps) = v {
        if required.iter().all(|k| v.get(k).is_some())
            && ps.iter().all(|(k, _)| required.contains(&k.as_str()) || optional.contains(&k.as_str()))
        {
            return Ok(());
        }
    }
    let list = |xs: &[&str]| {
        let mut xs = xs.to_vec();
        xs.sort_unstable();
        format!("[{}]", xs.iter().map(|x| py_repr(x)).collect::<Vec<_>>().join(", "))
    };
    ConfErr::fail(format!("{at}: missing or unknown fields (required {}, optional {})", list(required), list(optional)))
}

fn string(v: Option<&PyVal>) -> Option<&str> {
    match v {
        Some(PyVal::Str(s)) => Some(s),
        _ => None,
    }
}

/// The value index `v` denotes for a variable, if it is one of its values as reported.
fn value_index(m: &Model, var: usize, v: &PyVal) -> Option<u32> {
    let given = match v {
        PyVal::Bool(b) => Json::Bool(*b),
        PyVal::Str(s) => Json::Str(s.clone()),
        PyVal::Int(i) => Json::Int(i.to_i64()?),
        _ => return None,
    };
    m.index_of(var, &given)
}

impl Plan {
    pub fn read(text: &str, path: &str, domain: &str, identity: &[(&'static str, String)], m: &Model) -> Result<Plan, ConfErr> {
        let doc = strict_json(text, path)?;
        fields(&doc, &["schema", "domain", "cases"], &["inputs", "requirements_sha256", "check_properties"], path)?;
        if string(doc.get("schema")) != Some(SCHEMA) || string(doc.get("domain")) != Some(domain) {
            return ConfErr::fail(format!("{path}: expected {SCHEMA} for domain {domain}"));
        }
        if let Some(given) = doc.get("inputs") {
            let same = matches!(given, PyVal::Dict(ps) if ps.len() == identity.len())
                && identity.iter().all(|(k, v)| string(given.get(k)) == Some(v));
            if !same {
                return ConfErr::fail(format!("{path}: inputs changed, regenerate the plan for this model and projection"));
            }
        }
        if doc.get("requirements_sha256").is_some_and(|v| !matches!(v, PyVal::Str(_))) {
            return ConfErr::fail(format!("{path}: invalid requirements digest"));
        }
        let check_properties = match doc.get("check_properties") {
            None => false,
            Some(PyVal::Bool(b)) => *b,
            Some(_) => return ConfErr::fail(format!("{path}: check_properties must be boolean")),
        };
        let given = match doc.get("cases") {
            Some(PyVal::List(xs)) if (1..=MAX_EPISODES).contains(&xs.len()) => xs,
            _ => return ConfErr::fail(format!("{path}: expected 1..{MAX_EPISODES} cases")),
        };
        let mut ids = BTreeSet::new();
        let mut cases = vec![];
        for (i, c) in given.iter().enumerate() {
            let at = format!("{path}: cases[{i}]");
            fields(c, &["id", "purpose", "steps"], &["requirement", "before"], &at)?;
            let id = string(c.get("id")).filter(|k| !py_strip(k).is_empty() && ids.insert(k.to_string()));
            let Some(id) = id else { return ConfErr::fail(format!("{at}: invalid or duplicate id")) };
            if c.get("requirement").is_some_and(|v| !matches!(v, PyVal::Str(_))) {
                return ConfErr::fail(format!("{at}: invalid requirement"));
            }
            let named = string(c.get("purpose")).and_then(|p| Purpose::ALL.iter().find(|x| x.0 == p));
            let Some(&(_, purpose)) = named else { return ConfErr::fail(format!("{at}: unknown purpose")) };
            let before = match c.get("before") {
                None if !purpose.targeted() => None,
                Some(PyVal::Dict(ps)) if purpose.targeted() => Some(ps),
                _ => return ConfErr::fail(format!("{at}: must_enable and boundary require a before state")),
            };
            // A property may fail during reset, before a first request exists.
            let least = usize::from(purpose != Purpose::StrictProbe);
            let steps = match c.get("steps") {
                Some(PyVal::List(xs)) if (least..=MAX_DEPTH).contains(&xs.len()) => xs,
                _ => return ConfErr::fail(format!("{at}: expected {least}..{MAX_DEPTH} steps")),
            };
            let mut actions = vec![];
            for (j, s) in steps.iter().enumerate() {
                let at = format!("{at}.steps[{j}]");
                fields(s, &["action"], &[], &at)?;
                // Only the name shown for an action is accepted, not its emitted name.
                let action = string(s.get("action")).and_then(|n| m.names.actions.iter().position(|a| a == n));
                let Some(a) = action else {
                    let shown = string(s.get("action")).map_or_else(|| "(not a string)".into(), jrepr);
                    return ConfErr::fail(format!("{at}: unknown action {shown}"));
                };
                actions.push(a);
            }
            let before = before.map(|ps| {
                let mut s = vec![0; m.names.vars.len()];
                let complete = ps.len() == s.len()
                    && ps.iter().all(|(k, v)| {
                        let var = m.names.vars.iter().position(|n| n == k);
                        let value = var.and_then(|var| value_index(m, var, v).map(|i| s[var] = i));
                        value.is_some()
                    });
                if complete { Ok(s) } else { ConfErr::fail(format!("cases[{i}].before: expected complete domain state")) }
            });
            cases.push(Case { id: id.to_owned(), purpose, before: before.transpose()?, steps: actions });
        }
        let PyVal::Dict(ref document) = doc else { return ConfErr::fail(format!("{path}: expected an object")) };
        Ok(Plan {
            sha256: Some(crate::sha256::sha256_hex(text.as_bytes())),
            document: Some(document.clone()),
            check_properties,
            cases,
        })
    }

    /// A plan of one case with other steps.
    pub fn single(&self, case: usize, steps: &[usize]) -> Plan {
        let case = Case { steps: steps.to_vec(), ..self.cases[case].clone() };
        Plan { document: None, sha256: None, check_properties: self.check_properties, cases: vec![case] }
    }
}

/// Record what every explanation of the current state shares. A belief with both good and bad explanations
/// cannot establish safety.
pub fn observe(m: &Model, belief: &[State], last: Option<(usize, bool)>, result: &mut CaseResult, properties: bool) -> Option<&'static str> {
    let first = &belief[0];
    let state = (0..first.len()).map(|v| belief.iter().all(|s| s[v] == first[v]).then_some(first[v])).collect();
    let mut row = Row {
        action: last.map(|l| l.0),
        applied: last.is_some_and(|l| l.1),
        candidates: belief.len(),
        state,
        forbids: vec![],
        certainly_enabled: None,
    };
    let bad: Vec<Vec<&str>> = if properties { belief.iter().map(|s| m.forbidden(s)).collect() } else { vec![] };
    let reason = bad.iter().any(|b| !b.is_empty()).then(|| {
        if bad.iter().all(|b| !b.is_empty()) { "FORBID_REACHED" } else { "PROPERTY_UNCERTAIN" }
    });
    let hits: BTreeSet<&str> = bad.into_iter().flatten().collect();
    row.forbids = hits.into_iter().map(str::to_owned).collect();
    result.rows.push(row);
    reason
}

/// What makes two failures the same: reason, action, states and the forbidden conditions observed.
#[derive(PartialEq)]
pub struct FailureKey(&'static str, Option<usize>, Option<State>, Vec<State>, Option<(Vec<String>, Vec<Option<u32>>)>);

pub fn failure_key(v: &Violation, results: &[CaseResult]) -> FailureKey {
    let row = (v.reason == "FORBID_REACHED").then(|| v.episode.and_then(|e| results[e].rows.last())).flatten();
    FailureKey(
        v.reason,
        v.log.last().and_then(LogItem::action),
        v.observed.clone(),
        v.sample().to_vec(),
        row.map(|r| (r.forbids.clone(), r.state.clone())),
    )
}

/// Shorten a failing sequence, keeping its last request. Every replay is charged to `budget`, and a deletion is
/// accepted only when it reproduces the failure twice. Returns the steps, if the failure reproduced at all, and
/// why the search stopped.
pub fn reduce_steps(
    steps: &[usize],
    budget: usize,
    mut reproduces: impl FnMut(&[usize]) -> Result<bool, ConfErr>,
) -> Result<(Option<Vec<usize>>, &'static str), ConfErr> {
    let mut calls = 0;
    let mut twice = |steps: &[usize], calls: &mut usize| -> Result<bool, ConfErr> {
        for _ in 0..2 {
            *calls += 1;
            if !reproduces(steps)? {
                return Ok(false);
            }
        }
        Ok(true)
    };
    let mut steps = steps.to_vec();
    if budget < 2 || !twice(&steps, &mut calls)? {
        return Ok((None, "unconfirmed"));
    }
    // For long histories try contiguous blocks first, with at most half of the remaining budget.
    let mut block = if steps.len() >= 16 { (steps.len() - 1) / 2 } else { 0 };
    let limit = calls + (budget - calls) / 2;
    while block > 1 && calls + 2 <= limit {
        let mut i = 0;
        while i + block < steps.len() && calls + 2 <= limit {
            let shorter = [&steps[..i], &steps[i + block..]].concat();
            if twice(&shorter, &mut calls)? {
                steps = shorter;
            } else {
                i += block;
            }
        }
        block /= 2;
    }
    let mut i = 0;
    while i + 1 < steps.len() && calls + 2 <= budget {
        let shorter = [&steps[..i], &steps[i + 1..]].concat();
        if twice(&shorter, &mut calls)? {
            steps = shorter;
        } else {
            i += 1;
        }
    }
    let stop = if i + 1 < steps.len() { "budget" } else { "single deletion pass" };
    Ok((Some(steps), stop))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The reduced history, the reason to stop and every replay.
    fn reduce(steps: &[usize], budget: usize, needed: impl Fn(&[usize]) -> bool) -> (Option<Vec<usize>>, &'static str, Vec<Vec<usize>>) {
        let mut calls = vec![];
        let (found, stop) = reduce_steps(steps, budget, |s| {
            calls.push(s.to_vec());
            Ok(needed(s))
        }).unwrap_or((None, "error"));
        (found, stop, calls)
    }

    #[test]
    fn reduction_is_bounded_and_keeps_the_trigger() {
        // 0 starts, 1 is noise, 2 prepares and 3 triggers.
        let history = [&[0][..], &[1; 32], &[2, 3]].concat();
        let (found, _, calls) = reduce(&history, 30, |s| s[0] == 0 && s.ends_with(&[2, 3]));
        assert_eq!(found, Some(vec![0, 2, 3]));
        assert!(calls.len() <= 30 && calls.iter().all(|c| c.last() == Some(&3)));
        // Every accepted deletion is confirmed.
        assert!(calls.iter().filter(|c| c[..] == [0, 2, 3]).count() >= 2);
    }

    #[test]
    fn a_failure_must_reproduce_twice_within_the_budget() {
        for budget in [0, 1] {
            let (found, stop, calls) = reduce(&[3], budget, |_| true);
            assert_eq!((found, stop, calls.len()), (None, "unconfirmed", 0));
        }
        assert_eq!(reduce(&[3], 2, |_| true).2.len(), 2);
        assert_eq!(reduce(&[1, 3], 2, |_| true).1, "budget");
        assert_eq!(reduce(&[1, 3], 4, |_| true).0, Some(vec![3]));
        assert_eq!(reduce(&[1, 3], 9, |_| false).2.len(), 1);
    }
}
