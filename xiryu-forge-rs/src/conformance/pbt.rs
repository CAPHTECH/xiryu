//! Saved artifacts of a stateful property run: the sampled plan, its suite, a shortened failure and the check of a
//! mutant against the original implementation. Verdicts belong to the driver.
use std::path::{Path, PathBuf};

use super::drive::{drive, Input, Settings};
use super::model::Model;
use super::plan::{failure_key, reduce_steps, Plan};
use super::report::{document, encode, int, obj, text, Context, Domain, Report};
use super::search::Strategy;
use super::ConfErr;
use crate::json::Json;
use crate::py_text::py_strerror;

pub struct Session<'a> {
    pub dir: PathBuf,
    pub model: &'a mut Model,
    pub input: Input<'a>,
    /// The original implementation.
    pub reference: Option<&'a [String]>,
    pub domain: &'a Domain,
    pub cx: Context<'a>,
    pub budget: usize,
    /// Fails when an input file no longer has the text this run was started with.
    pub unchanged: &'a dyn Fn() -> Result<(), ConfErr>,
}

/// What was saved, for the report.
pub struct Saved {
    pub json: Json,
    pub lines: Vec<String>,
}

pub fn prepare(dir: &Path, json_out: Option<&str>) -> Result<(), ConfErr> {
    let absolute = |p: &Path| crate::annotations::py_resolve(p);
    if let Some(out) = json_out.filter(|p| *p != "-") {
        if absolute(Path::new(out)).parent() == Some(&absolute(dir)) {
            return ConfErr::fail("write --json-out outside the --pbt directory (report.json is provided)");
        }
    }
    std::fs::create_dir(dir).map_err(|e| ConfErr::msg(format!("--pbt needs a new directory: {}: {}", dir.display(), py_strerror(&e))))
}

struct Shrink {
    status: &'static str,
    runs: usize,
    fields: Vec<(&'static str, Json)>,
}

impl Shrink {
    fn json(&self) -> Json {
        let mut f = vec![("status", text(self.status)), ("runs", int(self.runs))];
        f.extend(self.fields.iter().cloned());
        obj(f)
    }
}

impl Session<'_> {
    fn write(&self, name: &str, doc: &Json) -> Result<(), ConfErr> {
        let path = self.dir.join(name);
        std::fs::write(&path, encode(doc))
            .map_err(|e| ConfErr::msg(format!("cannot write {}: {}", path.display(), py_strerror(&e))))
    }

    /// Run a fixed plan against the implementation, or against the original one.
    fn replay(&mut self, plan: &Plan, like: &Report, original: bool) -> Result<Report, ConfErr> {
        (self.unchanged)()?;
        let argv = match self.reference {
            Some(r) if original => r,
            _ => self.input.argv,
        };
        // The settings of a plain `--plan` run.
        let set = Settings { pbt: None, require_enabled: false, require_action_coverage: false, ..like.settings.clone() };
        drive(self.model, &Input { obs: self.input.obs, argv }, Some(plan), set)
    }

    fn assess(&mut self, report: &Report, plan: &Plan) -> Result<(&'static str, Json), ConfErr> {
        let baseline = self.replay(plan, report, true)?;
        self.write("reference.json", &baseline.json(self.model, &self.cx))?;
        if baseline.status != "CONFORMS" {
            return ConfErr::fail("original failed the sampled plan; see reference.json (no mutation verdict)");
        }
        let action = match report.settings.pbt {
            Some(Strategy::Mutation(a)) => Some(a),
            _ => None,
        };
        let attempts = action.map(|a| report.stats[a].attempted);
        let status = match &report.violation {
            None if report.status == "CONFORMS" => if attempts == Some(0) { "not_attempted" } else { "survived" },
            Some(v) if report.status == "CONFORMANCE_VIOLATED" && v.episode.is_some() && v.reason != "IMPLEMENTATION_ERROR" => {
                if attempts == Some(0) {
                    "not_attempted"
                } else {
                    let second = self.replay(plan, report, false)?;
                    self.write("confirmation.json", &second.json(self.model, &self.cx))?;
                    if same_failure(&second, report) { "detected" } else { "unconfirmed" }
                }
            }
            _ => "inconclusive",
        };
        let shown = |a: usize| text(self.model.names.actions[a].clone());
        Ok((status, obj(vec![
            ("status", text(status)),
            ("action", action.map_or(Json::Null, shown)),
            ("attempts", attempts.map_or(Json::Null, int)),
            ("reference", text("CONFORMS")),
        ])))
    }

