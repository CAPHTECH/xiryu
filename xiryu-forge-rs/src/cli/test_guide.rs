//! `xiryu test plan guide` and `reduce`: fit extra probes into a step budget, or drop exploratory ones. Both keep the
//! detections that named variants of the implementation showed before.
use std::collections::{BTreeMap, BTreeSet};
use std::time::Instant;

use super::fired_spec::Planned;
use super::judgment::to_pretty_json;
use super::options::{command, Line};
use super::test_plan::{create, missing, read_json, set, with, Doc};
use crate::conformance::adequacy::{analyze, review, Graph};
use crate::conformance::evidence::{list, outcomes, Outcomes, Seen};
use crate::conformance::select::{choose, cover, predicted, Reason, AXES};
use crate::conformance::{bindings, drive, failure_key, int, maybe, obj, strings, text, Case, ConfErr, FailureKey, Input, Plan, Purpose, Settings, MAX_EPISODES};
use crate::json::Json;

/// How a variant failed: the case, its step and what makes the failure the same.
type Detected = BTreeMap<String, (String, usize, FailureKey)>;

/// The original implementation and its variants.
struct Rig {
    commands: Vec<(String, Vec<String>)>,
    timeout: f64,
}

impl Rig {
    fn new(l: &Line) -> Result<Rig, ConfErr> {
        let timeout = l.number::<i64>("--timeout")?.unwrap_or(30);
        let variants = l.pairs("--variant");
        let names: BTreeSet<&str> = variants.iter().map(|v| v.0).collect();
        let original = l.get("--cmd").filter(|c| !c.is_empty());
        if names.len() != variants.len() || names.contains("original") || original.is_some() == names.is_empty() || timeout < 1 {
            return ConfErr::fail("pair --cmd with distinct --variant NAME COMMAND");
        }
        let all = original.map(|c| ("original", c)).into_iter().chain(variants);
        let commands = all.map(|(n, c)| Ok((n.to_owned(), command(c, &format!("the command of {n}"))?)));
        Ok(Rig { commands: commands.collect::<Result<_, ConfErr>>()?, timeout: timeout as f64 })
    }
    /// Run the cases twice on every command. Only a repeated failure of a request is a detection.
    fn replay(&self, p: &mut Planned, cases: &[Case]) -> Result<Detected, ConfErr> {
        let plan = Plan { document: None, sha256: None, check_properties: true, cases: cases.to_vec() };
        let mut found = Detected::new();
        for (name, argv) in &self.commands {
            let mut once = || {
                let input = Input { obs: &p.obs, argv };
                let r = drive(&mut p.model, &input, Some(&plan), Settings::planned(self.timeout, true))?;
                if r.status == "CONFORMS" {
                    return Ok(None);
                }
                let failed = r.violation.as_ref().filter(|v| r.status == "CONFORMANCE_VIOLATED" && v.reason != "IMPLEMENTATION_ERROR");
                match failed.and_then(|v| Some((v, v.episode?, v.step.filter(|s| *s > 0)?))) {
                    Some((v, episode, step)) => Ok(Some((cases[episode].id.clone(), step, failure_key(v, &r.results)))),
                    None => ConfErr::fail("unconfirmed failure"),
                }
            };
            let first = once()?;
            if once()? != first || (name == "original" && first.is_some()) {
                return ConfErr::fail("unstable replay or original failure");
            }
            found.extend(first.map(|f| (name.clone(), f)));
        }
        Ok(found)
    }
}

/// What `--strategy adequacy` decided.
struct Picked {
    taken: Vec<usize>,
    left: BTreeSet<usize>,
    fields: Vec<(&'static str, Json)>,
    held: bool,
}

struct Adequacy<'a> {
    line: &'a Line,
    base: &'a Doc,
    report: &'a Json,
    outcomes: &'a Outcomes,
    targets: &'a BTreeSet<usize>,
    room: i64,
    slots: usize,
}

