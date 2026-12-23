//! `xiryu test triage`: collect failures of independent property runs. The verdicts stay those of `conformance --pbt`.
use std::path::Path;
use std::process::ExitCode;

use super::conformance_cmd::{self, Args};
use super::judgment::to_pretty_json;
use super::options::{finish, number, split, Kinds};
use super::test_plan::read_json;
use super::{help_scan, tools::CliErr};
use crate::conformance::evidence::{at, canonical, failure, index, string};
use crate::conformance::{int, maybe, obj, strings, text, ConfErr, Unit};
use crate::json::Json;
use crate::py_text::{py_repr, py_strerror};

const KINDS: Kinds = Kinds {
    flags: &[],
    valued: &[
        "--domain", "--cmd", "--out", "--runs", "--seed", "--episodes", "--depth", "--timeout", "--pbt-strategy", "--unit-review", "--arm",
        "--shrink-budget",
    ],
};

/// The gaps a `test source --unit-gaps` review found for one arm.
fn gaps(folder: &str, arm: &str) -> Result<Unit, ConfErr> {
    let report = read_json(&Path::new(folder).join("report.json").to_string_lossy())?;
    let sampled = report.get("unit_gaps").filter(|g| g.get("status").and_then(Json::as_str) == Some("sampled"));
    let Some(sampled) = sampled else { return ConfErr::fail("need a sampled --unit-gaps review") };
    let Some(hints @ Json::Object(_)) = sampled.get("guidance").and_then(|g| g.get(arm)) else {
        return ConfErr::fail("need a sampled --unit-gaps review for the selected arm");
    };
    let names = |v: &Json| -> Option<Vec<String>> { v.as_array()?.iter().map(|a| a.as_str().map(str::to_owned)).collect() };
    let read = || {
        let inputs = hints.get("inputs").filter(|i| matches!(i, Json::Object(_)))?.clone();
        let pairs = hints.get("pairs")?.as_array()?.iter().map(|p| names(p)?.try_into().ok()).collect::<Option<Vec<[String; 2]>>>()?;
        Some(Unit { inputs, arm: arm.to_owned(), actions: names(hints.get("actions")?)?, pairs })
    };
    let Some(unit) = read() else { return ConfErr::fail("invalid unit guidance") };
    if unit.actions.is_empty() && unit.pairs.is_empty() {
        return ConfErr::fail("no sampled gaps linked to actions for the selected arm");
    }
    Ok(unit)
}

struct Finding {
    signature: String,
    key: Json,
    seeds: Vec<i64>,
    steps: usize,
    plan: String,
}

