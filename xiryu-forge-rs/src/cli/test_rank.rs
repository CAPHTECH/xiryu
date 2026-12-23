//! `xiryu test rank`: order the hidden variables a source review points at by the failures that observing them adds.
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Instant;

use super::judgment::to_pretty_json;
use super::options::{finish, number, Kinds, Line};
use super::test_diagnose::{confirmed, evidence, history, is_status, merged, new_folder, reason, sampled, save, suggest, variants, violated, Bench, Contract, Variant, View};
use super::test_plan::{extracted, set};
use super::{help_scan, tools};
use crate::conformance::evidence::{at, index, list, string};
use crate::conformance::{int, obj, strings, text, ConfErr};
use crate::json::{parse_json, Json};

/// Per variable, the places in the source that hint at it.
type Sites = Vec<(String, Vec<Json>)>;

/// The hidden variables a contract can start to observe, and the hints that need more than that.
fn select(review: &Json, contract: &Contract) -> Result<(Sites, Vec<Json>), ConfErr> {
    let ignored = contract.names("ignore");
    let (mut sites, mut deferred): (Sites, _) = (vec![], vec![]);
    for op in list(review, &["operations"])? {
        let symbol = at(op, &["symbol"])?;
        if op.get("missing_action").is_some() {
            deferred.push(obj(vec![("symbol", symbol.clone()), ("reason", text("missing_action"))]));
            continue;
        }
        for signal in list(op, &["signals"])? {
            for hint in list(signal, &["candidates"])? {
                let (field, needs) = (string(hint, &["field"])?, string(hint, &["review"])?);
                let origin = vec![("symbol", symbol.clone()), ("action", at(op, &["action"])?.clone()), ("lines", at(signal, &["lines"])?.clone())];
                let hidden = needs == "observe_hidden";
                if hidden && ignored.contains(&format!("$.{field}").as_str()) && hint.get("mapping_example").is_some() {
                    match sites.iter_mut().find(|s| s.0 == field) {
                        Some(s) => s.1.push(obj(origin)),
                        None => sites.push((field.to_owned(), vec![obj(origin)])),
                    }
                } else if needs != "check_semantics" {
                    let why = if hidden { "manual_projection" } else { needs };
                    deferred.push(merged(obj(origin), &obj(vec![("field", text(field)), ("reason", text(why))])));
                }
            }
        }
    }
    Ok((sites, deferred))
}

/// How one variant did on the plans.
struct Row {
    name: String,
    outcome: &'static str,
    history: Option<String>,
}

struct Evaluation {
    json: Json,
    rows: Vec<Row>,
    code: u8,
}

