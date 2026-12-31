//! Product graphs with full state observations and required action reachability.
mod manifest;
use super::{help_scan, split_flag, take_opt_val, CliErr, ExitCode, Json, Path};
use crate::compose::contracts::impact_spec::{Impact, Scope};
use crate::compose::contracts::strategy_spec::{Reduction, Strategy};
use crate::compose::contracts::{impact, incremental, reduce};
use crate::compose::import_impl::DefaultComposeImportPolicy;
use crate::compose::import_spec::{ComposeImportPolicy, ExternalActionPlan};
use crate::compose::observation_spec::{Frame, Observation, OnlyIn};
use crate::compose::refinement_spec::Refinement;
use crate::compose::suggestion_spec::Suggestion;
use crate::compose::{
    cached_refine, compare_attempts, compare_observed, recheck, refine, suggest_observations,
    Limits, Product, Report, Status, Trace, Value,
};
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use xiryu_decl_ir::VarValues;

fn obj<const N: usize>(pairs: [(&str, Json); N]) -> Json {
    Json::Object(pairs.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
}
fn strings<'a>(values: impl IntoIterator<Item = &'a String>) -> Json {
    Json::Array(values.into_iter().cloned().map(Json::Str).collect())
}
type Columns = BTreeMap<String, VarValues>;
fn state_json(state: &State, columns: &Columns) -> Json {
    Json::Object(
        state
            .iter()
            .map(|(key, v)| {
                let value = match v {
                    Value::Bool(b) => Json::Bool(*b),
                    Value::Int(i) => match columns.get(key) {
                        Some(VarValues::Strings(names)) => Json::Str(names[*i as usize].clone()),
                        _ => Json::Int(*i),
                    },
                };
                (key.clone(), value)
            })
            .collect(),
    )
}
fn witness(model: &Product, columns: &Columns, path: &Trace) -> Result<Json, String> {
    model.replay(path)?;
    Ok(Json::Array(
        path.iter()
            .map(|s| {
                obj([
                    ("actions", strings(&s.actions)),
                    ("state", state_json(&s.observations, columns)),
                    ("violations", strings(s.violations.iter().map(|(_, n)| n))),
                ])
            })
            .collect(),
    ))
}

pub(super) struct Side {
    model: Product,
    pub(super) report: Report,
    pub(super) columns: Columns,
    external: ExternalActionPlan,
}

#[derive(Default)]
struct Regressions {
    broken: Vec<(String, Json)>,
    lost: BTreeSet<String>,
    violations: Vec<(String, Json)>,
    blocked: Vec<(String, Json)>,
}

