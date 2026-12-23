//! `xiryu test diagnose`: check independent requirements, drive an implementation and review the variants that survive.
//! `test rank` scores observations with the same replays.
use std::collections::{BTreeSet, HashSet};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use super::fired_spec::Planned;
use super::judgment::to_pretty_json;
use super::options::{command, finish, Kinds, Line};
use super::test_plan::{extracted, obligations, open, read_json, set, with, Doc};
use super::tools::VERSION;
use super::{help_scan, read_utf8_file};
use crate::conformance::evidence::{at, canonical, failure, index, list, string};
use crate::conformance::{drive, int, is_ident, obj, strings, text, ConfErr, Context, Input, Settings, MAX_DEPTH, MAX_EPISODES, SCHEMA};
use crate::json::{parse_json, Json};
use crate::sha256::sha256_hex;
use crate::solver::TempDirGuard;

/// A command by its name.
pub(super) type Variant = (String, Vec<String>);

/// What every replay shares.
pub(super) struct Bench<'a> {
    pub domain: &'a str,
    pub spec: &'a str,
    pub req: &'a str,
    pub boundaries: Option<&'a str>,
    pub original: Vec<String>,
    timeout: f64,
}

/// The spec as seen through one observation contract.
pub(super) struct View {
    pub path: String,
    model: Planned,
}

pub(super) fn save(folder: &Path, name: &str, doc: &Json) -> Result<(), ConfErr> {
    save_text(folder, name, &to_pretty_json(doc))
}
fn save_text(folder: &Path, name: &str, content: &str) -> Result<(), ConfErr> {
    let path = folder.join(name);
    std::fs::write(&path, content).map_err(|e| ConfErr::msg(format!("cannot write {}: {}", path.display(), crate::py_text::py_strerror(&e))))
}
pub(super) fn new_folder(folder: &Path) -> Result<(), ConfErr> {
    std::fs::create_dir(folder)
        .map_err(|e| ConfErr::msg(format!("--out needs a new directory: {}: {}", folder.display(), crate::py_text::py_strerror(&e))))
}

pub(super) fn is_status(doc: &Json, status: &str) -> bool {
    doc.get("status").and_then(Json::as_str) == Some(status)
}
/// A field of the violation of a report. None if there is no violation or the field is null.
pub(super) fn violated<'a>(doc: &'a Json, field: &str) -> Option<&'a Json> {
    doc.get("violation")?.get(field).filter(|v| **v != Json::Null)
}
pub(super) fn reason(doc: &Json) -> Option<&str> {
    violated(doc, "reason_code")?.as_str()
}
fn observations(doc: &Json, case: usize) -> Result<&[Json], ConfErr> {
    let case = list(doc, &["plan", "results"])?.get(case).ok_or_else(|| ConfErr::msg("a report lacks a case"))?;
    list(case, &["observations"])
}
fn outcome(row: &Json) -> Option<&str> {
    row.get("outcome").and_then(Json::as_str)
}
pub(super) fn merged(mut a: Json, b: &Json) -> Json {
    if let Json::Object(fields) = b {
        fields.iter().for_each(|(k, v)| set(&mut a, k, v.clone()));
    }
    a
}

impl<'a> Bench<'a> {
    pub fn new(l: &'a Line) -> Result<Bench<'a>, ConfErr> {
        let [spec, _] = &l.files[..] else {
            return ConfErr::fail(format!("unrecognized arguments: {}", l.files.get(2..).unwrap_or(&[]).join(" ")));
        };
        let timeout = l.number::<i64>("--timeout")?.unwrap_or(30);
        if !(1..=3600).contains(&timeout) {
            return ConfErr::fail("timeout outside 1..3600 seconds");
        }
        Ok(Bench {
            domain: l.need("--domain")?,
            spec,
            req: l.need("--req")?,
            boundaries: l.get("--boundaries"),
            original: command(l.need("--cmd")?, "--cmd")?,
            timeout: timeout as f64,
        })
    }

    pub fn open(&self, obs: &str) -> Result<View, ConfErr> {
        Ok(View { path: obs.to_owned(), model: open(self.domain, self.spec, obs)? })
    }

    /// The initial plan with property checks, or the exit code if the model does not meet the requirements.
    pub fn plan(&self, obs: &str) -> Result<Result<Json, u8>, ConfErr> {
        match obligations(self.domain, self.req, self.boundaries, self.spec, obs)? {
            Ok(plan) => Ok(Ok(with(&parse_json(&plan).map_err(ConfErr::msg)?, vec![("check_properties", Json::Bool(true))]))),
            Err((code, shown)) => {
                super::trace_cmd::diag(&shown);
                Ok(Err(code))
            }
        }
    }

    /// The conformance report of a plan. `file`: what to call the plan if there is no verdict.
    pub fn drive(&self, view: &mut View, argv: &[String], file: &str, doc: &Json) -> Result<Json, ConfErr> {
        let p = &mut view.model;
        let plan = Doc::parse(p, &doc.to_json_string(), file)?.plan;
        let set = Settings::planned(self.timeout, true);
        let report = drive(&mut p.model, &Input { obs: &p.obs, argv }, Some(&plan), set).map_err(|e| match e {
            ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) => {
                ConfErr::msg(format!("conformance failed for {file}; check driver, timeout and inputs: {m}"))
            }
            e => e,
        })?;
        Ok(report.json(&p.model, &Context { domain: Some(&p.domain), version: VERSION }))
    }
}