fn run(argv: &[String]) -> Result<(u8, String), ConfErr> {
    let (files, options) = split(argv, &KINDS)?;
    let get = |name: &str| options.iter().rev().find(|o| o.0 == name).map(|o| o.1.as_str());
    let whole = |name: &str| get(name).map(|v| number::<i64>(name, v)).transpose();
    let lacking: Vec<&str> = ["--domain", "--cmd", "--out", "--runs"].into_iter().filter(|o| get(o).is_none())
        .chain(["spec", "obs"].into_iter().skip(files.len())).collect();
    if !lacking.is_empty() {
        return ConfErr::fail(format!("the following arguments are required: {}", lacking.join(", ")));
    }
    if files.len() > 2 {
        return ConfErr::fail(format!("unrecognized arguments: {}", files[2..].join(" ")));
    }
    let strategy = get("--pbt-strategy").unwrap_or("coverage");
    if !["random", "coverage"].contains(&strategy) {
        return ConfErr::fail(format!("argument --pbt-strategy: invalid choice: {} (choose from random, coverage)", py_repr(strategy)));
    }
    let arm = get("--arm").unwrap_or("baseline");
    if !["baseline", "alternative"].contains(&arm) {
        return ConfErr::fail(format!("argument --arm: invalid choice: {} (choose from baseline, alternative)", py_repr(arm)));
    }
    if get("--arm").is_some() && get("--unit-review").is_none() {
        return ConfErr::fail("--arm requires --unit-review");
    }
    if get("--unit-review").is_some() && strategy != "coverage" {
        return ConfErr::fail("--unit-review requires coverage guidance");
    }
    let (runs, first) = (whole("--runs")?.unwrap_or(0), whole("--seed")?.unwrap_or(0));
    if runs < 1 {
        return ConfErr::fail("--runs must be positive");
    }
    let (episodes, depth, shrink) = (whole("--episodes")?.unwrap_or(1), whole("--depth")?, whole("--shrink-budget")?.unwrap_or(30));
    let timeout = get("--timeout").map(|v| number::<f64>("--timeout", v)).transpose()?;
    let unit = get("--unit-review").map(|folder| gaps(folder, arm)).transpose()?;
    let out = Path::new(get("--out").unwrap_or(""));
    std::fs::create_dir(out).map_err(|e| ConfErr::msg(format!("--out needs a new directory: {}: {}", out.display(), py_strerror(&e))))?;

    let mut inputs: Option<Json> = None;
    let mut rows = vec![];
    let mut codes = vec![];
    let mut findings: Vec<Finding> = vec![];
    let mut asked = [0; 2];
    for seed in (0..runs).map(|i| first.checked_add(i)) {
        let Some(seed) = seed else { return ConfErr::fail("--seed is too large") };
        let name = format!("seed-{seed}");
        let folder = out.join(&name).to_string_lossy().into_owned();
        // The checks, process handling and replay budget of an ordinary run.
        let (code, _) = conformance_cmd::run(&Args {
            files: files.clone(),
            domain: get("--domain").map(str::to_owned),
            cmd: get("--cmd").map(str::to_owned),
            pbt: Some(folder.clone()),
            strategy: Some(strategy.to_owned()),
            shrink_budget: Some(shrink),
            episodes: Some(episodes),
            depth,
            seed: Some(seed),
            timeout,
            unit: unit.clone(),
            ..Default::default()
        })?;
        let path = format!("{name}/report.json");
        let report = read_json(&Path::new(&folder).join("report.json").to_string_lossy())?;
        let used = at(&report, &["plan", "document", "inputs"])?;
        if inputs.get_or_insert_with(|| used.clone()) != used {
            return ConfErr::fail("PBT inputs changed between runs");
        }
        let reason = report.get("violation").and_then(|v| v.get("reason_code")).and_then(Json::as_str);
        let shrunk = string(&report, &["pbt", "shrink", "status"])?;
        let mut row = vec![
            ("seed", Json::Int(seed)),
            ("status", at(&report, &["status"])?.clone()),
            ("exit_code", int(code.into())),
            ("reason", maybe(reason, text)),
            ("shrink", text(shrunk)),
            ("report", text(path)),
        ];
        if unit.is_some() {
            let stats = at(&report, &["coverage", "guidance", "unit"])?;
            for (i, k) in ["action_requests", "pair_requests"].into_iter().enumerate() {
                asked[i] += index(stats, &[k])?;
                row.push((k, at(stats, &[k])?.clone()));
            }
            row.push(("untried_state_actions", at(stats, &["untried_state_actions"])?.clone()));
        }
        if code == 1 && shrunk == "reproduced" && reason != Some("IMPLEMENTATION_ERROR") {
            let (key, steps, plan) = (failure(&report)?, index(&report, &["pbt", "shrink", "steps"])?, format!("{name}/regression.json"));
            let signature = canonical(&key);
            let i = findings.iter().position(|f| f.signature == signature).unwrap_or_else(|| {
                findings.push(Finding { signature, key, seeds: vec![], steps: usize::MAX, plan: String::new() });
                findings.len() - 1
            });
            let f = &mut findings[i];
            f.seeds.push(seed);
            if steps < f.steps {
                (f.steps, f.plan) = (steps, plan);
            }
            row.push(("finding", text(format!("F{}", i + 1))));
        }
        rows.push(obj(row));
        codes.push(code);
        if code == 5 {
            break;
        }
    }
    let code = [5, 1, 3, 0].into_iter().find(|c| codes.contains(c)).unwrap_or(0);
    let shown = findings.iter().enumerate().map(|(i, f)| obj(vec![
        ("id", text(format!("F{}", i + 1))),
        ("key", f.key.clone()),
        ("seeds", Json::Array(f.seeds.iter().map(|s| Json::Int(*s)).collect())),
        ("steps", int(f.steps)),
        ("plan", text(f.plan.clone())),
    ]));
    let mut doc = vec![
        ("schema", text("xiryu-test-triage/v1")),
        ("inputs", inputs.unwrap_or(Json::Null)),
        ("requested", Json::Int(runs)),
        ("exit_code", int(code.into())),
        ("runs", Json::Array(rows)),
        ("findings", Json::Array(shown.collect())),
    ];
    let mut lines = vec![];
    if let Some(u) = &unit {
        let pairs = u.pairs.iter().map(|p| strings(p.iter().cloned())).collect();
        doc.push(("unit_guidance", obj(vec![
            ("arm", text(u.arm.clone())), ("inputs", u.inputs.clone()), ("actions", strings(u.actions.iter().cloned())), ("pairs", Json::Array(pairs)),
        ])));
        lines.push(format!("[triage] unit gaps ({arm}): {} action, {} successor requests", asked[0], asked[1]));
    }
    let index = out.join("findings.json");
    std::fs::write(&index, to_pretty_json(&obj(doc))).map_err(|e| ConfErr::Cli(CliErr::msg(format!("cannot write {}: {}", index.display(), py_strerror(&e)))))?;
    lines.push(format!("[triage] {}/{runs} runs, {} reproduced signatures", codes.len(), findings.len()));
    for (i, f) in findings.iter().enumerate() {
        let part = |n: usize| f.key.as_array().and_then(|k| k[n].as_str()).unwrap_or("None");
        lines.push(format!("F{} {} {} {}", i + 1, part(0), part(1), f.plan));
    }
    if codes.iter().any(|c| *c != 0) {
        lines.push("[triage] Non-passing runs are retained in findings.json, including unconfirmed results.".into());
    }
    Ok((code, lines.join("\n") + "\n"))
}

/// `argv`: the words after `test triage`.
pub(super) fn cmd_triage(argv: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::TEST_TRIAGE) {
        return code;
    }
    finish(run(argv))
}