impl Regressions {
    fn into_json(self) -> (Json, Json) {
        (
            obj([
                ("violations", Json::Object(self.broken)),
                ("blocked", strings(&self.lost)),
            ]),
            obj([
                ("violations", Json::Object(self.violations)),
                ("blocked", Json::Object(self.blocked)),
            ]),
        )
    }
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
    fn explore(
        (model, columns, external): (Product, Columns, ExternalActionPlan),
        limits: Limits,
    ) -> Result<Self, String> {
        let report = model.graph_report(limits)?;
        if report.status == Status::ContradictoryInitial {
            return Err("no admissible initial state".into());
        }
        Ok(Self {
            model,
            report,
            columns,
            external,
        })
    }
    pub(super) fn complete(&self) -> bool {
        matches!(self.report.status, Status::Complete | Status::Blocked(_))
    }
    fn required(model: &Product) -> BTreeSet<String> {
        model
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
            .map(|(n, p)| Ok((n.clone(), witness(&self.model, &self.columns, p)?)))
            .collect::<Result<_, String>>()?;
        let (status, blocked) = match &self.report.status {
            Status::Complete => ("Complete", vec![]),
            Status::Blocked(names) => ("Blocked", names.clone()),
            Status::DepthLimit => ("DepthLimit", vec![]),
            Status::TupleLimit => ("TupleLimit", vec![]),
            Status::ContradictoryInitial => unreachable!(),
        };
        let mut fields = vec![
            ("status".into(), Json::Str(status.into())),
            ("safe".into(), Json::Bool(self.report.safe())),
            ("states".into(), Json::Int(self.report.states as i64)),
            ("blocked".into(), strings(&blocked)),
            ("violations".into(), Json::Object(violations)),
        ];
        if !self.external.external_ops.is_empty() {
            fields.push((
                "external_actions".into(),
                strings(&self.external.external_ops),
            ));
        }
        Ok(Json::Object(fields))
    }
    // Rules only observe states. Recheck the old obligations on the new
    // graph even when the candidate deleted or weakened them.
    fn regressions(
        &self,
        old: &Side,
        external_plan: Option<&ExternalActionPlan>,
    ) -> Result<Regressions, String> {
        let mut violations = vec![];
        let mut blocked = vec![];
        let before = old.report.prefixes.iter().map(edge).collect();
        let guards = Self::guards(&old.model);
        let groups = old.model.operation_groups()?;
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
                violations.push((
                    rule.name.clone(),
                    divergence(path, &before, &guards, &groups, external_plan)?,
                ));
                broken.push((
                    rule.name.clone(),
                    witness(&self.model, &self.columns, path)?,
                ));
            }
        }
        let mut lost = Self::required(&old.model);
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
        if !lost.is_empty() {
            let after = self.report.prefixes.iter().map(edge).collect();
            let guards = Self::guards(&self.model);
            let groups = self.model.operation_groups()?;
            for name in &lost {
                let path = old
                    .report
                    .prefixes
                    .iter()
                    .find(|p| p.last().unwrap().actions.contains(name))
                    .ok_or("missing old reachability witness")?;
                blocked.push((
                    name.clone(),
                    obj([
                        ("old_path", witness(&old.model, &old.columns, path)?),
                        (
                            "divergence",
                            divergence(path, &after, &guards, &groups, external_plan)?,
                        ),
                    ]),
                ));
            }
        }
        Ok(Regressions {
            broken,
            lost,
            violations,
            blocked,
        })
    }

    // Graph exploration is breadth first. The first unmatched edge has
    // a shortest distinguishing prefix in this direction.
    fn extra(&self, other: &Self, affected: &mut BTreeSet<String>) -> Result<Json, String> {
        let seen: BTreeSet<_> = other.report.prefixes.iter().map(edge).collect();
        let mut first = None;
        for path in &self.report.prefixes {
            let key = edge(path);
            if !seen.contains(&key) {
                affected.extend(key.1.iter().cloned());
                first.get_or_insert(path);
            }
        }
        first
            .map(|p| witness(&self.model, &self.columns, p))
            .transpose()
            .map(|v| v.unwrap_or(Json::Null))
    }

    pub(super) fn graph(&self) -> Result<Json, String> {
        let groups = self.model.operation_groups()?;
        let mut initial = vec![];
        let mut edges = vec![];
        for path in &self.report.prefixes {
            let (from, actions, to) = edge(path);
            let target = state_json(to, &self.columns);
            match from {
                None => initial.push(target),
                Some(source) => edges.push(obj([
                    ("from", state_json(source, &self.columns)),
                    ("actions", strings(actions)),
                    ("to", target),
                ])),
            }
        }
        // Disabled steps may still be applied by a faulty implementation.
        // Keep their observations representable even if the graph never visits them.
        let domains = self
            .columns
            .iter()
            .filter_map(|(key, values)| {
                let domain = match values {
                    VarValues::Empty => return None,
                    VarValues::Strings(names) => strings(names),
                    VarValues::Ints(values) => {
                        Json::Array(values.iter().copied().map(Json::Int).collect())
                    }
                };
                Some((key.clone(), domain))
            })
            .collect();
        Ok(obj([
            ("domains", Json::Object(domains)),
            ("initial", Json::Array(initial)),
            ("groups", Json::Array(groups.iter().map(strings).collect())),
            ("edges", Json::Array(edges)),
        ]))
    }

    fn guards(model: &Product) -> BTreeMap<String, crate::compose::Pattern> {
        model
            .domains
            .iter()
            .flat_map(|d| {
                d.actions
                    .iter()
                    .filter(|a| !a.guard.is_empty())
                    .map(|a| (format!("{}.{}", d.name, a.name), a.guard.clone()))
            })
            .collect()
    }
}