impl Adequacy<'_> {
    fn pick(&self, p: &mut Planned, probes: &[Case]) -> Result<Picked, ConfErr> {
        let began = Instant::now();
        analyze(&mut p.model, self.report, self.outcomes)?;
        let g = Graph::explore(&mut p.model).map_err(ConfErr::msg)?;
        if g.starts() != 1 {
            return ConfErr::fail("selection requires one initial state");
        }
        let seen = Seen::read(&p.model, self.report)?;
        let required: BTreeSet<&str> = self.line.all("--require-case").into_iter().collect();
        if !required.iter().all(|r| probes.iter().any(|c| c.id == *r)) {
            return ConfErr::fail("unknown or duplicate required probe");
        }
        let rig = Some(Rig::new(self.line)?).filter(|r| !r.commands.is_empty());
        let base = &self.base.plan.cases;
        let mut replays = usize::from(rig.is_some());
        let prior = rig.as_ref().map(|r| r.replay(p, base)).transpose()?.unwrap_or_default();
        let names: Vec<&str> = self.line.pairs("--variant").into_iter().map(|v| v.0).collect();
        let mut gains = vec![];
        for (i, case) in probes.iter().enumerate() {
            let mut gain = predicted(case, &g, &seen, self.targets);
            if required.contains(case.id.as_str()) {
                gain[0].insert(vec![i]);
            }
            if let Some(rig) = rig.as_ref().filter(|_| case.steps.len() as i64 <= self.room) {
                replays += 1;
                let found = rig.replay(p, std::slice::from_ref(case))?;
                let new = |n: &str| found.contains_key(n) && !prior.contains_key(n);
                gain[1].extend((0..names.len()).filter(|&n| new(names[n])).map(|n| vec![n]));
            }
            gains.push(gain);
        }
        let cost: Vec<usize> = probes.iter().map(|c| c.steps.len()).collect();
        let choice = choose(&cost, &gains, self.room, self.slots);
        let id = |i: usize| text(probes[i].id.clone());
        let reasons = choice.reasons.iter().map(|(i, r)| match r {
            Reason::Taken { gain, left, tied } => obj(vec![
                ("id", id(*i)),
                ("gain", obj(AXES.into_iter().zip(gain.map(int)).collect())),
                ("remaining", Json::Int(*left)),
                ("tied", Json::Array(tied.iter().map(|&i| id(i)).collect())),
            ]),
            Reason::Skipped(why) => obj(vec![("id", id(*i)), ("skipped", text(*why))]),
        });
        let mut lacking: Vec<&str> = required.iter().copied().filter(|r| !choice.taken.iter().any(|&i| probes[i].id == *r)).collect();
        lacking.sort_unstable();
        let held = !lacking.is_empty();
        let mut fields = vec![
            ("strategy", text("adequacy")),
            ("reasons", Json::Array(reasons.collect())),
            ("missing_required", strings(lacking)),
            ("scope", text("Model predictions. Disabled inputs are not measured argument boundaries.")),
            ("resets_added", int(choice.taken.len())),
            ("extra_steps", int(choice.taken.iter().map(|&i| cost[i]).sum())),
        ];
        if let Some(rig) = rig.as_ref().filter(|_| !choice.taken.is_empty()) {
            replays += 1;
            let all: Vec<Case> = base.iter().chain(choice.taken.iter().map(|&i| &probes[i])).cloned().collect();
            let after = rig.replay(p, &all)?;
            let kept = prior.iter().all(|(k, v)| after.get(k) == Some(v));
            if !kept || !choice.covered[1].iter().all(|n| after.contains_key(names[n[0]])) {
                return ConfErr::fail("suite did not reproduce protected or selected detections");
            }
            fields.push(("replayed", strings(after.into_keys())));
        }
        let runs = replays * 2 * rig.map_or(1, |r| r.commands.len());
        fields.push(("cost", obj(vec![
            ("elapsed_ms", Json::Int(began.elapsed().as_millis() as i64)), ("runs", int(runs)), ("ai_usage", Json::Null),
        ])));
        let left = self.targets.iter().copied().filter(|a| !choice.covered[5].contains(&vec![*a])).collect();
        Ok(Picked { taken: choice.taken, left, fields, held })
    }
}