impl View {
    /// The same requests under this contract.
    pub fn rebind(&self, doc: &Json) -> Result<Json, ConfErr> {
        let digest = sha256_hex(read_utf8_file(Path::new(&self.path))?.as_bytes());
        Ok(with(doc, vec![("inputs", with(at(doc, &["inputs"])?, vec![("obs", text(digest))]))]))
    }
}

/// The verdict of a report and the request it stopped at.
pub(super) fn evidence(doc: &Json) -> Result<Json, ConfErr> {
    let mut out = vec![("status", at(doc, &["status"])?.clone())];
    if let Some(v) = doc.get("violation").filter(|v| **v != Json::Null) {
        let step = at(v, &["step"])?;
        out.extend([("reason", at(v, &["reason_code"])?.clone()), ("step", step.clone())]);
        if violated(doc, "episode").is_some() {
            let cases = list(doc, &["plan", "document", "cases"])?;
            let Some(case) = cases.get(index(v, &["episode"])?) else { return ConfErr::fail("the violation names no case") };
            let steps = list(case, &["steps"])?;
            let reached = steps.iter().take(index(v, &["step"])?).map(|s| at(s, &["action"]).cloned());
            out.extend([
                ("case", at(case, &["id"])?.clone()),
                ("requirement", case.get("requirement").cloned().unwrap_or(Json::Null)),
                ("actions", Json::Array(reached.collect::<Result<_, _>>()?)),
            ]);
        }
    }
    Ok(obj(out))
}

/// The observable part of a failing case: what was asked, answered and read, and why it stopped. Hidden values
/// come from the model, so they are not observations.
pub(super) fn history(doc: &Json) -> Result<String, ConfErr> {
    let hidden: Vec<&str> = list(doc, &["plan", "hidden"])?.iter().filter_map(Json::as_str).collect();
    let rows = observations(doc, index(doc, &["violation", "episode"])?)?;
    let observed = at(doc, &["violation", "observed"])?;
    // A refused transition can stop before its observation is added to the rows.
    let events = list(doc, &["violation", "log"])?.iter().enumerate().map(|(i, asked)| {
        let state = match rows.get(i).map_or(Ok(observed), |r| at(r, &["state"]))? {
            Json::Object(fields) => Json::Object(fields.iter().filter(|f| !hidden.contains(&f.0.as_str())).cloned().collect()),
            _ => Json::Null,
        };
        let part = |k: &str| asked.get(k).cloned().unwrap_or(Json::Null);
        Ok(Json::Array(vec![part("op"), part("action"), part("outcome"), state]))
    });
    let events = Json::Array(events.collect::<Result<_, ConfErr>>()?);
    Ok(sha256_hex(canonical(&Json::Array(vec![events, at(doc, &["violation", "reason_code"])?.clone()])).as_bytes()))
}

/// Whether two runs of an isolated case show the `expected` failure. Without one, the last of the `steps` requests
/// must be refused although the spec enables it.
fn repeats(first: &Json, again: &Json, expected: Option<&Json>, steps: usize, histories: bool) -> Result<bool, ConfErr> {
    if !is_status(first, "CONFORMANCE_VIOLATED") || violated(first, "episode") != Some(&Json::Int(0))
        || reason(first) == Some("IMPLEMENTATION_ERROR")
    {
        return Ok(false);
    }
    let fits = match expected {
        None => reason(first) == Some("ENABLED_REJECTED") && violated(first, "step") == Some(&int(steps)),
        Some(e) => violated(first, "step") == violated(e, "step") && failure(first)? == failure(e)?,
    };
    if !fits || evidence(first)? != evidence(again)? || failure(first)? != failure(again)? {
        return Ok(false);
    }
    match expected.filter(|_| histories) {
        Some(e) => Ok(history(e)? == history(first)? && history(first)? == history(again)?),
        None => Ok(true),
    }
}