// Each endpoint is fully observed. The first absent edge identifies the
// earliest step where this particular witness stops replaying on the other side.
fn divergence(
    path: &Trace,
    other: &BTreeSet<Edge<'_>>,
    guards: &BTreeMap<String, crate::compose::Pattern>,
    groups: &[Vec<String>],
    external_plan: Option<&ExternalActionPlan>,
) -> Result<Json, String> {
    for (i, step) in path.iter().enumerate() {
        let from = i.checked_sub(1).map(|j| &path[j].observations);
        if other.contains(&(from, step.actions.as_slice(), &step.observations)) {
            continue;
        }
        let failed: Vec<_> = step
            .actions
            .iter()
            .filter(|name| {
                guards.get(*name).is_some_and(|pattern| {
                    pattern
                        .iter()
                        .any(|(k, v)| from.and_then(|s| s.get(k)) != Some(v))
                })
            })
            .collect();
        let reason = if i == 0 {
            "initial_state"
        } else if !groups.contains(&step.actions) {
            "missing_operation_group"
        } else if !failed.is_empty() {
            "guard_false"
        } else {
            "local_transition"
        };
        let mut fields = vec![
            ("step".into(), Json::Int(i as i64)),
            ("actions".into(), strings(&step.actions)),
            ("reason".into(), Json::Str(reason.into())),
            ("failed_guards".into(), strings(failed)),
        ];
        if let Some(plan) = external_plan {
            fields.push((
                "external".into(),
                Json::Bool(DefaultComposeImportPolicy.step_is_external(plan, &step.actions)),
            ));
        }
        return Ok(Json::Object(fields));
    }
    Err("regression witness also replays on the other side".into())
}

fn compare(
    old: &Product,
    external: &ExternalActionPlan,
    old_graph: Option<&Side>,
    new: &Side,
) -> Result<Json, String> {
    let rules = |model: &Product| {
        model
            .rules
            .iter()
            .map(|r| (r.name.clone(), r.forbidden.clone()))
            .collect::<BTreeMap<_, _>>()
    };
    let (a, b) = (rules(old), rules(&new.model));
    let changed: BTreeSet<_> = a
        .keys()
        .chain(b.keys())
        .filter(|k| a.get(*k) != b.get(*k))
        .collect();
    let (before, after) = (Side::required(old), Side::required(&new.model));
    let mut affected = BTreeSet::new();
    // Reuse preserves reachable states and actions, so no old obligation can regress.
    let (added, removed) = match old_graph {
        Some(side) => (
            new.extra(side, &mut affected)?,
            side.extra(new, &mut affected)?,
        ),
        None => (Json::Null, Json::Null),
    };
    if changed.is_empty() && before == after && added == Json::Null && removed == Json::Null {
        return Ok(Json::Null);
    }
    let (left, right) = (Side::guards(old), Side::guards(&new.model));
    let guards: BTreeSet<_> = left
        .keys()
        .chain(right.keys())
        .filter(|k| left.get(*k) != right.get(*k))
        .collect();
    let groups = |model: &Product| model.sync.iter().cloned().collect::<BTreeSet<_>>();
    let combined_ext: BTreeSet<String> = external
        .external_ops
        .union(&new.external.external_ops)
        .cloned()
        .collect();
    let external_plan = (!combined_ext.is_empty()).then_some(ExternalActionPlan {
        external_ops: combined_ext,
    });
    let (regressions, divergences) = match old_graph {
        Some(side) => new.regressions(side, external_plan.as_ref())?,
        None => Regressions::default(),
    }
    .into_json();
    let mut impact_fields = vec![
        ("first_divergence".into(), divergences),
        ("changed_guards".into(), strings(guards)),
        ("affected_actions".into(), strings(&affected)),
        (
            "sync_changed".into(),
            Json::Bool(groups(old) != groups(&new.model)),
        ),
        (
            "initial_filter_changed".into(),
            Json::Bool(old.initial != new.model.initial),
        ),
    ];
    if let Some(plan) = &external_plan {
        let affected_ext: BTreeSet<_> = affected.intersection(&plan.external_ops).collect();
        impact_fields.push(("external_actions".into(), strings(affected_ext)));
    }
    let impact = Json::Object(impact_fields);
    Ok(obj([
        ("impact", impact),
        ("added", added),
        ("removed", removed),
        ("changed_rules", strings(changed)),
        ("regressions", regressions),
        ("added_require", strings(after.difference(&before))),
        ("removed_require", strings(before.difference(&after))),
    ]))
}

