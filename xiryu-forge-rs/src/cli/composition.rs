//! Reachable labelled graphs with full Boolean state observations.
mod manifest;
use super::{help_scan, split_flag, take_opt_val, CliErr, ExitCode, Json, Path};
use crate::compose::{Limits, Product, Report, Status, Trace, Value};
use std::collections::{BTreeMap, BTreeSet};

fn obj<const N: usize>(pairs: [(&str, Json); N]) -> Json {
    Json::Object(pairs.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
}
fn strings<'a>(values: impl IntoIterator<Item = &'a String>) -> Json {
    Json::Array(values.into_iter().cloned().map(Json::Str).collect())
}
fn witness(model: &Product, path: &Trace) -> Result<Json, String> {
    model.replay(path)?;
    Ok(Json::Array(
        path.iter()
            .map(|s| {
                obj([
                    ("actions", strings(&s.actions)),
                    (
                        "state",
                        Json::Object(
                            s.observations
                                .iter()
                                .map(|(k, v)| {
                                    (
                                        k.clone(),
                                        match v {
                                            Value::Bool(b) => Json::Bool(*b),
                                            Value::Int(i) => Json::Int(*i),
                                        },
                                    )
                                })
                                .collect(),
                        ),
                    ),
                    ("violations", strings(s.violations.iter().map(|(_, n)| n))),
                ])
            })
            .collect(),
    ))
}

struct Side {
    model: Product,
    report: Report,
}

type State = BTreeMap<String, Value>;
// None distinguishes initial states from edges, including self loops.
type Edge<'a> = (Option<&'a State>, &'a [String], &'a State);
fn edge(path: &Trace) -> Edge<'_> {
    let (last, prev) = path.split_last().unwrap();
    (
        prev.last().map(|s| &s.observations),
        &last.actions,
        &last.observations,
    )
}
impl Side {
    fn explore(model: Product, limits: Limits) -> Result<Self, String> {
        let report = model.graph_report(limits)?;
        if report.status == Status::ContradictoryInitial {
            return Err("no admissible initial state".into());
        }
        Ok(Self { model, report })
    }
    fn complete(&self) -> bool {
        matches!(self.report.status, Status::Complete | Status::Blocked(_))
    }
    fn required(&self) -> BTreeSet<String> {
        self.model
            .domains
            .iter()
            .flat_map(|d| {
                d.actions
                    .iter()
                    .filter(|a| a.required)
                    .map(|a| format!("{}.{}", d.name, a.name))
            })
            .collect()
    }
    fn summary(&self) -> Result<Json, String> {
        let mut failures = BTreeMap::new();
        for path in &self.report.prefixes {
            for (_, name) in &path.last().unwrap().violations {
                failures.entry(name).or_insert(path);
            }
        }
        let violations = failures
            .into_iter()
            .map(|(n, p)| Ok((n.clone(), witness(&self.model, p)?)))
            .collect::<Result<_, String>>()?;
        let (status, blocked) = match &self.report.status {
            Status::Complete => ("Complete", vec![]),
            Status::Blocked(names) => ("Blocked", names.clone()),
            Status::DepthLimit => ("DepthLimit", vec![]),
            Status::TupleLimit => ("TupleLimit", vec![]),
            Status::ContradictoryInitial => unreachable!(),
        };
        Ok(obj([
            ("status", Json::Str(status.into())),
            ("safe", Json::Bool(self.report.safe())),
            ("states", Json::Int(self.report.states as i64)),
            ("blocked", strings(&blocked)),
            ("violations", Json::Object(violations)),
        ]))
    }
    // Rules only observe states. Recheck the old obligations on the new
    // graph even when the candidate deleted or weakened them.
    fn regressions(&self, old: &Side) -> Result<Json, String> {
        let already_failed: BTreeSet<_> = old
            .report
            .prefixes
            .iter()
            .flat_map(|p| &p.last().unwrap().violations)
            .map(|(_, name)| name)
            .collect();
        let mut broken = vec![];
        for rule in &old.model.rules {
            if already_failed.contains(&rule.name) {
                continue;
            }
            if let Some(path) = self.report.prefixes.iter().find(|p| {
                let state = &p.last().unwrap().observations;
                rule.forbidden
                    .iter()
                    .all(|(key, value)| state.get(key) == Some(value))
            }) {
                broken.push((rule.name.clone(), witness(&self.model, path)?));
            }
        }
        let mut lost = old.required();
        if let Status::Blocked(names) = &old.report.status {
            for name in names {
                lost.remove(name);
            }
        }
        for path in &self.report.prefixes {
            for name in &path.last().unwrap().actions {
                lost.remove(name);
            }
        }
        Ok(obj([
            ("violations", Json::Object(broken)),
            ("blocked", strings(&lost)),
        ]))
    }

    // Graph exploration is breadth first. The first unmatched edge has
    // a shortest distinguishing prefix in this direction.
    fn extra(&self, other: &Self) -> Result<Json, String> {
        let seen: BTreeSet<_> = other.report.prefixes.iter().map(edge).collect();
        for path in &self.report.prefixes {
            if !seen.contains(&edge(path)) {
                return witness(&self.model, path);
            }
        }
        Ok(Json::Null)
    }
}

