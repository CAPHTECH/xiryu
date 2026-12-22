//! `xiryu test plan`: write, compare and shorten serial test plans (`xiryu-test-plan/v1`).
use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::path::Path;
use std::process::ExitCode;

use super::fired_spec::{planned, Planned, Source};
use super::judgment::to_pretty_json;
use super::options::{command, finish, number, split, Kinds, Number};
use super::tools::VERSION;
use super::{capability, help_scan, include_base_for_path, read_utf8_file, test_compose, test_guide};
use crate::conformance::evidence::{at, canonical, failure, index, list, string};
use crate::conformance::{document, drive, int, obj, reduce_steps, strings, text, ConfErr, Context, Input, Plan, Settings, MAX_DEPTH, MAX_EPISODES, SCHEMA};
use crate::json::{parse_json, Json};
use crate::meta_common::printable;
use crate::sha256::sha256_hex;

const MODES: [(&str, Kinds, &[&str]); 7] = [
    ("generate", Kinds { flags: &[], valued: &["--domain", "--compose", "--depth", "--max-tuples", "--out", "--req", "--boundaries"] }, &[]),
    ("compare", Kinds { flags: &[], valued: &["--domain", "--retain"] }, &["original", "candidate", "spec", "obs"]),
    ("guide", Kinds { flags: &[], valued: &[
        "--domain", "--max-steps", "--report", "--bindings", "--analysis-out", "--probes", "--out", "--strategy", "--require-case",
        "--cmd", "--timeout",
    ] }, &["original", "spec", "obs"]),
    ("reduce", Kinds { flags: &[], valued: &["--domain", "--exploratory", "--out", "--budget", "--cmd", "--timeout"] }, &["original", "spec", "obs"]),
    ("extract", Kinds { flags: &[], valued: &[] }, &["report"]),
    ("minimize", Kinds { flags: &[], valued: &["--cmd", "--budget"] }, &["report", "spec", "obs"]),
    ("inspect", Kinds { flags: &["--graph"], valued: &["--domain", "--plan"] }, &["spec", "obs"]),
];