    fn shrink(&mut self, report: &Report, plan: &Plan, episode: usize, info: &mut Shrink) -> Result<(), ConfErr> {
        let steps = plan.cases[episode].steps.clone();
        info.status = "disabled";
        info.fields.push(("original_steps", int(steps.len())));
        let failure = document(&plan.single(episode, &steps), self.model, self.domain);
        self.write("failure.json", &failure)?;
        if self.budget == 0 {
            return Ok(());
        }
        info.status = "replay_error";
        let expected = report.violation.as_ref().map(|v| failure_key(v, &report.results));
        let (found, stop) = reduce_steps(&steps, self.budget, |steps| {
            info.runs += 1;
            let r = self.replay(&plan.single(episode, steps), report, false)?;
            Ok(r.status == "CONFORMANCE_VIOLATED"
                && r.violation.as_ref().is_some_and(|v| {
                    v.episode == Some(0) && v.step == Some(steps.len()) && Some(failure_key(v, &r.results)) == expected
                }))
        })?;
        if let Some(steps) = &found {
            let regression = plan.single(episode, steps);
            if self.reference.is_some() && self.replay(&regression, report, true)?.status != "CONFORMS" {
                info.status = "reference_failed";
                info.fields.push(("stop", text(stop)));
                return Ok(());
            }
            self.write("regression.json", &document(&regression, self.model, self.domain))?;
        }
        info.status = if found.is_some() { "reproduced" } else { "unconfirmed" };
        info.fields.push(("stop", text(stop)));
        info.fields.extend(found.map(|s| ("steps", int(s.len()))));
        Ok(())
    }

    /// Save everything. `spec` and `obs` are absolute paths. The full plan keeps the coverage gate; an isolated
    /// counterexample tests only the failure.
    pub fn save(&mut self, report: &Report, spec: &str, obs: &str) -> Result<Saved, ConfErr> {
        let Some(plan) = &report.plan else { return ConfErr::fail("internal error: a property run without a plan") };
        let suite = |file: &str, gate: Option<bool>| {
            let mut f = vec![
                ("domain", text(self.domain.name.clone())),
                ("spec", text(spec)),
                ("obs", text(obs)),
                ("plan", text(file)),
                ("whole_plan", Json::Bool(true)),
                ("check_properties", Json::Bool(true)),
            ];
            f.extend(gate.map(|g| ("require_action_coverage", Json::Bool(g))));
            obj(f)
        };
        self.write("plan.json", &document(plan, self.model, self.domain))?;
        self.write("suite.json", &suite("plan.json", Some(report.settings.require_action_coverage)))?;
        let isolated = suite("regression.json", None);
        let mutation = if self.reference.is_some() { Some(self.assess(report, plan)?) } else { None };
        let mut info = Shrink { status: "not_applicable", runs: 0, fields: vec![] };
        let failed = report.violation.as_ref().and_then(|v| v.episode).filter(|_| report.status == "CONFORMANCE_VIOLATED");
        let mut result = Ok(());
        if let Some(episode) = failed.filter(|_| mutation.as_ref().is_none_or(|m| m.0 == "detected")) {
            result = self.shrink(report, plan, episode, &mut info);
            if result.is_ok() && info.status == "reproduced" {
                self.write("regression-suite.json", &isolated)?;
            }
        }
        let shown = self.dir.display().to_string();
        let mut f = vec![
            ("directory", text(shown.clone())),
            ("properties", int(self.model.properties())),
            ("shrink_budget", int(self.budget)),
            ("shrink", info.json()),
        ];
        let mut lines = vec![];
        if let Some((status, json)) = mutation {
            f.push(("mutation", json));
            lines.push(format!("Mutation: {status}"));
        }
        lines.push(format!(
            "PBT: {} state properties, {}, artifacts in {}",
            self.model.properties(), info.status, crate::meta_common::printable(&shown)
        ));
        let saved = Saved { json: with_pbt(report.json(self.model, &self.cx), obj(f)), lines };
        // The original verdict is kept on disk even when a replay fails; the command still has no verdict.
        self.write("report.json", &saved.json)?;
        result.map(|()| saved)
    }
}

fn with_pbt(report: Json, pbt: Json) -> Json {
    match report {
        Json::Object(mut f) => {
            f.push(("pbt".into(), pbt));
            Json::Object(f)
        }
        other => other,
    }
}

fn same_failure(a: &Report, b: &Report) -> bool {
    let (Some(v), Some(w)) = (&a.violation, &b.violation) else { return false };
    a.status == b.status
        && (v.episode, v.step) == (w.episode, w.step)
        && failure_key(v, &a.results) == failure_key(w, &b.results)
}