fn compare(old: &Side, new: &Side) -> Result<Json, String> {
    let rules = |side: &Side| {
        side.model
            .rules
            .iter()
            .map(|r| (r.name.clone(), r.forbidden.clone()))
            .collect::<BTreeMap<_, _>>()
    };
    let (a, b) = (rules(old), rules(new));
    let changed: BTreeSet<_> = a
        .keys()
        .chain(b.keys())
        .filter(|k| a.get(*k) != b.get(*k))
        .collect();
    let (before, after) = (old.required(), new.required());
    let added = new.extra(old)?;
    let removed = old.extra(new)?;
    if changed.is_empty() && before == after && added == Json::Null && removed == Json::Null {
        return Ok(Json::Null);
    }
    Ok(obj([
        ("added", added),
        ("removed", removed),
        ("changed_rules", strings(changed)),
        ("regressions", new.regressions(old)?),
        ("added_require", strings(after.difference(&before))),
        ("removed_require", strings(before.difference(&after))),
    ]))
}

fn check_columns(base: &Product, after: &Product) -> Result<(), String> {
    let columns = |model: &Product| {
        model
            .domains
            .iter()
            .flat_map(|d| d.public.keys().map(|k| format!("{}.{k}", d.name)))
            .collect::<BTreeSet<_>>()
    };
    let a = columns(base);
    let b = columns(after);
    if a != b {
        return Err(format!(
            "incomparable component state columns (old only: {:?}, model only: {:?})",
            a.difference(&b).collect::<Vec<_>>(),
            b.difference(&a).collect::<Vec<_>>()
        ));
    }
    Ok(())
}

fn evaluate(files: &[&str], limits: Limits, json: bool) -> Result<ExitCode, String> {
    let (baseline, candidate) = match files {
        [model] => (None, *model),
        [a, b] => (Some(*a), *b),
        _ => return Err("expected [OLD] MODEL".into()),
    };
    let load = |file: &str| manifest::load(Path::new(file)).map_err(|e| format!("{file}: {e}"));
    let before = baseline.map(load).transpose()?;
    let after = load(candidate)?;
    if let Some(base) = &before {
        check_columns(base, &after)?;
    }
    let explore = |(file, model)| Side::explore(model, limits).map_err(|e| format!("{file}: {e}"));
    let old = baseline.zip(before).map(explore).transpose()?;
    let new = explore((candidate, after))?;
    let complete = new.complete() && old.as_ref().is_none_or(Side::complete);
    let delta = match &old {
        Some(a) if complete => compare(a, &new)?,
        _ => Json::Null,
    };
    let (result, code) = if !complete {
        ("INCOMPLETE", 3)
    } else if delta != Json::Null {
        ("CHANGED", 1)
    } else if matches!(new.report.status, Status::Blocked(_)) {
        ("BLOCKED", 1)
    } else if !new.report.safe() {
        ("VIOLATION", 1)
    } else if old.is_some() {
        ("MATCH", 0)
    } else {
        ("SAFE", 0)
    };
    let current = new.summary()?;
    let previous = old
        .as_ref()
        .map(Side::summary)
        .transpose()?
        .unwrap_or(Json::Null);
    if json {
        println!(
            "{}",
            obj([
                ("schema", Json::Str("xiryu-compose/v1".into())),
                ("result", Json::Str(result.into())),
                ("exit_code", Json::Int(code.into())),
                ("old", previous),
                ("model", current),
                ("delta", delta)
            ])
            .to_json_string()
        );
    } else {
        if old.is_some() {
            println!("Old: {}", previous.to_json_string());
        }
        println!("Model: {}", current.to_json_string());
        if delta != Json::Null {
            println!("Delta: {}", delta.to_json_string());
        }
        println!("[xiryu] Result: {result}");
        println!("[xiryu] Scope: explicit product exploration");
    }
    Ok(ExitCode::from(code))
}
fn parse(args: &[String]) -> Result<ExitCode, CliErr> {
    let mut limits = Limits {
        depth: 32,
        tuples: 10000,
    };
    let mut json = false;
    let mut files = vec![];
    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--json" if inline.is_none() => json = true,
            "--depth" | "--max-tuples" => {
                let n = take_opt_val(args, &mut i, inline, flag)?
                    .parse()
                    .map_err(|_| CliErr::msg(format!("{flag}: expected nonnegative integer")))?;
                if flag == "--depth" {
                    limits.depth = n;
                } else {
                    limits.tuples = n;
                }
            }
            "--" if inline.is_none() => {
                files.extend(args[i + 1..].iter().map(String::as_str));
                break;
            }
            _ if flag.starts_with('-') => {
                return Err(CliErr::msg(format!("unexpected option {}", args[i])))
            }
            _ => files.push(args[i].as_str()),
        }
        i += 1;
    }
    evaluate(&files, limits, json).map_err(CliErr::msg)
}
pub(super) fn run(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::COMPOSE) {
        return code;
    }
    parse(args).unwrap_or_else(|err| err.print_and_exit())
}