/// Keep a case of its own as `candidate-N.json`: the original must pass it, and the variant fail it twice.
pub(super) fn confirmed(b: &Bench<'_>, view: &mut View, folder: &Path, n: usize, argv: &[String], case: &Json, expected: Option<&Json>, histories: bool)
    -> Result<Option<Json>, ConfErr> {
    let (trial, kept) = (format!("trial-{n}.json"), format!("candidate-{n}.json"));
    save(folder, &trial, case)?;
    if !is_status(&b.drive(view, &b.original, &trial, case)?, "CONFORMS") {
        return Ok(None);
    }
    let first = b.drive(view, argv, &trial, case)?;
    if !is_status(&first, "CONFORMANCE_VIOLATED") {
        return Ok(None);
    }
    let again = b.drive(view, argv, &trial, case)?;
    let steps = list(case, &["cases"])?.first().map_or(Ok(0), |c| Ok::<_, ConfErr>(list(c, &["steps"])?.len()))?;
    if !repeats(&first, &again, expected, steps, histories)? {
        return Ok(None);
    }
    std::fs::rename(folder.join(&trial), folder.join(&kept))
        .map_err(|e| ConfErr::msg(format!("cannot write {kept}: {}", crate::py_text::py_strerror(&e))))?;
    Ok(Some(obj(vec![("plan", text(kept)), ("violation", evidence(&first)?)])))
}

/// A parsed observation contract with its parts.
pub(super) struct Contract(Vec<(String, TomlVal)>);

impl Contract {
    pub fn read(path: &str) -> Result<Contract, ConfErr> {
        let content = read_utf8_file(Path::new(path))?;
        match parse_toml(content.strip_prefix('\u{feff}').unwrap_or(&content)) {
            Ok(TomlVal::Table(fields)) => Ok(Contract(fields)),
            Ok(_) => ConfErr::fail(format!("{path}: expected a TOML table")),
            Err(e) => ConfErr::fail(format!("{path}: invalid TOML ({} at line {})", e.msg, e.line)),
        }
    }
    fn part(&self, key: &str) -> Option<&TomlVal> {
        self.0.iter().find(|f| f.0 == key).map(|f| &f.1)
    }
    pub fn names(&self, key: &str) -> Vec<&str> {
        self.part(key).and_then(TomlVal::as_array).unwrap_or(&[]).iter().filter_map(TomlVal::as_str).collect()
    }
    fn map(&self) -> &[(String, TomlVal)] {
        self.part("map").and_then(TomlVal::as_table).unwrap_or(&[])
    }
    /// The hidden variables whose ignored path `$.name` may be read instead.
    fn proposed(&self) -> Vec<&str> {
        let ignored = self.names("ignore");
        let hidden: BTreeSet<&str> = self.names("hidden").into_iter().collect();
        hidden.into_iter().filter(|k| is_ident(k) && ignored.contains(&format!("$.{k}").as_str())).collect()
    }
}

/// The variables `audit` observes in addition. A new detection is only due to them if all else is the same.
pub(super) fn added_observations(original: &str, audit: &str) -> Result<Vec<String>, ConfErr> {
    let (old, new) = (Contract::read(original)?, Contract::read(audit)?);
    let set = |c: &'_ Contract, k: &str| c.names(k).into_iter().map(str::to_owned).collect::<BTreeSet<String>>();
    let other = |c: &Contract| {
        let mut rest: Vec<(String, TomlVal)> = c.0.iter().filter(|f| !["map", "hidden", "ignore"].contains(&f.0.as_str())).cloned().collect();
        rest.sort_by(|a, b| a.0.cmp(&b.0));
        rest
    };
    let added: BTreeSet<String> = new.map().iter().map(|f| f.0.clone()).filter(|k| !old.map().iter().any(|o| o.0 == *k)).collect();
    let paths: BTreeSet<&str> = new.map().iter().filter(|f| added.contains(&f.0)).filter_map(|f| f.1.as_str()).collect();
    let (hidden, remaining) = (set(&old, "hidden"), set(&new, "hidden"));
    let (ignored, retained) = (set(&old, "ignore"), set(&new, "ignore"));
    let fits = !added.is_empty()
        && retained.is_subset(&ignored)
        && ignored.difference(&retained).all(|p| paths.contains(p.as_str()))
        && added == hidden.difference(&remaining).cloned().collect()
        && remaining.is_subset(&hidden)
        && other(&old) == other(&new)
        && old.map().iter().all(|f| new.map().contains(f));
    if fits { Ok(added.into_iter().collect()) } else { ConfErr::fail("--audit-obs must only map previously hidden fields") }
}

/// TOML text of the values an observation contract uses.
fn toml(v: &TomlVal) -> Option<String> {
    Some(match v {
        TomlVal::Str(s) => Json::Str(s.clone()).to_json_string(),
        TomlVal::Bool(b) => b.to_string(),
        TomlVal::Int(n) => n.to_string(),
        TomlVal::Array(xs) => format!("[{}]", xs.iter().map(toml).collect::<Option<Vec<_>>>()?.join(", ")),
        _ => return None,
    })
}

/// Write a contract `review-obs-N.toml` per proposed variable, which it reads from the driver. Returns the variables
/// with the files.
pub(super) fn suggest(original: &str, out: &Path) -> Result<Vec<(String, String)>, ConfErr> {
    let c = Contract::read(original)?;
    let fields = c.proposed();
    if fields.is_empty() {
        return ConfErr::fail("--suggest-obs needs a hidden variable and matching ignored $.name path");
    }
    let mut files = vec![];
    for (i, field) in fields.into_iter().enumerate() {
        let path = format!("$.{field}");
        let entry = |k: &str, v: &TomlVal| {
            let value = toml(v).ok_or_else(|| ConfErr::msg("use --audit-obs for additional TOML tables"))?;
            Ok::<_, ConfErr>(format!("{} = {value}\n", Json::Str(k.to_owned()).to_json_string()))
        };
        let without = |k: &str, gone: &str| TomlVal::Array(c.names(k).into_iter().filter(|n| *n != gone).map(|n| TomlVal::Str(n.into())).collect());
        let mut content = String::new();
        for (k, v) in c.0.iter().filter(|f| f.0 != "map") {
            content += &match k.as_str() {
                "hidden" => entry(k, &without(k, field))?,
                "ignore" => entry(k, &without(k, &path))?,
                _ => entry(k, v)?,
            };
        }
        content += "\n[map]\n";
        for (k, v) in c.map().iter().filter(|f| f.0 != field) {
            content += &entry(k, v)?;
        }
        content += &entry(field, &TomlVal::Str(path))?;
        let name = format!("review-obs-{}.toml", i + 1);
        save_text(out, &name, &content)?;
        files.push((field.to_owned(), name));
    }
    Ok(files)
}

/// The requests of a saved PBT plan. Its verdict and command are never used.
pub(super) fn sampled(path: &str, plan: &Json) -> Result<Json, ConfErr> {
    let doc = read_json(path)?;
    let cases = doc.get("cases").and_then(Json::as_array).unwrap_or(&[]);
    let same = |k: &str| doc.get(k).map(canonical) == plan.get(k).map(canonical);
    let strict = |c: &Json| c.get("purpose").and_then(Json::as_str) == Some("strict_probe") && c.get("requirement").is_none();
    if doc.get("schema").and_then(Json::as_str) != Some(SCHEMA) || !same("domain") || !same("inputs")
        || doc.get("check_properties") != Some(&Json::Bool(true)) || cases.is_empty() || !cases.iter().all(strict)
    {
        return ConfErr::fail("--pbt-plan requires strict probes with matching model and observation digests");
    }
    Ok(doc)
}

fn steps<'a>(actions: impl IntoIterator<Item = &'a String>) -> Json {
    Json::Array(actions.into_iter().map(|a| obj(vec![("action", text(a.clone()))])).collect())
}