/// A command line of one mode.
pub(super) struct Line {
    pub mode: &'static str,
    pub files: Vec<String>,
    options: Vec<(&'static str, String)>,
    /// `--variant NAME COMMAND`
    pub variants: Vec<(String, String)>,
}

impl Line {
    fn parse(argv: &[String]) -> Result<Line, ConfErr> {
        let known = || MODES.map(|m| m.0).join(", ");
        let Some(mode) = argv.first() else { return ConfErr::fail(format!("test plan needs one of: {}", known())) };
        let Some((mode, kinds, wanted)) = MODES.iter().find(|m| m.0 == mode) else {
            return ConfErr::fail(format!("test plan: invalid choice {} (choose from {})", crate::py_text::py_repr(mode), known()));
        };
        let (mut rest, mut variants) = (vec![], vec![]);
        let mut it = argv[1..].iter();
        while let Some(arg) = it.next() {
            if arg == "--variant" && ["guide", "reduce"].contains(mode) {
                match (it.next(), it.next()) {
                    (Some(name), Some(cmd)) if !name.starts_with('-') && !cmd.starts_with('-') => variants.push((name.clone(), cmd.clone())),
                    _ => return ConfErr::fail("argument --variant: expected 2 arguments"),
                }
                continue;
            }
            rest.push(arg.clone());
            if arg == "--" {
                rest.extend(it.by_ref().cloned());
            }
        }
        let (files, options) = split(&rest, kinds)?;
        if files.len() < wanted.len() {
            return ConfErr::fail(format!("the following arguments are required: {}", wanted[files.len()..].join(", ")));
        }
        let most = if *mode == "generate" { 2 } else { wanted.len() };
        if files.len() > most {
            return ConfErr::fail(format!("unrecognized arguments: {}", files[most..].join(" ")));
        }
        Ok(Line { mode, files, options, variants })
    }
    pub fn all(&self, name: &str) -> Vec<&str> {
        self.options.iter().filter(|o| o.0 == name).map(|o| o.1.as_str()).collect()
    }
    pub fn get(&self, name: &str) -> Option<&str> {
        self.all(name).pop()
    }
    pub fn need(&self, name: &str) -> Result<&str, ConfErr> {
        self.get(name).ok_or_else(|| ConfErr::msg(format!("the following arguments are required: {name}")))
    }
    pub fn number<N: Number>(&self, name: &str) -> Result<Option<N>, ConfErr> {
        self.get(name).map(|v| number(name, v)).transpose()
    }
    /// The model of the last two files.
    pub fn model(&self, domain: &str) -> Result<Planned, ConfErr> {
        let [.., spec, obs] = &self.files[..] else { return ConfErr::fail("the following arguments are required: spec, obs") };
        open(domain, spec, obs)
    }
}

pub(super) fn open(domain: &str, spec: &str, obs: &str) -> Result<Planned, ConfErr> {
    let (text, contract) = (read_utf8_file(Path::new(spec))?, read_utf8_file(Path::new(obs))?);
    let (base, name) = include_base_for_path(Path::new(spec));
    planned(domain, Source { text: &text, base: base.as_deref(), name: name.as_deref() }, (&contract, obs))
}

pub(super) fn read_json(path: &str) -> Result<Json, ConfErr> {
    parse_json(&read_utf8_file(Path::new(path))?).map_err(|e| ConfErr::msg(format!("{path}: invalid JSON: {e}")))
}

/// Write a file that must not exist.
pub(super) fn create(path: &str, content: &str) -> Result<(), ConfErr> {
    let file = std::fs::OpenOptions::new().write(true).create_new(true).open(path);
    file.and_then(|mut f| f.write_all(content.as_bytes()))
        .map_err(|e| ConfErr::msg(format!("cannot write {}: {}", printable(path), crate::py_text::py_strerror(&e))))
}

/// A plan with its document, which keeps the fields a typed case leaves out.
pub(super) struct Doc {
    pub plan: Plan,
    pub json: Json,
}

impl Doc {
    pub fn read(p: &Planned, path: &str) -> Result<Doc, ConfErr> {
        Doc::parse(p, &read_utf8_file(Path::new(path))?, path)
    }
    pub fn parse(p: &Planned, text: &str, path: &str) -> Result<Doc, ConfErr> {
        let plan = Plan::read(text, path, &p.domain.name, &p.domain.identity, &p.model)?;
        let json = document(&plan, &p.model, &p.domain);
        Ok(Doc { plan, json })
    }
    pub fn cases(&self) -> &[Json] {
        self.json.get("cases").and_then(Json::as_array).unwrap_or(&[])
    }
    pub fn sha256(&self) -> &str {
        self.plan.sha256.as_deref().unwrap_or("")
    }
}

/// Replace a field, or add it at the end.
pub(super) fn set(doc: &mut Json, key: &str, value: Json) {
    let Json::Object(fields) = doc else { return };
    match fields.iter_mut().find(|f| f.0 == key) {
        Some(f) => f.1 = value,
        None => fields.push((key.to_owned(), value)),
    }
}
pub(super) fn with(doc: &Json, changes: Vec<(&str, Json)>) -> Json {
    let mut doc = doc.clone();
    changes.into_iter().for_each(|(k, v)| set(&mut doc, k, v));
    doc
}

/// The cases of `before` that `after` lacks. An ID is only a label; how often a case occurs, its reset, order and
/// obligations count.
pub(super) fn missing(before: &[Json], after: &[Json]) -> Vec<usize> {
    let key = |c: &Json| canonical(&with(c, vec![("id", Json::Null)]));
    let mut left: HashMap<String, usize> = HashMap::new();
    after.iter().for_each(|c| *left.entry(key(c)).or_default() += 1);
    let lost = before.iter().enumerate().filter(|(_, c)| match left.get_mut(&key(c)) {
        Some(n) if *n > 0 => {
            *n -= 1;
            false
        }
        _ => true,
    });
    lost.map(|(i, _)| i).collect()
}

fn compare(l: &Line) -> Result<(u8, String), ConfErr> {
    let p = l.model(l.need("--domain")?)?;
    let (old, new) = (Doc::read(&p, &l.files[0])?, Doc::read(&p, &l.files[1])?);
    let pick = |d: &Doc, at: Vec<usize>| at.into_iter().map(|i| d.cases()[i].clone()).collect::<Vec<_>>();
    let lost = pick(&old, missing(old.cases(), new.cases()));
    let added = pick(&new, missing(new.cases(), old.cases()));
    let weakened = old.plan.check_properties && !new.plan.check_properties;
    let hold = weakened || !lost.is_empty();
    let mut result = obj(vec![
        ("schema", text("xiryu-plan-comparison/v1")),
        ("status", text(if hold { "hold" } else { "review" })),
        ("lost", Json::Array(lost.clone())),
        ("added", Json::Array(added)),
        ("properties_removed", Json::Bool(weakened)),
        ("scope", text("Static case comparison only. Replay before adoption.")),
    ]);
    if let Some(path) = l.get("--retain") {
        if old.json.get("requirements_sha256") != new.json.get("requirements_sha256") {
            return ConfErr::fail("cannot merge plans with different requirement digests");
        }
        let mut cases = new.cases().to_vec();
        if cases.len() + lost.len() > MAX_EPISODES {
            return ConfErr::fail("retained plan exceeds case limit");
        }
        let mut ids: HashSet<String> = new.plan.cases.iter().map(|c| c.id.clone()).collect();
        for case in lost {
            let mut id = string(&case, &["id"])?.to_owned();
            while !ids.insert(id.clone()) {
                id = format!("retained/{id}");
            }
            cases.push(with(&case, vec![("id", text(id))]));
        }
        set(&mut result, "retained_cases", int(cases.len()));
        let checked = Json::Bool(weakened || new.plan.check_properties);
        create(path, &to_pretty_json(&with(&new.json, vec![("cases", Json::Array(cases)), ("check_properties", checked)])))?;
    }
    Ok((if hold { 3 } else { 0 }, to_pretty_json(&result)))
}

fn actions(steps: &[Json], name: impl Fn(&Json) -> Option<&str>) -> Result<Json, ConfErr> {
    let each = steps.iter().map(|s| name(s).map(|a| obj(vec![("action", text(a))])).ok_or_else(|| ConfErr::msg("a path step has no action")));
    Ok(Json::Array(each.collect::<Result<_, _>>()?))
}

fn generate(l: &Line) -> Result<(u8, String), ConfErr> {
    if let Some(model) = l.get("--compose") {
        if ["--domain", "--req", "--boundaries"].iter().any(|o| l.get(o).is_some()) || !l.files.is_empty() || l.get("--out").is_none() {
            return ConfErr::fail("use generate --compose MODEL --out NEW_DIRECTORY");
        }
        return test_compose::generate(model, l.need("--out")?, l.get("--depth"), l.get("--max-tuples"));
    }
    if l.get("--depth").is_some() || l.get("--max-tuples").is_some() {
        return ConfErr::fail("--depth and --max-tuples require --compose");
    }
    let (Some(domain), Some(req), [spec, obs], None) = (l.get("--domain"), l.get("--req"), &l.files[..], l.get("--out")) else {
        return ConfErr::fail("generate needs --domain, --req, spec and obs or --compose MODEL --out DIR");
    };
    // The model must meet the requirements before their paths become obligations of an implementation.
    let args = ["--domain", domain, "--req", req, "--test-paths", "--json", "--", spec].map(str::to_owned);
    let mut out = String::new();
    let code = capability::run(&args, &mut out)?;
    if code != 0 {
        super::trace_cmd::diag(&out);
        return Ok((code, String::new()));
    }
    let found = parse_json(&out).map_err(ConfErr::msg)?;
    if string(&found, &["status"])? != "SATISFIED" {
        return ConfErr::fail("model obligations not established");
    }
    let mut p = open(domain, spec, obs)?;
    let mut cases = vec![];
    let mut seen = HashSet::new();
    for check in list(&found, &["checks"])? {
        let label = string(check, &["name"])?;
        if !seen.insert(label) || string(check, &["status"])? != "SATISFIED" {
            return ConfErr::fail(format!("duplicate or unsatisfied requirement {label}"));
        }
        if string(check, &["kind"])? == "capability" {
            let steps = actions(list(check, &["witness"])?.get(1..).unwrap_or(&[]), |s| s.get("action")?.as_str())?;
            cases.push(obj(vec![("id", text(label)), ("purpose", text("witness")), ("requirement", text(label)), ("steps", steps)]));
            continue;
        }
        let paths: Vec<&Json> = list(&found, &["test_paths"])?.iter().filter(|t| t.get("name").and_then(Json::as_str) == Some(label)).collect();
        if paths.is_empty() || paths.len() != index(check, &["matched_states"])? {
            return ConfErr::fail(format!("incomplete paths for {label}"));
        }
        for (i, path) in paths.into_iter().enumerate() {
            cases.push(obj(vec![
                ("id", text(format!("{label}/{i}"))),
                ("purpose", text("must_enable")),
                ("requirement", text(label)),
                ("steps", actions(list(path, &["actions"])?, Json::as_str)?),
                ("before", at(path, &["before"])?.clone()),
            ]));
        }
    }
    if let Some(action) = l.get("--boundaries") {
        cases.extend(boundaries(&mut p, action)?);
    }
    let inputs = Json::Object(p.domain.identity.iter().map(|(k, v)| ((*k).to_owned(), text(v.clone()))).collect());
    let plan = to_pretty_json(&obj(vec![
        ("schema", text(SCHEMA)),
        ("domain", text(domain)),
        ("cases", Json::Array(cases)),
        ("inputs", inputs),
        ("requirements_sha256", text(sha256_hex(read_utf8_file(Path::new(req))?.as_bytes()))),
    ]));
    Doc::parse(&p, &plan, "generated plan")?;
    Ok((0, plan))
}

/// Probe one action from each reachable state of a small model.
fn boundaries(p: &mut Planned, action: &str) -> Result<Vec<Json>, ConfErr> {
    let m = &mut p.model;
    let Some(target) = m.names.actions.iter().position(|a| a == action) else {
        return ConfErr::fail(format!("unknown action {action}"));
    };
    let Some(states) = m.all_states(65_536) else { return ConfErr::fail("boundary enumeration exceeds finite state budget") };
    m.renew();
    let mut queue: Vec<(Vec<u32>, Vec<usize>)> = states.into_iter().filter(|s| m.init_holds(s)).map(|s| (s, vec![])).collect();
    let mut seen: HashSet<Vec<u32>> = queue.iter().map(|q| q.0.clone()).collect();
    let mut cases = vec![];
    while let Some((s, prefix)) = queue.get(cases.len()).cloned() {
        if cases.len() >= MAX_EPISODES || prefix.len() >= MAX_DEPTH {
            return ConfErr::fail("boundary exploration exceeds plan limits");
        }
        let steps = prefix.iter().chain([&target]).map(|&a| obj(vec![("action", text(m.names.actions[a].clone()))]));
        cases.push(obj(vec![
            ("id", text(format!("boundary/{action}/{}", cases.len()))),
            ("purpose", text("boundary")),
            ("before", m.state_json(&s, false)),
            ("steps", Json::Array(steps.collect())),
        ]));
        for a in 0..m.len() {
            for next in m.successors(a, &s)? {
                if seen.insert(next.clone()) {
                    queue.push((next, [&prefix[..], &[a]].concat()));
                }
            }
        }
    }
    Ok(cases)
}

/// The failing case of a report as a plan of its own.
fn extracted(report: &Json) -> Result<Json, ConfErr> {
    failure(report)?;
    let doc = at(report, &["plan", "document"])?;
    let step = index(report, &["violation", "step"])?;
    let Some(case) = list(doc, &["cases"])?.get(index(report, &["violation", "episode"])?) else {
        return ConfErr::fail("the violation names no case");
    };
    let mut case = case.clone();
    // A failing reset still needs a nonempty case, and the last step of a must_enable case is its target.
    if case.get("before").is_none() && step > 0 {
        let steps = list(&case, &["steps"])?;
        let steps = Json::Array(steps[..step.min(steps.len())].to_vec());
        set(&mut case, "steps", steps);
    }
    let checked = at(report, &["settings", "check_properties"])?.clone();
    Ok(with(doc, vec![("cases", Json::Array(vec![case])), ("check_properties", checked)]))
}

fn minimize(l: &Line) -> Result<(u8, String), ConfErr> {
    let report = read_json(&l.files[0])?;
    let argv = command(l.need("--cmd")?, "--cmd")?;
    let budget = l.number::<i64>("--budget")?.map_or(30, |n| usize::try_from(n).unwrap_or(0));
    let doc = extracted(&report)?;
    let expected = canonical(&failure(&report)?);
    let mut p = l.model(string(&doc, &["domain"])?)?;
    let Doc { plan, json } = Doc::parse(&p, &to_pretty_json(&doc), &l.files[0])?;
    let steps = plan.cases[0].steps.clone();
    let mut runs = 0;
    let (found, stop) = reduce_steps(&steps, budget, |steps| {
        runs += 1;
        let input = Input { obs: &p.obs, argv: &argv };
        let set = Settings::planned(10.0, plan.check_properties);
        let shown = match drive(&mut p.model, &input, Some(&plan.single(0, steps)), set) {
            Ok(r) => r.json(&p.model, &Context { domain: Some(&p.domain), version: VERSION }),
            // No verdict is no reproduction, unless the user stopped it.
            Err(_) => {
                crate::conformance::end_if_caught();
                return Ok(false);
            }
        };
        Ok(failure(&shown).is_ok_and(|f| canonical(&f) == expected))
    })?;
    let Some(found) = found else { return ConfErr::fail("need budget >= 2 and two reproductions of the same failure") };
    super::trace_cmd::diag(&format!("{runs} runs, {} -> {} steps, stopped: {stop}\n", steps.len(), found.len()));
    let kept = found.iter().map(|&a| obj(vec![("action", text(p.model.names.actions[a].clone()))])).collect();
    let case = with(&list(&json, &["cases"])?[0], vec![("steps", Json::Array(kept))]);
    Ok((0, to_pretty_json(&with(&json, vec![("cases", Json::Array(vec![case]))]))))
}

/// The model as tools need it: names, roles, written variables and, if it is small, every transition.
fn inspect(l: &Line) -> Result<(u8, String), ConfErr> {
    let mut p = l.model(l.need("--domain")?)?;
    let plan = l.get("--plan").map(|path| Doc::read(&p, path)).transpose()?;
    let m = &mut p.model;
    let shown = |vars: &[usize]| strings(vars.iter().map(|&v| m.names.vars[v].clone()));
    let acts = (0..m.len()).map(|a| obj(vec![
        ("name", text(m.names.actions[a].clone())), ("role", text(m.roles[a].clone())), ("writes", shown(&m.footprint(a).0)),
    ]));
    let mut out = vec![
        ("schema", text("xiryu-model/v1")),
        ("domain", text(p.domain.name.clone())),
        ("inputs", Json::Object(p.domain.identity.iter().map(|(k, v)| ((*k).to_owned(), text(v.clone()))).collect())),
        ("mode", text(m.horizon.0)),
        ("steps", int(m.horizon.1)),
        ("variables", strings(m.names.vars.iter().cloned())),
        ("hidden", shown(&m.hidden)),
        ("actions", Json::Array(acts.collect())),
    ];
    if let Some(d) = plan {
        out.push(("plan", obj(vec![("sha256", text(d.sha256())), ("document", d.json)])));
    }
    if l.get("--graph").is_some() {
        let states = m.all_states(1024);
        let at: HashMap<Vec<u32>, usize> = states.iter().flatten().cloned().zip(0..).collect();
        let mut rows = vec![];
        for s in states.iter().flatten() {
            m.renew();
            let next = (0..m.len()).map(|a| {
                let to = m.successors(a, s)?;
                Ok(Json::Array(to.iter().map(|n| int(at[n])).collect()))
            });
            rows.push(Json::Array(next.collect::<Result<_, ConfErr>>()?));
        }
        out.push(("graph", states.map_or(Json::Null, |states| obj(vec![
            ("states", Json::Array(states.iter().map(|s| m.state_json(s, false)).collect())),
            ("initial", Json::Array((0..states.len()).filter(|&i| m.init_holds(&states[i])).map(int).collect())),
            // Per state and action, the states it can lead to.
            ("successors", Json::Array(rows)),
        ]))));
    }
    Ok((0, obj(out).to_json_string() + "\n"))
}

fn run(argv: &[String]) -> Result<(u8, String), ConfErr> {
    let l = Line::parse(argv)?;
    match l.mode {
        "generate" => generate(&l),
        "compare" => compare(&l),
        "guide" => test_guide::guide(&l),
        "reduce" => test_guide::reduce(&l),
        "extract" => Ok((0, to_pretty_json(&extracted(&read_json(&l.files[0])?)?))),
        "minimize" => minimize(&l),
        _ => inspect(&l),
    }
}

/// `argv`: the words after `test plan`.
pub(super) fn cmd_plan(argv: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::TEST_PLAN) {
        return code;
    }
    finish(run(argv))
}