fn save(folder: &str, analysis: &Json, report: &Json) -> Result<(), ConfErr> {
    let failed = |e: std::io::Error| ConfErr::msg(format!("cannot write {folder}: {}", crate::py_text::py_strerror(&e)));
    std::fs::create_dir(folder).map_err(failed)?;
    let files = [("analysis.json", to_pretty_json(analysis)), ("run.json", to_pretty_json(report)), ("review.md", review(analysis)?)];
    files.iter().try_for_each(|(name, content)| std::fs::write(std::path::Path::new(folder).join(name), content)).map_err(failed)
}

pub(super) fn guide(l: &Line) -> Result<(u8, String), ConfErr> {
    let domain = l.need("--domain")?;
    l.need("--max-steps")?;
    let max = l.number::<i64>("--max-steps")?.unwrap_or(-1);
    let (report, probes) = (l.get("--report"), l.get("--probes"));
    let adequacy = match l.get("--strategy") {
        None | Some("actions") => false,
        Some("adequacy") => true,
        Some(s) => return ConfErr::fail(format!("argument --strategy: invalid choice: {} (choose from actions, adequacy)", crate::py_text::py_repr(s))),
    };
    if max < 0 || probes.is_some() != l.get("--out").is_some() {
        return ConfErr::fail("use a nonnegative --max-steps and supply --probes and --out together");
    }
    if adequacy && (report.is_none() || probes.is_none()) {
        return ConfErr::fail("adequacy selection requires --report and --probes");
    }
    if !adequacy && (l.get("--require-case").is_some() || !l.pairs("--variant").is_empty() || l.get("--cmd").is_some()) {
        return ConfErr::fail("use --strategy adequacy for selection controls");
    }
    if l.get("--bindings").is_some() && l.get("--analysis-out").is_none() {
        return ConfErr::fail("--bindings requires --analysis-out");
    }
    if l.get("--analysis-out").is_some() && (report.is_none() || probes.is_some()) {
        return ConfErr::fail("--analysis-out requires --report and a separate run from --probes");
    }
    let mut p = l.model(domain)?;
    let base = Doc::read(&p, &l.files[0])?;
    let names = p.model.names.actions.clone();
    let named = |acts: &mut dyn Iterator<Item = usize>| {
        let mut xs: Vec<&str> = acts.map(|a| names[a].as_str()).collect();
        xs.sort_unstable();
        strings(xs)
    };
    let inputs: BTreeSet<usize> = (0..names.len()).filter(|&a| p.model.roles[a] == "input").collect();
    let planned: BTreeSet<usize> = base.plan.cases.iter().flat_map(|c| c.steps.iter().copied()).collect();
    let used: usize = base.plan.cases.iter().map(|c| c.steps.len()).sum();
    let mut room = max - used as i64;
    let mut targets: BTreeSet<usize> = inputs.difference(&planned).copied().collect();
    let mut result = obj(vec![
        ("schema", text("xiryu-plan-guidance/v1")),
        ("base_steps", int(used)),
        ("max_steps", Json::Int(max)),
        ("unplanned", named(&mut targets.iter().copied())),
        ("non_inputs", named(&mut (0..names.len()).filter(|a| !inputs.contains(a)))),
        ("evidence", text("plan")),
        ("scope", text("Action names only. Replay the output and recheck prior detections.")),
    ]);
    let mut properties = base.plan.check_properties;
    let mut unbound = false;
    let mut evidence = None;
    if let Some(path) = report {
        let report = read_json(path)?;
        let (found, checked) = outcomes(&p.model, &report, &base.json, base.sha256())?;
        properties = checked;
        if let Some(folder) = l.get("--analysis-out") {
            let mut analysis = analyze(&mut p.model, &report, &found)?;
            if let Some(path) = l.get("--bindings") {
                let checked = bindings::analyze(&read_json(path)?, &base.json, base.sha256(), list(&report, &["plan", "results"])?)?;
                unbound = checked.get("status").and_then(Json::as_str) == Some("hold");
                let Json::Object(fields) = &checked else { return ConfErr::fail("internal error: a binding report without fields") };
                set(&mut result, "bindings", Json::Object(fields.iter().filter(|f| f.0 != "links").cloned().collect()));
                set(&mut analysis, "bindings", checked);
            }
            save(folder, &analysis, &report)?;
        }
        targets = inputs.iter().copied().filter(|a| !found.iter().any(|o| o.0 == *a && o.1[1] > 0)).collect();
        let tried = |a: &usize| found.iter().any(|o| o.0 == *a);
        set(&mut result, "evidence", text("conformance"));
        set(&mut result, "not_attempted", named(&mut inputs.iter().copied().filter(|a| !tried(a))));
        set(&mut result, "rejected_only", named(&mut targets.iter().copied().filter(tried)));
        evidence = Some((report, found));
    }
    set(&mut result, "targets", named(&mut targets.iter().copied()));
    let slots = MAX_EPISODES - base.plan.cases.len();
    let (mut left, mut taken, mut lacking) = (targets.clone(), vec![], false);
    if let (Some(path), Some(out)) = (probes, l.get("--out")) {
        let pool = Doc::read(&p, path)?;
        if pool.json.get("requirements_sha256").is_some() || pool.plan.cases.iter().any(|c| base.plan.cases.iter().any(|b| b.id == c.id)) {
            return ConfErr::fail("use a probe pool without requirements and with fresh case IDs");
        }
        if pool.plan.cases.iter().any(|c| c.purpose != Purpose::StrictProbe || c.steps.is_empty()) || pool.cases().iter().any(|c| c.get("requirement").is_some()) {
            return ConfErr::fail("supply nonempty strict_probe cases without requirements");
        }
        let fresh = missing(pool.cases(), base.cases());
        let candidates: Vec<Case> = fresh.iter().map(|&i| pool.plan.cases[i].clone()).collect();
        let picked = match (&evidence, adequacy) {
            (Some((report, outcomes)), true) => {
                let a = Adequacy { line: l, base: &base, report, outcomes, targets: &targets, room, slots };
                let picked = a.pick(&mut p, &candidates)?;
                picked.fields.into_iter().for_each(|(k, v)| set(&mut result, k, v));
                lacking = picked.held;
                (picked.taken, picked.left)
            }
            _ => cover(&candidates, &targets, room, slots),
        };
        left = picked.1;
        if !picked.0.is_empty() {
            let extra = picked.0.iter().map(|&i| pool.cases()[fresh[i]].clone());
            let cases = Json::Array(base.cases().iter().cloned().chain(extra).collect());
            let checked = Json::Bool(properties || pool.plan.check_properties);
            create(out, &to_pretty_json(&with(&base.json, vec![("cases", cases), ("check_properties", checked)])))?;
        }
        taken = picked.0.into_iter().map(|i| candidates[i].clone()).collect();
    }
    room -= taken.iter().map(|c| c.steps.len() as i64).sum::<i64>();
    let reason = if lacking {
        Some("missing_required")
    } else if unbound {
        Some("binding_mismatch")
    } else if room < 0 {
        Some("base_over_budget")
    } else if !left.is_empty() && (room == 0 || slots == taken.len()) {
        Some("no_capacity")
    } else if !left.is_empty() && probes.is_some() {
        Some("no_matching_probe_fits")
    } else {
        None
    };
    let request = match reason {
        Some("binding_mismatch" | "missing_required") => "Repair the missing obligation or binding and replay from reset.",
        _ if !taken.is_empty() => "Replay the extended plan, recheck prior detections and rerun guide with the new report.",
        Some("base_over_budget" | "no_capacity") => "Keep the base cases. No room for extra tests within this budget.",
        _ if left.is_empty() => "Check state and argument coverage separately. Action names alone do not establish adequacy.",
        _ => "Propose short strict_probe cases from reset with fresh IDs, including enabling steps. \
              Check API bindings and arguments. Do not drop base cases.",
    };
    for (k, v) in [
        ("status", text(if reason.is_some() { "hold" } else { "review" })),
        ("reason", maybe(reason, text)),
        ("written", Json::Bool(!taken.is_empty())),
        ("selected", strings(taken.iter().map(|c| c.id.clone()))),
        ("remaining_steps", Json::Int(room)),
        ("untargeted", named(&mut left.iter().copied())),
        ("request", text(request)),
    ] {
        set(&mut result, k, v);
    }
    Ok((if reason.is_some() { 3 } else { 0 }, to_pretty_json(&result)))
}