/// Append every sequence of up to `depth` of the actions to each path of the plan, and to the reset. Paths stay apart
/// even if they reach the same state. Also whether the budget cut them.
fn extensions(plan: &Json, actions: &[&str], depth: usize, budget: usize) -> Result<(Vec<Json>, bool), ConfErr> {
    let mut prefixes: Vec<(Vec<String>, Option<&str>)> = vec![(vec![], None)];
    let mut seen: HashSet<Vec<String>> = HashSet::from([vec![]]);
    for case in list(plan, &["cases"])? {
        let path = list(case, &["steps"])?.iter().map(|s| Ok(string(s, &["action"])?.to_owned())).collect::<Result<Vec<_>, ConfErr>>()?;
        for i in 1..=path.len() {
            if seen.insert(path[..i].to_vec()) {
                prefixes.push((path[..i].to_vec(), Some(string(case, &["id"])?)));
            }
        }
    }
    let mut cases = vec![];
    for size in 1..=depth {
        // Counts through the suffixes with the last action fastest.
        let mut suffix = vec![0; size];
        loop {
            for (prefix, origin) in &prefixes {
                let path: Vec<String> = prefix.iter().cloned().chain(suffix.iter().map(|&i| actions[i].to_owned())).collect();
                if seen.contains(&path) {
                    continue;
                }
                if cases.len() == budget || path.len() > MAX_DEPTH {
                    return Ok((cases, true));
                }
                let id = format!("explore/{}{}", cases.len(), origin.map_or(String::new(), |o| format!("/{o}")));
                cases.push(obj(vec![("id", text(id)), ("purpose", text("probe")), ("steps", steps(&path))]));
                seen.insert(path);
            }
            let Some(i) = suffix.iter().rposition(|&d| d + 1 < actions.len()) else { break };
            suffix[i] += 1;
            suffix[i + 1..].fill(0);
        }
    }
    Ok((cases, false))
}

/// The first observation in which two reports of a plan differ.
struct Difference {
    case: usize,
    step: usize,
    json: Json,
}

fn difference(reference: &Json, variant: &Json) -> Result<Option<Difference>, ConfErr> {
    let (a, b) = (list(reference, &["plan", "results"])?, list(variant, &["plan", "results"])?);
    for (case, (a, b)) in a.iter().zip(b).enumerate() {
        for (step, (x, y)) in list(a, &["observations"])?.iter().zip(list(b, &["observations"])?).enumerate() {
            if x == y {
                continue;
            }
            let keys = |r: &Json| match r.get("state") {
                Some(Json::Object(fields)) => fields.iter().map(|f| f.0.clone()).collect::<Vec<_>>(),
                _ => vec![],
            };
            let value = |r: &Json, k: &str| r.get("state").and_then(|s| s.get(k)).cloned();
            let fields: BTreeSet<String> = keys(x).into_iter().chain(keys(y)).filter(|k| value(x, k) != value(y, k)).collect();
            let answer = |r: &Json| r.get("outcome").cloned().unwrap_or(Json::Null);
            let json = obj(vec![
                ("episode", int(case)), ("case", at(a, &["id"])?.clone()), ("step", int(step)), ("fields", strings(fields)),
                ("reference", answer(x)), ("variant", answer(y)),
            ]);
            return Ok(Some(Difference { case, step, json }));
        }
    }
    Ok(None)
}

/// The state before a request as a condition, if the model has no other state there and surely accepts the request.
fn certain_state(before: &Json, after: &Json) -> Option<String> {
    if before.get("candidates") != Some(&Json::Int(1)) || after.get("certainly_enabled") != Some(&Json::Bool(true)) {
        return None;
    }
    let Some(Json::Object(state)) = before.get("state") else { return None };
    let terms = state.iter().map(|(k, v)| match v {
        _ if !is_ident(k) => None,
        Json::Bool(true) => Some(k.clone()),
        Json::Bool(false) => Some(format!("not {k}")),
        Json::Int(i) => Some(format!("{k} == {i}")),
        Json::Str(s) if is_ident(s) => Some(format!("{k} == {s}")),
        _ => None,
    });
    let terms = terms.collect::<Option<Vec<_>>>()?;
    Some(if terms.is_empty() { "true".to_owned() } else { terms.join(" and ") })
}

/// Whether the variant refused a request that the original applied, as every request before it.
fn refuses(rows: &[Json], d: &Difference) -> bool {
    let refused = d.json.get("variant").and_then(Json::as_str) == Some("rejected");
    refused && d.step > 0 && rows[1..=d.step].iter().all(|r| outcome(r) == Some("applied"))
}

/// A checked plan under one of the contracts, with the report of the original.
struct Stage {
    name: &'static str,
    file: String,
    view: usize,
    plan: Json,
    reference: Json,
}

struct Diagnosis<'a> {
    b: &'a Bench<'a>,
    out: PathBuf,
    /// The given contract first.
    views: Vec<View>,
    stages: Vec<Stage>,
    checks: Vec<(String, Json)>,
}