type Plans = [(&'static str, Json); 2];

/// Replay every variant in a folder of its own. Only a confirmed failure of a single case is a detection.
fn evaluate(b: &Bench<'_>, view: &mut View, plans: &Plans, trials: &[Variant], folder: &Path) -> Result<Evaluation, ConfErr> {
    let began = Instant::now();
    new_folder(folder)?;
    let (mut checks, mut shown, mut rows, mut code) = (vec![], vec![], vec![], 0);
    for (stage, plan) in plans {
        let file = format!("{stage}.json");
        save(folder, &file, plan)?;
        let reference = b.drive(view, &b.original, &file, plan)?;
        checks.push((*stage, evidence(&reference)?));
        if !is_status(&reference, "CONFORMS") {
            code = index(&reference, &["exit_code"])? as u8;
            break;
        }
    }
    for (i, (name, argv)) in trials.iter().enumerate().filter(|_| code == 0) {
        let mut row = Row { name: name.clone(), outcome: "survived", history: None };
        let (mut attempts, mut found) = (vec![], vec![]);
        for (stage, plan) in plans {
            let doc = b.drive(view, argv, &format!("{stage}.json"), plan)?;
            attempts.push(merged(obj(vec![("stage", text(*stage))]), &evidence(&doc)?));
            if is_status(&doc, "CONFORMS") {
                continue;
            }
            row.outcome = "unresolved";
            if is_status(&doc, "CONFORMANCE_VIOLATED") && violated(&doc, "episode").is_some() && reason(&doc) != Some("IMPLEMENTATION_ERROR") {
                if let Some(witness) = confirmed(b, view, folder, i + 1, argv, &extracted(&doc)?, Some(&doc), true)? {
                    let digest = history(&doc)?;
                    found = vec![("stage", text(*stage)), ("witness", witness), ("history", text(digest.clone()))];
                    (row.outcome, row.history) = ("detected", Some(digest));
                }
            }
            break;
        }
        let head = obj(vec![("outcome", text(row.outcome)), ("attempts", Json::Array(attempts))]);
        shown.push((name.clone(), merged(head, &obj(found))));
        rows.push(row);
    }
    let mut json = vec![("checks", obj(checks)), ("variants", Json::Object(shown))];
    if code == 0 {
        json.push(("elapsed_ms", Json::Float((began.elapsed().as_secs_f64() * 1e5).round() / 100.0)));
    }
    Ok(Evaluation { json: obj(json), rows, code })
}

/// An order with the histories it was learned from.
#[derive(Default)]
struct Order(Vec<(String, BTreeSet<String>)>);

/// Per variable, a positive weight.
type Weights = BTreeMap<String, i64>;

/// The detected variants of a variable with their histories.
type Found = BTreeMap<String, String>;

/// Order the variables by the distinct histories they add per cost, or as `training` says. Variants that fail alike
/// count once, however many there are.
fn prioritize(mut open: Vec<(String, Found)>, comparable: usize, importance: &Weights, cost: &Weights, training: Option<&Order>)
    -> (Order, Vec<(&'static str, Json)>) {
    let weight = |w: &Weights, f: &str| w.get(f).copied().unwrap_or(1);
    let rate = |n: usize| if comparable == 0 { Json::Null } else { Json::Float(n as f64 / comparable as f64) };
    let (mut order, mut ranking, mut metrics) = (Order::default(), vec![], vec![]);
    let mut seen: BTreeSet<String> = BTreeSet::new();
    while !open.is_empty() {
        let fresh = |found: &Found| found.iter().filter(|f| !seen.contains(f.0)).map(|f| f.1).collect::<BTreeSet<_>>().len();
        // Gain and cost, compared as fractions.
        let score = |(field, found): &(String, Found)| (fresh(found) as i128 * i128::from(weight(importance, field)), i128::from(weight(cost, field)));
        let histories = |found: &Found| found.values().cloned().collect::<BTreeSet<_>>();
        let next = match training {
            Some(t) => open.iter().position(|o| o.0 == t.0[order.0.len()].0),
            None => (0..open.len()).min_by(|&i, &j| {
                let (a, b) = (score(&open[i]), score(&open[j]));
                (b.0 * a.1).cmp(&(a.0 * b.1))
                    .then_with(|| histories(&open[j].1).len().cmp(&histories(&open[i].1).len()))
                    .then_with(|| open[i].0.cmp(&open[j].0))
            }),
        };
        let Some(next) = next else { break };
        let (gain, units) = score(&open[next]);
        let new = fresh(&open[next].1);
        let (field, found) = open.remove(next);
        let own = histories(&found);
        let additional: Vec<String> = found.keys().filter(|k| !seen.contains(*k)).cloned().collect();
        let mut row = vec![
            ("histories", int(own.len())),
            ("additional_histories", int(new)),
            ("importance", Json::Int(weight(importance, &field))),
            ("cost", Json::Int(weight(cost, &field))),
            ("detection_rate", rate(found.len())),
            ("additional_rate", rate(additional.len())),
            ("score", Json::Float(gain as f64 / units as f64)),
        ];
        if let Some(t) = training {
            row.push(("unseen_histories", int(own.difference(&t.0[order.0.len()].1).count())));
        }
        metrics.push((field.clone(), obj(row)));
        ranking.push(obj(vec![("field", text(field.clone())), ("detected", strings(found.keys().cloned())), ("additional", strings(additional))]));
        seen.extend(found.into_keys());
        order.0.push((field, own));
    }
    let fields = vec![
        ("ranking", Json::Array(ranking)),
        ("priority", Json::Object(metrics)),
        ("additional_rate", rate(seen.len())),
        ("additional_detected", strings(seen)),
    ];
    (order, fields)
}

struct Ranking<'a> {
    b: &'a Bench<'a>,
    obs: &'a str,
    review: Json,
    plans: Plans,
    importance: Weights,
    cost: Weights,
}

impl Ranking<'_> {
    /// Rank on these variants, or keep the order of `training`. No order if the original fails.
    fn cohort(&self, out: &Path, trials: &[Variant], mut sites: Sites, mut deferred: Vec<Json>, training: Option<&Order>)
        -> Result<(Json, u8, Option<Order>), ConfErr> {
        new_folder(out)?;
        save(out, "source.json", &self.review)?;
        let mut head = vec![
            ("order", text(if training.is_some() { "fixed" } else { "greedy" })),
            ("schema", text("xiryu-ranking/v1")),
            ("source", text("source.json")),
            ("scope", text("Fixed variants and plans. Individual observation gains only.")),
        ];
        let base = evaluate(self.b, &mut self.b.open(self.obs)?, &self.plans, trials, &out.join("baseline"))?;
        head.push(("baseline", base.json));
        let of = |outcome: &'static str| base.rows.iter().filter(move |r| r.outcome == outcome).map(|r| r.name.clone());
        let survivors: Vec<Variant> = trials.iter().filter(|t| of("survived").any(|n| n == t.0)).cloned().collect();
        let mut excluded: BTreeSet<String> = of("unresolved").collect();
        let known: BTreeSet<String> = of("detected").collect();
        let defer = |s: &(String, Vec<Json>), why: &str| obj(vec![("field", text(s.0.clone())), ("reason", text(why))]);
        let (mut candidates, mut found, mut code) = (vec![], vec![], base.code);
        if let Some(t) = training.filter(|_| code == 0) {
            let (kept, rest): (Sites, Sites) = sites.into_iter().partition(|s| t.0.iter().any(|f| f.0 == s.0));
            deferred.extend(rest.iter().map(|s| defer(s, "no_training_order")));
            sites = kept;
        }
        if code == 0 && !sites.is_empty() && survivors.is_empty() && training.is_none() {
            deferred.extend(sites.iter().map(|s| defer(s, "no_survivors")));
        } else if code == 0 && !sites.is_empty() {
            for (field, file) in suggest(self.obs, out)? {
                let Some(site) = sites.iter().find(|s| s.0 == field) else { continue };
                let mut view = self.b.open(&out.join(&file).to_string_lossy())?;
                let [(a, x), (b, y)] = &self.plans;
                let plans = [(*a, view.rebind(x)?), (*b, view.rebind(y)?)];
                let folder = file.trim_end_matches(".toml").to_owned();
                let run = evaluate(self.b, &mut view, &plans, &survivors, &out.join(&folder))?;
                let more = obj(vec![("sites", Json::Array(site.1.clone())), ("projection", text(file)), ("directory", text(folder))]);
                candidates.push((field.clone(), merged(run.json, &more)));
                code = run.code;
                if code != 0 {
                    break;
                }
                excluded.extend(run.rows.iter().filter(|r| r.outcome == "unresolved").map(|r| r.name.clone()));
                found.push((field, run.rows));
            }
        }
        head.extend([("deferred", Json::Array(deferred.clone())), ("candidates", Json::Object(candidates))]);
        if code != 0 {
            return Ok((obj(head), code, None));
        }
        let comparable = base.rows.len() - excluded.len();
        let detections = found.into_iter().map(|(field, rows)| {
            let each = rows.into_iter().filter(|r| !excluded.contains(&r.name)).filter_map(|r| Some((r.name, r.history?)));
            (field, each.collect())
        });
        let (order, ranked) = prioritize(detections.collect(), comparable, &self.importance, &self.cost, training);
        let rate = if comparable == 0 { Json::Null } else { Json::Float(known.len() as f64 / comparable as f64) };
        let held = !deferred.is_empty() || !excluded.is_empty() || !survivors.is_empty();
        head.extend([
            ("baseline_detected", strings(known)), ("excluded", strings(excluded)), ("comparable", int(comparable)), ("baseline_rate", rate),
        ]);
        head.extend(ranked);
        Ok((obj(head), if held { 3 } else { 0 }, Some(order)))
    }
}

fn weights(l: &Line, option: &str, sites: &Sites) -> Result<Weights, ConfErr> {
    let mut out = Weights::new();
    for (field, value) in l.pairs(option) {
        let n: i64 = number(option, value)?;
        if !sites.iter().any(|s| s.0 == field) || !(1..=1_000_000).contains(&n) || out.insert(field.to_owned(), n).is_some() {
            return ConfErr::fail("use each eligible observation once per option with weight 1..1000000");
        }
    }
    Ok(out)
}

/// `test source` reads the languages. It has printed its own error if there is no review.
fn review(l: &Line) -> Result<Result<Json, u8>, ConfErr> {
    let mut args = vec!["test".to_owned(), "source".into()];
    for name in ["--domain", "--source", "--language", "--driver", "--operation"] {
        args.extend(l.all(name).into_iter().map(|v| format!("{name}={v}")));
    }
    args.extend(["--".to_owned(), l.files[0].clone(), l.files[1].clone()]);
    let (code, shown) = tools::python_output(&args, "the source review of `xiryu test rank`").map_err(ConfErr::msg)?;
    if ![0, 3].contains(&code) {
        return Ok(Err(code));
    }
    parse_json(&shown).map(Ok).map_err(|e| ConfErr::msg(format!("the source review is not JSON: {e}")))
}

const KINDS: Kinds = Kinds {
    flags: &[],
    valued: &["--domain", "--source", "--language", "--driver", "--operation", "--req", "--cmd", "--pbt-plan", "--out", "--timeout", "--boundaries"],
};

fn run(argv: &[String]) -> Result<(u8, String), ConfErr> {
    let l = Line::parse(argv, &KINDS, &["--variant", "--holdout", "--importance", "--cost"], &["spec", "obs"])?;
    let b = Bench::new(&l)?;
    let obs = l.files[1].as_str();
    let (out, pbt) = (PathBuf::from(l.need("--out")?), l.need("--pbt-plan")?);
    l.need("--source")?;
    let mut groups = variants(&l, &["--variant", "--holdout"])?;
    let (held, trials) = (groups.remove(1), groups.remove(0));
    if trials.is_empty() {
        return ConfErr::fail("the following arguments are required: --variant");
    }
    if held.iter().any(|h| trials.iter().any(|t| t.1 == h.1)) {
        return ConfErr::fail("holdout commands must differ from development commands");
    }
    let review = match review(&l)? {
        Ok(review) => review,
        Err(code) => return Ok((code, String::new())),
    };
    let (sites, deferred) = select(&review, &Contract::read(obs)?)?;
    let (importance, cost) = (weights(&l, "--importance", &sites)?, weights(&l, "--cost", &sites)?);
    let plan = match b.plan(obs)? {
        Ok(plan) => plan,
        Err(code) => return Ok((code, String::new())),
    };
    let sample = sampled(pbt, &plan)?;
    let r = Ranking { b: &b, obs, review, plans: [("requirements", plan), ("pbt", sample)], importance, cost };
    let (mut report, mut code, order) = r.cohort(&out, &trials, sites.clone(), deferred.clone(), None)?;
    if let Some(order) = order.filter(|_| !held.is_empty()) {
        // Only the first variants choose the order.
        let (mut shown, status, _) = r.cohort(&out.join("holdout"), &held, sites, deferred, Some(&order))?;
        set(&mut shown, "exit_code", int(status.into()));
        set(&mut report, "holdout", shown);
        if status != 0 {
            code = status;
        }
    }
    set(&mut report, "exit_code", int(code.into()));
    save(&out, "report.json", &report)?;
    Ok((code, to_pretty_json(&report)))
}

/// `argv`: the words after `test rank`.
pub(super) fn cmd_rank(argv: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::TEST_RANK) {
        return code;
    }
    finish(run(argv))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn found(items: &[(&str, &str)]) -> Found {
        items.iter().map(|(v, h)| ((*v).to_owned(), (*h).to_owned())).collect()
    }

    #[test]
    fn distinct_histories_per_cost_decide() {
        let open = || vec![
            ("many".to_owned(), found(&[("1", "h"), ("2", "h"), ("3", "h")])),
            ("two".to_owned(), found(&[("4", "i"), ("1", "j")])),
            ("same".to_owned(), found(&[("4", "k"), ("1", "l")])),
        ];
        let none = Weights::new();
        let names = |o: &Order| o.0.iter().map(|f| f.0.clone()).collect::<Vec<_>>();
        let (order, fields) = prioritize(open(), 5, &none, &none, None);
        // Equal scores go by name. Nothing is left for the last one to add.
        assert_eq!(names(&order), ["same", "many", "two"]);
        let shown = obj(fields).to_json_string();
        assert!(shown.contains(r#""two":{"histories":2,"additional_histories":0,"importance":1,"cost":1,"detection_rate":0.4,"additional_rate":0,"score":0}"#), "{shown}");
        let cost = Weights::from([("same".to_owned(), 5), ("two".to_owned(), 3)]);
        assert_eq!(names(&prioritize(open(), 5, &none, &cost, None).0), ["many", "two", "same"]);
        // A learned order stays, and tells which histories are new.
        let learned = Order(vec![("two".into(), BTreeSet::from(["i".into()])), ("many".into(), BTreeSet::new()), ("same".into(), BTreeSet::new())]);
        let (order, fields) = prioritize(open(), 0, &none, &none, Some(&learned));
        assert_eq!(names(&order), ["two", "many", "same"]);
        let shown = obj(fields).to_json_string();
        assert!(shown.contains(r#""detection_rate":null"#) && shown.contains(r#""unseen_histories":1"#), "{shown}");
    }

    #[test]
    fn equal_scores_prefer_more_histories() {
        let open = vec![("a".to_owned(), found(&[("1", "h")])), ("b".to_owned(), found(&[("2", "i"), ("3", "j")]))];
        let (order, _) = prioritize(open, 3, &Weights::new(), &Weights::from([("b".to_owned(), 2)]), None);
        assert_eq!(order.0[0].0, "b");
    }

    #[test]
    fn hints_that_need_more_than_a_mapping_are_deferred() -> Result<(), String> {
        let hint = |field: &str, review: &str| format!(r#"{{"field":"{field}","review":"{review}","mapping_example":"x"}}"#);
        let hints = [hint("seen", "observe_hidden"), hint("nested", "observe_hidden"), hint("new", "declare_state"), hint("known", "check_semantics")];
        let review = parse_json(&format!(
            r#"{{"operations":[{{"symbol":"cancel","missing_action":"cancel"}},{{"symbol":"go","action":"go","signals":[{{"lines":[3],"candidates":[{}]}}]}}]}}"#,
            hints.join(",")
        ))?;
        let folder = crate::solver::TempDirGuard::new().map_err(|e| e.message().to_owned())?;
        let path = folder.path().join("obs.toml");
        std::fs::write(&path, "hidden = [\"seen\", \"nested\"]\nignore = [\"$.seen\", \"$.a.nested\"]\n[map]\nknown = \"$.known\"\n").map_err(|e| e.to_string())?;
        let Ok((sites, deferred)) = Contract::read(&path.to_string_lossy()).and_then(|c| select(&review, &c)) else { return Err("no result".into()) };
        assert_eq!(sites.iter().map(|s| s.0.as_str()).collect::<Vec<_>>(), ["seen"]);
        let why: Vec<_> = deferred.iter().filter_map(|d| d.get("reason")?.as_str()).collect();
        assert_eq!(why, ["missing_action", "manual_projection", "declare_state"]);
        Ok(())
    }
}