fn check_columns(base: &Product, after: &Product) -> Result<(), String> {
    let columns = |model: &Product| {
        model
            .domains
            .iter()
            .flat_map(|d| {
                d.public.keys().map(|k| {
                    format!(
                        "{}.{k} ({})",
                        d.name,
                        match d.public[k][0] {
                            Value::Bool(_) => "bool",
                            Value::Int(_) => "int",
                        }
                    )
                })
            })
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

pub(super) fn witness_json(
    side: OnlyIn,
    frames: &[Frame],
    old: &Columns,
    model: &Columns,
    refusals: bool,
) -> (Json, Json) {
    let (name, columns) = match side {
        OnlyIn::Old => ("old", old),
        OnlyIn::Model => ("model", model),
    };
    let path = frames
        .iter()
        .map(|frame| {
            let mut fields = vec![
                ("actions".into(), strings(&frame.actions)),
                ("state".into(), state_json(&frame.state, columns)),
            ];
            if refusals {
                let outcome = if frame.actions.is_empty() {
                    "initial"
                } else if frame.refused {
                    "refused"
                } else {
                    "applied"
                };
                fields.push(("outcome".into(), Json::Str(outcome.into())));
            }
            Json::Object(fields)
        })
        .collect();
    (Json::Str(name.into()), Json::Array(path))
}

fn observation_json(
    owners: &BTreeSet<String>,
    observation: Observation,
    old: &Columns,
    model: &Columns,
    refusals: bool,
) -> Json {
    let cutoff = |s: &str| ("INCOMPLETE", Json::Null, Json::Null, Json::Str(s.into()));
    let (result, only_in, witness, reason) = match observation {
        Observation::Equivalent => ("EQUIVALENT", Json::Null, Json::Null, Json::Null),
        Observation::Different(side, frames) => {
            let (name, path) = witness_json(side, &frames, old, model, refusals);
            ("DIFFERENT", name, path, Json::Null)
        }
        Observation::ProductLimit => cutoff("ProductLimit"),
        Observation::PairLimit => cutoff("PairLimit"),
    };
    obj([
        ("owners", strings(owners)),
        ("result", Json::Str(result.into())),
        ("only_in", only_in),
        ("witness", witness),
        ("reason", reason),
    ])
}

fn suggestion_json(suggestion: Suggestion, old: &Columns, model: &Columns, refusals: bool) -> Json {
    let mut added = Json::Array(vec![]);
    let (mut only_in, mut witness) = (Json::Null, Json::Null);
    let cutoff = |s: &str| ("INCOMPLETE", Json::Str(s.into()));
    let (result, reason) = match suggestion {
        Suggestion::Found(names, side, frames) => {
            added = strings(&names);
            (only_in, witness) = witness_json(side, &frames, old, model, refusals);
            ("FOUND", Json::Null)
        }
        Suggestion::AlreadyDifferent => ("ALREADY_DIFFERENT", Json::Null),
        Suggestion::None => ("NONE", Json::Null),
        Suggestion::ProductLimit => cutoff("ProductLimit"),
        Suggestion::PairLimit => cutoff("PairLimit"),
        Suggestion::CandidateLimit => cutoff("CandidateLimit"),
    };
    obj([
        ("result", Json::Str(result.into())),
        ("added", added),
        ("only_in", only_in),
        ("witness", witness),
        ("reason", reason),
    ])
}

fn reduced_output(report: Reduction, json: bool, owners: Option<(&[String], &[String])>) -> String {
    let strategy = match report.strategy {
        Strategy::Local => "local",
        Strategy::Contracts => "contracts",
    };
    let checked_states = report.checked_states;
    let required_actions = report.required_actions;
    if json {
        let schema = if owners.is_some() {
            "xiryu-compose-incremental/v1"
        } else {
            "xiryu-compose-reachability/v1"
        };
        let mut doc = obj([
            ("schema", Json::Str(schema.into())),
            ("strategy", Json::Str(strategy.into())),
            ("result", Json::Str("SAFE".into())),
            ("exit_code", Json::Int(0)),
            ("checked_states", Json::Int(checked_states as i64)),
            ("required_actions", Json::Int(required_actions as i64)),
        ]);
        if let (Some((checked, reused)), Json::Object(fields)) = (owners, &mut doc) {
            fields.push(("checked".into(), strings(checked)));
            fields.push(("reused".into(), strings(reused)));
        }
        doc.to_json_string() + "\n"
    } else {
        let details = owners.map_or_else(String::new, |(checked, reused)| {
            format!(
                "Owners checked ({}): {}\nOwners reused ({}): {}\n",
                checked.len(),
                strings(checked).to_json_string(),
                reused.len(),
                strings(reused).to_json_string()
            )
        });
        format!(
            "Required actions: {required_actions}, projected states checked: {checked_states}\n\
             {details}[xiryu] Result: SAFE\n\
             [xiryu] Scope: required action reachability ({strategy})\n"
        )
    }
}

fn read_cache(manifest: &Path, suffix: &str) -> (PathBuf, Option<Json>) {
    let mut name = manifest.file_name().unwrap_or_default().to_owned();
    name.push(suffix);
    let path = manifest.with_file_name(".xiryu-cache").join(name);
    let cache = std::fs::read_to_string(&path)
        .ok()
        .and_then(|text| crate::json::parse_json(&text).ok());
    (path, cache)
}

fn write_cache(path: &Path, cache: &Json) {
    if let Err(error) = crate::xry_meta::atomic_write_json_file(path, cache) {
        eprintln!("[xiryu] WARNING: cannot update composition cache: {error}");
    }
}

fn incremental_output(
    manifest: &Path,
    model: &Product,
    limits: Limits,
    json: bool,
) -> Result<Option<String>, String> {
    let (path, cache) = read_cache(manifest, ".cache.json");
    let Some(report) = incremental(model, limits, cache.as_ref())? else {
        return Ok(None);
    };
    if !report.checked.is_empty() {
        write_cache(&path, &report.cache);
    }
    Ok(Some(reduced_output(
        report.reduction,
        json,
        Some((&report.checked, &report.reused)),
    )))
}

fn impact_output(report: Impact, json: bool) -> String {
    let summarize = |scopes: &[Scope]| {
        let states = scopes.iter().map(|scope| scope.states).sum::<usize>();
        let entries = scopes
            .iter()
            .map(|scope| {
                obj([
                    ("owners", strings(&scope.owners)),
                    ("rules", strings(&scope.rules)),
                    ("required", strings(&scope.required)),
                    ("states", Json::Int(scope.states as i64)),
                ])
            })
            .collect();
        (states, Json::Array(entries))
    };
    let (checked_states, checked) = summarize(&report.checked);
    let (validated_states, reused) = summarize(&report.reused);
    if json {
        let doc = obj([
            ("schema", Json::Str("xiryu-compose-impact/v1".into())),
            ("result", Json::Str("SAFE".into())),
            ("exit_code", Json::Int(0)),
            ("checked_states", Json::Int(checked_states as i64)),
            ("validated_states", Json::Int(validated_states as i64)),
            ("checked", checked),
            ("reused", reused),
        ]);
        doc.to_json_string() + "\n"
    } else {
        format!(
            "Checked scopes ({checked_states} states): {}\n\
             Reused scopes ({validated_states} states validated): {}\n\
             [xiryu] Result: SAFE\n\
             [xiryu] Scope: product safety and required action reachability (impact)\n",
            checked.to_json_string(),
            reused.to_json_string()
        )
    }
}

fn refinement_output(
    model: &Product,
    columns: &Columns,
    report: Refinement,
    json: bool,
    reused: Option<&[String]>,
) -> Result<(u8, String), String> {
    let (result, code) = if report.violations.is_empty() {
        ("SAFE", 0)
    } else {
        ("VIOLATION", 1)
    };
    let round_states = Json::Array(
        report
            .round_states
            .into_iter()
            .map(|n| Json::Int(n as i64))
            .collect(),
    );
    let splits = Json::Array(
        report
            .splits
            .into_iter()
            .map(|s| {
                obj([
                    ("target", Json::Str(s.target)),
                    ("owner", Json::Str(s.owner)),
                    ("step", Json::Int(s.step as i64)),
                    (
                        "actions",
                        Json::Array(s.actions.iter().map(strings).collect()),
                    ),
                ])
            })
            .collect(),
    );
    let violations = Json::Object(
        report
            .violations
            .into_iter()
            .map(|(name, path)| Ok((name, witness(model, columns, &path)?)))
            .collect::<Result<_, String>>()?,
    );
    let output = if json {
        let schema = if reused.is_some() {
            "xiryu-compose-refinement-cached/v1"
        } else {
            "xiryu-compose-refinement/v1"
        };
        let mut doc = obj([
            ("schema", Json::Str(schema.into())),
            ("result", Json::Str(result.into())),
            ("exit_code", Json::Int(code.into())),
            ("round_states", round_states),
            ("splits", splits),
            ("violations", violations),
        ]);
        if let (Some(owners), Json::Object(fields)) = (reused, &mut doc) {
            fields.push(("reused".into(), strings(owners)));
        }
        doc.to_json_string() + "\n"
    } else {
        let details = reused.map_or_else(String::new, |owners| {
            format!("Partitions reused: {}\n", strings(owners).to_json_string())
        });
        format!(
            "Abstract states per round: {}\nSplits: {}\nConcrete violations: {}\n\
             {details}[xiryu] Result: {result}\n\
             [xiryu] Scope: product safety and required action reachability (refinement)\n",
            round_states.to_json_string(),
            splits.to_json_string(),
            violations.to_json_string()
        )
    };
    Ok((code, output))
}

enum Mode {
    Full,
    Auto,
    Incremental,
    Impact,
    Refine,
    RefineCached,
}

#[derive(Default)]
struct ObservationOptions {
    owners: BTreeSet<String>,
    suggest: bool,
    refusals: bool,
}

type Loaded = (Product, Columns, ExternalActionPlan);

fn load_models(
    baseline: Option<&str>,
    candidate: &str,
    owners: &BTreeSet<String>,
) -> Result<(Option<Loaded>, Loaded), String> {
    let load = |file: &str| manifest::load(Path::new(file)).map_err(|e| format!("{file}: {e}"));
    let before = baseline.map(load).transpose()?;
    let after = load(candidate)?;
    if let Some(base) = &before {
        check_columns(&base.0, &after.0)?;
        // Boolean .xry components have no declaration metadata. Compare
        // declared domains only for enum and integer columns on either side.
        for (key, values) in base.1.iter().chain(&after.1) {
            if !matches!(values, VarValues::Empty) && base.1.get(key) != after.1.get(key) {
                return Err(format!("incomparable declared values for {key}"));
            }
        }
        for owner in owners {
            for product in [&base.0, &after.0] {
                if !product.domains.iter().any(|d| &d.name == owner) {
                    return Err(format!("--observe: unknown owner {owner:?}"));
                }
            }
        }
    }
    Ok((before, after))
}

pub(super) fn plan_models(
    old: &str,
    model: &str,
    owners: &BTreeSet<String>,
    limits: Limits,
) -> Result<(Side, Side), String> {
    let (before, after) = load_models(Some(old), model, owners)?;
    let before = before.ok_or("missing old model")?;
    Ok((
        Side::explore(before, limits).map_err(|e| format!("old: {e}"))?,
        Side::explore(after, limits).map_err(|e| format!("model: {e}"))?,
    ))
}

pub(super) fn observe_pair(
    old: &Side,
    new: &Side,
    owners: &BTreeSet<String>,
    limits: Limits,
    refusals: bool,
    suggest: bool,
) -> Result<(Observation, Option<Suggestion>), String> {
    let groups = if refusals {
        Some((old.model.operation_groups()?, new.model.operation_groups()?))
    } else {
        None
    };
    let project = |selected: &BTreeSet<String>| {
        if let Some((before, after)) = &groups {
            compare_attempts(
                &old.report,
                &new.report,
                selected,
                limits.tuples,
                before,
                after,
            )
        } else {
            compare_observed(&old.report, &new.report, selected, limits.tuples)
        }
    };
    Ok(with_suggestions(old, new, owners, limits, suggest, project))
}

pub(super) fn with_suggestions(
    old: &Side,
    new: &Side,
    owners: &BTreeSet<String>,
    limits: Limits,
    suggest: bool,
    mut project: impl FnMut(&BTreeSet<String>) -> Observation,
) -> (Observation, Option<Suggestion>) {
    let outcome = project(owners);
    let suggestion = if suggest {
        let common = old
            .model
            .domains
            .iter()
            .filter(|d| new.model.domains.iter().any(|n| n.name == d.name))
            .map(|d| d.name.clone())
            .collect();
        Some(suggest_observations(
            &outcome,
            owners,
            &common,
            limits.tuples,
            project,
        ))
    } else {
        None
    };
    (outcome, suggestion)
}

fn evaluate(
    files: &[&str],
    limits: Limits,
    json: bool,
    graph: bool,
    mode: Mode,
    options: ObservationOptions,
) -> Result<(u8, String), String> {
    let ObservationOptions {
        ref owners,
        suggest,
        refusals,
    } = options;
    if refusals && owners.is_empty() {
        return Err("--refusals requires --observe OWNER".into());
    }
    if suggest && owners.is_empty() {
        return Err("--suggest-observations requires --observe OWNER".into());
    }
    if !owners.is_empty() && files.len() != 2 {
        return Err("--observe requires OLD MODEL".into());
    }
    if graph && (!json || files.len() != 1) {
        return Err("--graph requires --json and one model".into());
    }
    let (baseline, candidate) = match files {
        [model] => (None, *model),
        [a, b] => (Some(*a), *b),
        _ => return Err("expected [OLD] MODEL".into()),
    };
    let (before, after) = load_models(baseline, candidate, owners)?;
    let can_reduce = before.is_none() && !graph && after.2.external_ops.is_empty();
    let error = |e| format!("{candidate}: {e}");
    if can_reduce {
        let (model, columns, _) = &after;
        let output = match mode {
            Mode::Impact if !model.rules.is_empty() => {
                let (path, cache) = read_cache(Path::new(candidate), ".impact.json");
                let run = impact(model, limits, cache.as_ref()).map_err(error)?;
                run.map(|report| {
                    if cache.as_ref() != Some(&report.cache) {
                        write_cache(&path, &report.cache);
                    }
                    impact_output(report, json)
                })
            }
            Mode::Refine if !model.rules.is_empty() => {
                if let Some(report) = refine(model, limits).map_err(error)? {
                    return refinement_output(model, columns, report, json, None);
                }
                None
            }
            Mode::RefineCached if !model.rules.is_empty() => {
                let (path, cache) = read_cache(Path::new(candidate), ".partitions.json");
                if let Some(run) = cached_refine(model, limits, cache.as_ref()).map_err(error)? {
                    let output =
                        refinement_output(model, columns, run.report, json, Some(&run.reused))?;
                    if cache.as_ref() != Some(&run.cache) {
                        write_cache(&path, &run.cache);
                    }
                    return Ok(output);
                }
                None
            }
            Mode::Incremental if model.rules.is_empty() => {
                incremental_output(Path::new(candidate), model, limits, json).map_err(error)?
            }
            Mode::Auto | Mode::Incremental => reduce(model, limits)
                .map_err(error)?
                .map(|r| reduced_output(r, json, None)),
            Mode::Full | Mode::Impact | Mode::Refine | Mode::RefineCached => None,
        };
        if let Some(text) = output {
            return Ok((0, text));
        }
    }
    let explore = |(file, model)| Side::explore(model, limits).map_err(|e| format!("{file}: {e}"));
    let old = baseline.zip(before).map(explore).transpose()?;
    let old_complete = old.as_ref().is_none_or(Side::complete);
    let previous = old
        .as_ref()
        .map(Side::summary)
        .transpose()?
        .unwrap_or(Json::Null);
    let mut suggestion = None;
    let (new, delta, observation) = if let Some(mut old) = old {
        if recheck(&old.model, &after.0, &mut old.report).map_err(error)? {
            let (model, columns, external) = after;
            let new = Side {
                model,
                report: old.report,
                columns,
                external,
            };
            let delta = compare(&old.model, &old.external, None, &new)?;
            // recheck verifies the declared groups as well as the reachable
            // edges, so every projection also has the same refusals.
            suggestion = suggest.then_some(Suggestion::None);
            let observed = (!owners.is_empty()).then_some((Observation::Equivalent, old.columns));
            (new, delta, observed)
        } else {
            let new = explore((candidate, after))?;
            let delta = if old_complete && new.complete() {
                compare(&old.model, &old.external, Some(&old), &new)?
            } else {
                Json::Null
            };
            let observed = if owners.is_empty() {
                None
            } else {
                let (outcome, extra) = observe_pair(&old, &new, owners, limits, refusals, suggest)?;
                suggestion = extra;
                Some((outcome, old.columns))
            };
            (new, delta, observed)
        }
    } else {
        (explore((candidate, after))?, Json::Null, None)
    };
    if can_reduce
        && matches!(mode, Mode::Auto)
        && !new.model.rules.is_empty()
        && new.report.status == Status::TupleLimit
    {
        if let Some(report) = refine(&new.model, limits).map_err(error)? {
            return refinement_output(&new.model, &new.columns, report, json, None);
        }
        if let Some(report) = impact(&new.model, limits, None).map_err(error)? {
            return Ok((0, impact_output(report, json)));
        }
    }
    let complete = new.complete() && old_complete;
    let (full_result, full_code) = if !complete {
        ("INCOMPLETE", 3)
    } else if delta != Json::Null {
        ("CHANGED", 1)
    } else if matches!(new.report.status, Status::Blocked(_)) {
        ("BLOCKED", 1)
    } else if !new.report.safe() {
        ("VIOLATION", 1)
    } else if baseline.is_some() {
        ("MATCH", 0)
    } else {
        ("SAFE", 0)
    };
    let (result, code) = match (&observation, &suggestion) {
        (Some((Observation::ProductLimit | Observation::PairLimit, _)), _)
        | (
            _,
            Some(Suggestion::ProductLimit | Suggestion::PairLimit | Suggestion::CandidateLimit),
        ) => ("INCOMPLETE", 3),
        (Some((Observation::Different(..), _)), _) | (_, Some(Suggestion::Found(..))) => {
            ("CHANGED", 1)
        }
        _ => (full_result, full_code),
    };
    let observation = observation.map(|(outcome, columns)| {
        let observed = observation_json(owners, outcome, &columns, &new.columns, refusals);
        let suggested = suggestion.map(|s| suggestion_json(s, &columns, &new.columns, refusals));
        (observed, suggested)
    });
    let mut current = new.summary()?;
    if graph && new.report.safe() {
        if let Json::Object(fields) = &mut current {
            fields.push(("graph".into(), new.graph()?));
        }
    }
    let mut lines = vec![];
    if json {
        let schema = if refusals {
            "xiryu-compose-refusals/v1"
        } else if suggest {
            "xiryu-compose-suggestion/v1"
        } else if observation.is_some() {
            "xiryu-compose-observation/v1"
        } else {
            "xiryu-compose/v1"
        };
        let mut doc = obj([
            ("schema", Json::Str(schema.into())),
            ("result", Json::Str(result.into())),
            ("exit_code", Json::Int(code.into())),
            ("old", previous),
            ("model", current),
            ("delta", delta),
        ]);
        if let (Some((observed, suggested)), Json::Object(fields)) = (observation, &mut doc) {
            fields.push(("full_result".into(), Json::Str(full_result.into())));
            fields.push(("observation".into(), observed));
            if let Some(value) = suggested {
                fields.push(("suggestion".into(), value));
            }
        }
        lines.push(doc.to_json_string());
    } else {
        if baseline.is_some() {
            lines.push(format!("Old: {}", previous.to_json_string()));
        }
        lines.push(format!("Model: {}", current.to_json_string()));
        if delta != Json::Null {
            lines.push(format!("Delta: {}", delta.to_json_string()));
        }
        let scope = if let Some((observed, suggested)) = observation {
            lines.push(format!("Full result: {full_result}"));
            lines.push(format!("Observation: {}", observed.to_json_string()));
            if let Some(value) = suggested {
                lines.push(format!("Suggestion: {}", value.to_json_string()));
            }
            if refusals {
                "explicit product exploration and finite observed histories including refusals"
            } else {
                "explicit product exploration and finite observed histories"
            }
        } else {
            "explicit product exploration"
        };
        lines.push(format!("[xiryu] Result: {result}"));
        lines.push(format!("[xiryu] Scope: {scope}"));
    }
    Ok((code, lines.join("\n") + "\n"))
}
pub(super) const DEFAULT_LIMITS: Limits = Limits {
    depth: 32,
    tuples: 10000,
};

/// The exit code and what to print.
pub(super) fn parse(args: &[String]) -> Result<(u8, String), CliErr> {
    let mut limits = DEFAULT_LIMITS;
    let mut json = false;
    let mut graph = false;
    let mut mode = Mode::Full;
    let mut conflict = None;
    let mut reuse = false;
    let mut options = ObservationOptions::default();
    let mut files = vec![];
    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--graph" if inline.is_none() => graph = true,
            "--json" if inline.is_none() => json = true,
            "--incremental" if inline.is_none() => reuse = true,
            "--suggest-observations" if inline.is_none() => options.suggest = true,
            "--refusals" if inline.is_none() => options.refusals = true,
            "--observe" => {
                options
                    .owners
                    .insert(take_opt_val(args, &mut i, inline, flag)?.to_owned());
            }
            "--strategy" => {
                let strategy = take_opt_val(args, &mut i, inline, flag)?;
                mode = match strategy {
                    "full" => Mode::Full,
                    "auto" => Mode::Auto,
                    "impact" => Mode::Impact,
                    "refine" => Mode::Refine,
                    "refine-cached" => Mode::RefineCached,
                    _ => {
                        return Err(CliErr::msg(
                            "--strategy: expected full, auto, impact, refine or refine-cached",
                        ))
                    }
                };
                if strategy != "auto" {
                    conflict = Some(strategy);
                }
            }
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
    if reuse {
        if let Some(strategy) = conflict {
            return Err(CliErr::msg(format!(
                "--incremental conflicts with --strategy {strategy}"
            )));
        }
        mode = Mode::Incremental;
    }
    evaluate(&files, limits, json, graph, mode, options).map_err(CliErr::msg)
}
pub(super) fn run(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::COMPOSE) {
        return code;
    }
    match parse(args) {
        Ok((code, text)) => super::trace_cmd::write_stdout(&text).map_or_else(|e| e, |()| ExitCode::from(code)),
        Err(err) => err.print_and_exit(),
    }
}