impl Diagnosis<'_> {
    /// Save a plan and check the original with it. Another exit code than 0 ends the diagnosis.
    fn check(&mut self, name: &'static str, suffix: &str, view: usize, plan: Json) -> Result<u8, ConfErr> {
        let file = if name == "requirements" { "plan.json".to_owned() } else { format!("{name}{suffix}.json") };
        save(&self.out, &file, &plan)?;
        let reference = self.b.drive(&mut self.views[view], &self.b.original, &file, &plan)?;
        let head = obj(vec![("plan", text(file.clone())), ("cases", int(list(&plan, &["cases"])?.len()))]);
        let mut record = merged(head, &evidence(&reference)?);
        if !suffix.is_empty() {
            set(&mut record, "projection", text(file_name(&self.views[view].path)));
        }
        let passed = is_status(&reference, "CONFORMS");
        if !passed && reason(&reference) == Some("GUARD_FALSE") {
            let log = list(&reference, &["violation", "log"])?;
            if log.iter().filter(|o| o.get("op").and_then(Json::as_str) == Some("step")).all(|o| outcome(o) == Some("applied")) {
                let path: Vec<&str> = list(&record, &["actions"])?.iter().filter_map(Json::as_str).collect();
                let rule = format!("capability review_path: {}", path.join(" -> "));
                set(&mut record, "review", text("Check the model bound or implementation guard before accepting this path."));
                set(&mut record, "proposed_requirement", text(rule));
            }
        }
        self.checks.push((format!("{name}{suffix}"), record));
        if !passed {
            return Ok(index(&reference, &["exit_code"])? as u8);
        }
        self.stages.push(Stage { name, file, view, plan, reference });
        Ok(0)
    }

    /// Propose a requirement that this request must be accepted in the state before it. The plan of the requirement,
    /// which may take another path, must pass on the original and fail twice on the variant for that reason.
    fn propose(&mut self, n: usize, argv: &[String], stage: usize, (case, step): (usize, usize)) -> Result<Option<Json>, ConfErr> {
        let Stage { view, reference, .. } = &self.stages[stage];
        let rows = observations(reference, case)?;
        let (Some(before), Some(after)) = (step.checked_sub(1).and_then(|i| rows.get(i)), rows.get(step)) else { return Ok(None) };
        let Some(when) = certain_state(before, after) else { return Ok(None) };
        let given = read_utf8_file(Path::new(self.b.req))?;
        let words: HashSet<&str> = given.split(|c: char| !c.is_alphanumeric() && c != '_').collect();
        let label = (n..).map(|i| format!("review_enable_{i}")).find(|l| !words.contains(l.as_str())).unwrap_or_default();
        let rule = format!("must_enable {label}: {} when {when}", string(after, &["action"])?);
        let content = format!("{}\n{rule}\n", given.trim_end());

        let folder = TempDirGuard::new().map_err(|e| ConfErr::msg(e.message()))?;
        let (req, file) = (format!("review-{n}.txt"), format!("review-{n}.json"));
        save_text(folder.path(), &req, &content)?;
        let trial = folder.path().join(&req);
        let view = &mut self.views[*view];
        let plan = obligations(self.b.domain, &trial.to_string_lossy(), self.b.boundaries, self.b.spec, &view.path);
        let Ok(Ok(plan)) = plan else { return Ok(None) };
        let plan = with(&parse_json(&plan).map_err(ConfErr::msg)?, vec![("check_properties", Json::Bool(true))]);
        if !is_status(&self.b.drive(view, &self.b.original, &file, &plan)?, "CONFORMS") {
            return Ok(None);
        }
        let first = self.b.drive(view, argv, &file, &plan)?;
        let shown = evidence(&first)?;
        if !is_status(&first, "CONFORMANCE_VIOLATED") || reason(&first) != Some("ENABLED_REJECTED")
            || shown.get("requirement").and_then(Json::as_str) != Some(&label)
        {
            return Ok(None);
        }
        let again = self.b.drive(view, argv, &file, &plan)?;
        if evidence(&again)? != shown || failure(&again)? != failure(&first)? {
            return Ok(None);
        }
        save_text(&self.out, &req, &content)?;
        save(&self.out, &file, &plan)?;
        Ok(Some(obj(vec![("rule", text(rule)), ("requirements", text(req)), ("plan", text(file)), ("violation", shown)])))
    }

    /// Run a variant on the plan of a stage and judge what the plan says about it.
    fn review(&mut self, n: usize, argv: &[String], stage: usize) -> Result<Json, ConfErr> {
        let Stage { name, file, view, plan, reference } = &self.stages[stage];
        let (name, view) = (*name, *view);
        let variant = self.b.drive(&mut self.views[view], argv, file, plan)?;
        let mut item = merged(obj(vec![("stage", text(name))]), &evidence(&variant)?);
        let done = |item: Json, finding: &str| Ok(with(&item, vec![("finding", text(finding))]));
        let failed = is_status(&variant, "CONFORMANCE_VIOLATED");
        let mut finding;
        let candidate;
        let mut request = None;
        if failed {
            if violated(&variant, "episode").is_none() || reason(&variant) == Some("IMPLEMENTATION_ERROR") {
                return done(item, "UNRESOLVED");
            }
            candidate = extracted(&variant)?;
            finding = match name {
                "requirements" => "DETECTED",
                "explore" | "pbt" => "MISSING_PATH",
                _ => "OBSERVATION_GAP",
            };
            if name == "pbt" && reason(&variant) == Some("ENABLED_REJECTED") {
                // A strict probe demands acceptance. A named capability may only promise one path.
                let at = (index(&variant, &["violation", "episode"])?, index(&variant, &["violation", "step"])?);
                if observations(reference, at.0)?.get(at.1).and_then(outcome) == Some("applied") {
                    finding = "ACCEPTANCE_GAP";
                    request = Some(at);
                }
            }
        } else if is_status(&variant, "CONFORMS") || (is_status(&variant, "INCOMPLETE") && reason(&variant) == Some("PATH_NOT_REACHED")) {
            let Some(d) = difference(reference, &variant)? else {
                return done(item, if is_status(&variant, "CONFORMS") { "SURVIVED" } else { "UNRESOLVED" });
            };
            set(&mut item, "difference", d.json.clone());
            // A probe may refuse a request that the original applied. A stronger path is a proposal, not a detection.
            if !refuses(observations(reference, d.case)?, &d) {
                return done(item, "ALLOWED_DIFFERENCE");
            }
            let document = at(reference, &["plan", "document"])?;
            let case = &list(document, &["cases"])?[d.case];
            let required = obj(vec![
                ("id", at(case, &["id"])?.clone()), ("purpose", text("required_path")),
                ("steps", Json::Array(list(case, &["steps"])?[..d.step].to_vec())),
            ]);
            candidate = with(document, vec![("cases", Json::Array(vec![required])), ("check_properties", Json::Bool(true))]);
            finding = "ACCEPTANCE_GAP";
            request = Some((d.case, d.step));
        } else {
            return done(item, "UNRESOLVED");
        }
        let expected = failed.then_some(&variant);
        let Some(kept) = confirmed(self.b, &mut self.views[view], &self.out, n, argv, &candidate, expected, false)? else {
            if name.starts_with("pbt") && failed && violated(&variant, "episode") != Some(&Json::Int(0)) {
                // A leaking reset can need the earlier cases. Keep the whole sample and infer no rule from one case.
                let again = self.b.drive(&mut self.views[view], argv, file, plan)?;
                if evidence(&again)? == evidence(&variant)? && failure(&again)? == failure(&variant)? {
                    set(&mut item, "replay", text(file.clone()));
                    return done(item, "FULL_PLAN_ONLY");
                }
            }
            return done(item, "UNCONFIRMED");
        };
        if let (Some(request), "ACCEPTANCE_GAP") = (request, finding) {
            if let Some(proposal) = self.propose(n, argv, stage, request)? {
                set(&mut item, "proposal", proposal);
            }
        } else if finding == "MISSING_PATH" && reason(&variant) == Some("GUARD_FALSE") {
            set(&mut item, "review", text("Keep this rejection probe. Consider --boundaries for the final action."));
        }
        set(&mut item, "candidate", kept);
        done(item, finding)
    }
}