/// Try to delete each named exploratory probe. A deletion must leave every detection as it was.
pub(super) fn reduce(l: &Line) -> Result<(u8, String), ConfErr> {
    let (domain, out) = (l.need("--domain")?, l.need("--out")?);
    l.need("--exploratory")?;
    let budget = l.number::<i64>("--budget")?.unwrap_or(10);
    let mut p = l.model(domain)?;
    let doc = Doc::read(&p, &l.files[0])?;
    let rig = Rig::new(l);
    let named = l.all("--exploratory");
    let optional = |id: &str| doc.plan.cases.iter().zip(doc.cases()).any(|(c, j)| {
        c.id == id && c.purpose == Purpose::StrictProbe && j.get("requirement").is_none()
    });
    if !named.iter().all(|id| optional(id)) || budget < 1 || l.pairs("--variant").is_empty() {
        return ConfErr::fail("name exploratory strict probes, variants and a positive trial budget");
    }
    let rig = rig?;
    let mut kept = doc.plan.cases.clone();
    let prior = rig.replay(&mut p, &kept)?;
    let mut trials: Vec<(&str, Json)> = vec![];
    for id in &named {
        if trials.iter().any(|t| t.0 == *id) {
            continue;
        }
        if trials.len() as i64 >= budget || kept.len() <= 1 {
            break;
        }
        let trial: Vec<Case> = kept.iter().filter(|c| c.id != *id).cloned().collect();
        let mut row = vec![("id", text(*id))];
        match rig.replay(&mut p, &trial) {
            Err(_) => {
                crate::ending::exit_if_interrupted();
                row.push(("kept", text("unconfirmed")));
            }
            Ok(after) => {
                let same = after == prior;
                row.push(if same { ("removed", Json::Bool(true)) } else { ("kept", text("changed_detection")) });
                row.push(("detected", strings(after.into_keys())));
                if same {
                    kept = trial;
                }
            }
        }
        trials.push((id, obj(row)));
    }
    let changed = kept.len() < doc.plan.cases.len();
    if changed {
        let cases = doc.cases().iter().zip(&doc.plan.cases).filter(|(_, c)| kept.iter().any(|k| k.id == c.id)).map(|(j, _)| j.clone());
        create(out, &to_pretty_json(&with(&doc.json, vec![("cases", Json::Array(cases.collect())), ("check_properties", Json::Bool(true))])))?;
    }
    let untried: BTreeSet<&str> = named.iter().copied().filter(|id| !trials.iter().any(|t| t.0 == *id)).collect();
    let result = obj(vec![
        ("status", text(if changed { "review" } else { "hold" })),
        ("written", Json::Bool(changed)),
        ("protected", strings(prior.into_keys())),
        ("trials", Json::Array(trials.into_iter().map(|t| t.1).collect())),
        ("untried", strings(untried)),
    ]);
    Ok((if changed { 0 } else { 3 }, result.to_json_string() + "\n"))
}