fn file_name(path: &str) -> String {
    Path::new(path).file_name().map_or_else(|| path.to_owned(), |n| n.to_string_lossy().into_owned())
}

/// Commands by unique name.
pub(super) fn variants(l: &Line, options: &[&str]) -> Result<Vec<Vec<Variant>>, ConfErr> {
    let mut names = HashSet::new();
    options.iter().map(|option| {
        l.pairs(option).into_iter().map(|(name, cmd)| {
            if !names.insert(name.to_owned()) {
                return ConfErr::fail("duplicate variant name");
            }
            Ok((name.to_owned(), command(cmd, &format!("the command of {name}"))?))
        }).collect()
    }).collect()
}

const KINDS: Kinds = Kinds {
    flags: &["--suggest-obs"],
    valued: &["--domain", "--req", "--cmd", "--boundaries", "--extend", "--depth", "--budget", "--pbt-plan", "--audit-obs", "--timeout", "--out"],
};

fn run(argv: &[String]) -> Result<(u8, String), ConfErr> {
    let l = Line::parse(argv, &KINDS, &["--variant"], &["spec", "obs"])?;
    let b = Bench::new(&l)?;
    let obs = &l.files[1];
    let out = PathBuf::from(l.need("--out")?);
    let limit = |name: &str, default: usize, most: usize| {
        let given = l.number::<i64>(name)?.map_or(Some(default), |n| usize::try_from(n).ok());
        given.filter(|n| (1..=most).contains(n)).ok_or_else(|| ConfErr::msg("depth or budget outside plan limits"))
    };
    let (depth, budget) = (limit("--depth", 1, MAX_DEPTH)?, limit("--budget", 100, MAX_EPISODES)?);
    let extend = l.all("--extend");
    if extend.iter().collect::<HashSet<_>>().len() != extend.len() {
        return ConfErr::fail("duplicate extension action");
    }
    let suggested = l.get("--suggest-obs").is_some();
    if suggested && l.get("--audit-obs").is_some() {
        return ConfErr::fail("argument --audit-obs: not allowed with argument --suggest-obs");
    }
    let variants = variants(&l, &["--variant"])?.remove(0);

    let plan = match b.plan(obs)? {
        Ok(plan) => plan,
        Err(code) => return Ok((code, String::new())),
    };
    let mut added = l.get("--audit-obs").map(|audit| added_observations(obs, audit)).transpose()?.unwrap_or_default();
    let sample = l.get("--pbt-plan").map(|path| sampled(path, &plan)).transpose()?;
    new_folder(&out)?;
    let mut d = Diagnosis { b: &b, out, views: vec![b.open(obs)?], stages: vec![], checks: vec![] };
    let mut more = vec![];
    let mut truncated = false;
    let mut code = d.check("requirements", "", 0, plan.clone())?;
    if code == 0 && !extend.is_empty() {
        let (cases, cut) = extensions(&plan, &extend, depth, budget)?;
        truncated = cut;
        more.push(("exploration", obj(vec![
            ("actions", strings(extend.iter().copied())), ("depth", int(depth)), ("truncated", Json::Bool(cut)), ("generated", int(cases.len())),
        ])));
        if !cases.is_empty() {
            code = d.check("explore", "", 0, with(&plan, vec![("cases", Json::Array(cases))]))?;
        }
    }
    if let Some(sample) = sample.as_ref().filter(|_| code == 0) {
        code = d.check("pbt", "", 0, sample.clone())?;
    }
    // Per further contract, the variable it was proposed for.
    let mut fields = vec![];
    if code == 0 {
        let contracts: Vec<(Option<String>, String)> = if suggested {
            let files = suggest(obs, &d.out)?;
            files.into_iter().map(|(field, name)| (Some(field), d.out.join(name).to_string_lossy().into_owned())).collect()
        } else {
            l.get("--audit-obs").map(|path| (None, path.to_owned())).into_iter().collect()
        };
        'contracts: for (i, (field, path)) in contracts.into_iter().enumerate() {
            let suffix = if suggested { format!("-{}", i + 1) } else { String::new() };
            added.extend(field.clone());
            let view = b.open(&path)?;
            let plans = [("observation", Some(&plan)), ("pbt_observation", sample.as_ref())];
            let plans = plans.into_iter().filter_map(|(name, p)| p.map(|p| Ok((name, view.rebind(p)?)))).collect::<Result<Vec<_>, ConfErr>>()?;
            fields.push((file_name(&path), field));
            d.views.push(view);
            for (name, plan) in plans {
                code = d.check(name, &suffix, i + 1, plan)?;
                if code != 0 {
                    break 'contracts;
                }
            }
        }
        if suggested {
            let each = fields.iter().map(|(name, field)| (name.clone(), strings(field.clone())));
            more.push(("observation_candidates", Json::Object(each.collect())));
        }
    }
    let mut rows = vec![];
    let mut detected = 0;
    if code == 0 {
        for (i, (name, argv)) in variants.iter().enumerate() {
            let mut attempts = vec![];
            let mut finding = "SURVIVED".to_owned();
            for stage in 0..d.stages.len() {
                let mut item = d.review(i + 1, argv, stage)?;
                finding = string(&item, &["finding"])?.to_owned();
                if let Some((contract, Some(field))) = d.stages[stage].view.checked_sub(1).map(|v| &fields[v]) {
                    set(&mut item, "projection", text(contract.clone()));
                    if finding == "OBSERVATION_GAP" {
                        let mapping = Json::Object(vec![(field.clone(), text(format!("$.{field}")))]);
                        set(&mut item, "proposal", obj(vec![("observation", text(contract.clone())), ("mapping", mapping)]));
                    }
                }
                attempts.push(item);
                if finding != "SURVIVED" {
                    break;
                }
            }
            detected += usize::from(finding == "DETECTED");
            rows.push(obj(vec![("name", text(name.clone())), ("attempts", Json::Array(attempts)), ("finding", text(finding))]));
        }
        more.push(("detected", int(detected)));
        if detected != variants.len() || truncated {
            code = 3;
        }
    }
    let mut report = vec![
        ("schema", text("xiryu-diagnosis/v1")),
        ("plan", text("plan.json")),
        ("variants", Json::Array(rows)),
        ("checks", Json::Object(d.checks)),
        ("scope", text("Driven paths only. Review suggestions against independent requirements.")),
        ("additional_observations", strings(added)),
    ];
    report.extend(more);
    report.push(("exit_code", int(code.into())));
    let report = obj(report);
    save(&d.out, "report.json", &report)?;
    Ok((code, to_pretty_json(&report)))
}

/// `argv`: the words after `test diagnose`.
pub(super) fn cmd_diagnose(argv: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::TEST_DIAGNOSE) {
        return code;
    }
    finish(run(argv))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A run that fails at its second request, with what was read after the first one.
    fn report(read: i64, reason: &str, outcome: &str) -> Json {
        let steps = r#"[{"action":"a"},{"action":"b"}]"#;
        parse_json(&format!(
            r#"{{"status":"CONFORMANCE_VIOLATED","violation":{{"episode":0,"step":2,"reason_code":"{reason}","observed":{{"x":3,"h":9}},
            "prev_belief_sample":[{{"x":2}}],"log":[{{"op":"reset"}},{{"op":"step","action":"a","outcome":"applied"}},{{"op":"step","action":"b","outcome":"{outcome}"}}]}},
            "plan":{{"document":{{"cases":[{{"id":"x","steps":{steps}}}]}},"hidden":["h"],"results":[{{"observations":[{{"state":{{"x":0,"h":0}}}},{{"state":{{"x":{read},"h":{read}}}}}]}}]}}}}"#
        )).unwrap_or(Json::Null)
    }

    #[test]
    fn a_detection_needs_the_same_observations_on_the_way() {
        let (first, other) = (report(1, "GUARD_FALSE", "applied"), report(7, "GUARD_FALSE", "applied"));
        let same = |again: &Json, histories| repeats(&first, again, Some(&first), 2, histories).ok();
        assert_eq!((same(&first, true), same(&other, false), same(&other, true)), (Some(true), Some(true), Some(false)));
        // Without an expected failure only a refused last request counts.
        let refused = report(1, "ENABLED_REJECTED", "rejected");
        let alone = |r: &Json, steps| repeats(r, r, None, steps, false).ok();
        assert_eq!((alone(&refused, 2), alone(&refused, 3), alone(&first, 2)), (Some(true), Some(false), Some(false)));
    }

    #[test]
    fn hidden_values_are_no_observations() {
        let mut d = report(1, "GUARD_FALSE", "applied");
        let before = history(&d).ok();
        let Json::Object(top) = &mut d else { return assert!(before.is_some()) };
        if let Some((_, Json::Object(v))) = top.iter_mut().find(|f| f.0 == "violation") {
            v.iter_mut().filter(|f| f.0 == "observed").for_each(|f| set(&mut f.1, "h", Json::Int(0)));
        }
        assert!(before.is_some() && before == history(&d).ok());
    }

    #[test]
    fn extensions_cover_every_suffix_once() -> Result<(), String> {
        let plan = parse_json(r#"{"cases":[{"id":"p","steps":[{"action":"a"}]},{"id":"q","steps":[{"action":"a"},{"action":"b"}]}]}"#)?;
        let shown = |depth, budget| {
            let (cases, cut) = extensions(&plan, &["a", "b"], depth, budget).unwrap_or_default();
            let paths = cases.iter().map(|c| {
                let steps = c.get("steps").and_then(Json::as_array).unwrap_or(&[]);
                let path: String = steps.iter().filter_map(|s| s.get("action")?.as_str()).collect();
                format!("{path}={}", c.get("id").and_then(Json::as_str).unwrap_or(""))
            });
            (paths.collect::<Vec<_>>().join(" "), cut)
        };
        assert_eq!(shown(1, 9), ("aa=explore/0/p aba=explore/1/q b=explore/2 abb=explore/3/q".into(), false));
        assert_eq!(shown(1, 3), ("aa=explore/0/p aba=explore/1/q b=explore/2".into(), true));
        // Eight more with two actions: ba bb after the reset, aaa aab after a, abaa abab abba abbb after ab.
        let (paths, cut) = shown(2, 99);
        let unique: BTreeSet<&str> = paths.split(' ').filter_map(|p| p.split('=').next()).collect();
        assert_eq!((unique.len(), paths.split(' ').count(), cut), (12, 12, false), "{paths}");
        Ok(())
    }

    #[test]
    fn another_failure_confirms_nothing() {
        let first = report(1, "GUARD_FALSE", "applied");
        let same = |r: &Json, e: &Json| repeats(r, r, Some(e), 2, false).ok();
        assert_eq!(same(&first, &first), Some(true));
        assert_eq!(same(&report(1, "TRANSITION_VIOLATED", "applied"), &first), Some(false));
        // An error of the implementation is no failure of the contract, even if it repeats.
        let broken = report(1, "IMPLEMENTATION_ERROR", "error");
        assert_eq!(same(&broken, &broken), Some(false));
    }

    #[test]
    fn long_paths_are_not_extended() {
        let steps = vec![r#"{"action":"a"}"#; MAX_DEPTH].join(",");
        let plan = parse_json(&format!(r#"{{"cases":[{{"id":"p","steps":[{steps}]}}]}}"#)).unwrap_or(Json::Null);
        let (cases, cut) = extensions(&plan, &["b"], 1, 5000).unwrap_or_default();
        assert_eq!((cases.len(), cut), (MAX_DEPTH, true));
    }

    fn row(state: &str, outcome: &str) -> Json {
        parse_json(&format!(r#"{{"state":{state},"outcome":"{outcome}","candidates":1,"certainly_enabled":true}}"#)).unwrap_or(Json::Null)
    }
    fn case(rows: &[Json]) -> Json {
        let result = obj(vec![("id", text("c")), ("observations", Json::Array(rows.to_vec()))]);
        obj(vec![("plan", obj(vec![("results", Json::Array(vec![result]))]))])
    }

    #[test]
    fn a_state_can_differ_with_equal_answers() {
        let same = row(r#"{"x":1,"y":2}"#, "applied");
        let a = case(&[same.clone(), same.clone()]);
        let b = case(&[same, row(r#"{"x":1,"y":3}"#, "applied")]);
        assert!(difference(&a, &a).is_ok_and(|d| d.is_none()));
        let d = difference(&a, &b).ok().flatten();
        assert!(d.is_some_and(|d| d.step == 1 && d.json.get("fields") == Some(&strings(["y"])) && !refuses(&[Json::Null, row("{}", "applied")], &d)));
    }

    #[test]
    fn only_the_first_refusal_is_a_gap() {
        let applied = row("{}", "applied");
        let at = |original: &[Json], variant: &[Json]| {
            let d = difference(&case(original), &case(variant)).ok().flatten();
            d.map(|d| refuses(original, &d))
        };
        let refused = row("{}", "rejected");
        assert_eq!(at(&[Json::Null, applied.clone()], &[Json::Null, refused.clone()]), Some(true));
        assert_eq!(at(&[Json::Null, refused.clone()], &[Json::Null, applied.clone()]), Some(false));
        assert_eq!(at(&[Json::Null, refused.clone(), applied], &[Json::Null, refused.clone(), refused]), Some(false));
    }

    #[test]
    fn a_proposal_needs_one_state_and_a_sure_request() {
        let before = row(r#"{"b":false,"n":2,"s":"go","t":true}"#, "applied");
        assert_eq!(certain_state(&before, &before).as_deref(), Some("not b and n == 2 and s == go and t"));
        assert_eq!(certain_state(&row("{}", "applied"), &before).as_deref(), Some("true"));
        assert_eq!(certain_state(&with(&before, vec![("candidates", int(2))]), &before), None);
        assert_eq!(certain_state(&before, &with(&before, vec![("certainly_enabled", Json::Bool(false))])), None);
        assert_eq!(certain_state(&row(r#"{"s":"no name"}"#, "applied"), &before), None);
    }
}
