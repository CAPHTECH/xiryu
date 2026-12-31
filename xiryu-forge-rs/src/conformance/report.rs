//! The `xiryu-conformance/v1` report and its text form.
use std::collections::HashSet;

use super::drive::{Event, LogItem, Settings, Violation};
use super::judge::Stats;
use super::model::{Model, Pair, State};
use super::plan::{CaseResult, Plan, Purpose, Row, SCHEMA};
use super::plain;
use super::search::Strategy;
use crate::json::Json;
use crate::meta_common::printable;
use crate::trace_json::{int_str, PyVal};

/// What a declarative spec adds to a report.
pub struct Domain {
    /// As given on the command line.
    pub name: String,
    pub obligations: usize,
    /// Shown and emitted name per action.
    pub mapping: Vec<(String, String)>,
    /// Digests of the domain, spec, observation and compiled model texts.
    pub identity: Vec<(&'static str, String)>,
}

/// What a report needs besides the run itself.
pub struct Context<'a> {
    pub domain: Option<&'a Domain>,
    pub version: &'a str,
}

pub struct Report {
    pub status: &'static str,
    pub argv: Vec<String>,
    pub settings: Settings,
    pub env: Vec<usize>,
    pub parallel: bool,
    pub undriven: Vec<usize>,
    pub exit_code: Option<i32>,
    pub episodes: usize,
    pub steps: usize,
    /// Pairs of actions fired at once.
    pub firings: usize,
    pub stats: Vec<Stats>,
    pub unapplied: Vec<usize>,
    pub pairs: Vec<Pair>,
    pub violation: Option<Violation>,
    pub plan: Option<Plan>,
    pub results: Vec<CaseResult>,
    pub guidance: Option<Json>,
}

pub fn obj(fields: Vec<(&str, Json)>) -> Json {
    Json::Object(fields.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
}
pub fn int(n: usize) -> Json {
    Json::Int(n as i64)
}
pub fn text(s: impl Into<String>) -> Json {
    Json::Str(s.into())
}
pub fn strings<S: Into<String>>(xs: impl IntoIterator<Item = S>) -> Json {
    Json::Array(xs.into_iter().map(text).collect())
}
pub fn maybe<T>(v: Option<T>, f: impl Fn(T) -> Json) -> Json {
    v.map_or(Json::Null, f)
}

/// JSON as received. A number outside i64, or with a fraction or an exponent, is written as a string.
pub fn received(v: &PyVal) -> Json {
    match v {
        PyVal::Null => Json::Null,
        PyVal::Bool(b) => Json::Bool(*b),
        PyVal::Int(i) => i.to_i64().map_or_else(|| text(int_str(i)), Json::Int),
        PyVal::Float(t) => text(t.clone()),
        PyVal::Str(s) => text(plain(s)),
        PyVal::List(xs) => Json::Array(xs.iter().map(received).collect()),
        PyVal::Dict(ps) => Json::Object(ps.iter().map(|(k, v)| (plain(k), received(v))).collect()),
    }
}

/// The JSON text as received: every number keeps its digits.
pub fn raw_json(v: &PyVal) -> String {
    match v {
        PyVal::Int(i) => int_str(i),
        PyVal::Float(t) => t.clone(),
        PyVal::List(xs) => format!("[{}]", xs.iter().map(raw_json).collect::<Vec<_>>().join(",")),
        PyVal::Dict(ps) => {
            let each = ps.iter().map(|(k, v)| format!("{}:{}", text(plain(k)).to_json_string(), raw_json(v)));
            format!("{{{}}}", each.collect::<Vec<_>>().join(","))
        }
        _ => received(v).to_json_string(),
    }
}

/// One line for a text report: keys in order, a space after each separator.
pub fn inline(v: &Json) -> String {
    match v {
        Json::Array(xs) => format!("[{}]", xs.iter().map(inline).collect::<Vec<_>>().join(", ")),
        Json::Object(ps) => {
            let mut each: Vec<String> = ps.iter().map(|(k, v)| format!("{}: {}", inline(&text(k.clone())), inline(v))).collect();
            each.sort();
            format!("{{{}}}", each.join(", "))
        }
        _ => printable(&v.to_json_string()),
    }
}

/// The plan as a document; `inputs` are always those of this run.
pub fn document(plan: &Plan, m: &Model, domain: &Domain) -> Json {
    let inputs = Json::Object(domain.identity.iter().map(|(k, v)| ((*k).to_owned(), text(v.clone()))).collect());
    if let Some(given) = &plan.document {
        let mut fields: Vec<(String, Json)> = given.iter().map(|(k, v)| (plain(k), received(v))).collect();
        match fields.iter_mut().find(|f| f.0 == "inputs") {
            Some(f) => f.1 = inputs,
            None => fields.push(("inputs".into(), inputs)),
        }
        return Json::Object(fields);
    }
    let cases = plan.cases.iter().map(|c| {
        let steps = c.steps.iter().map(|&a| obj(vec![("action", text(m.names.actions[a].clone()))])).collect();
        obj(vec![("id", text(c.id.clone())), ("purpose", text(c.purpose.name())), ("steps", Json::Array(steps))])
    });
    obj(vec![
        ("schema", text(SCHEMA)),
        ("domain", text(domain.name.clone())),
        ("inputs", inputs),
        ("cases", Json::Array(cases.collect())),
        ("check_properties", Json::Bool(plan.check_properties)),
    ])
}

/// One document per line, as in saved files.
pub fn encode(doc: &Json) -> String {
    doc.to_json_string() + "\n"
}

fn row_json(r: &Row, m: &Model) -> Json {
    let mut f = vec![("op", text(if r.action.is_some() { "step" } else { "reset" })), ("candidates", int(r.candidates))];
    if let Some(a) = r.action {
        f.push(("action", text(m.names.actions[a].clone())));
        f.push(("outcome", text(if r.applied { "applied" } else { "rejected" })));
    }
    let known = m.order.iter().filter_map(|&v| Some((m.names.vars[v].clone(), m.value(v, r.state[v]?))));
    f.push(("state", Json::Object(known.collect())));
    if !r.forbids.is_empty() {
        f.push(("forbids", strings(r.forbids.iter().cloned())));
    }
    if let Some(b) = r.certainly_enabled {
        f.push(("certainly_enabled", Json::Bool(b)));
    }
    obj(f)
}

fn summary(cases: &[super::plan::Case], results: &[CaseResult], m: &Model) -> Json {
    let status = |want: &[Purpose]| {
        let picked = cases.iter().zip(results).filter(|(c, _)| want.contains(&c.purpose));
        Json::Object(picked.map(|(c, r)| (c.id.clone(), text(r.status))).collect())
    };
    let mut transitions = HashSet::new();
    let mut outcomes: Vec<(usize, [usize; 2])> = vec![];
    for r in results {
        for w in r.rows.windows(2) {
            let Some(a) = w[1].action else { continue };
            let i = outcomes.iter().position(|o| o.0 == a).unwrap_or_else(|| {
                outcomes.push((a, [0, 0]));
                outcomes.len() - 1
            });
            outcomes[i].1[usize::from(w[1].applied)] += 1;
            if w[1].applied && w[0].candidates == 1 && w[1].candidates == 1 {
                transitions.insert((&w[0].state, a, &w[1].state));
            }
        }
    }
    let outcomes = outcomes.into_iter().map(|(a, [no, yes])| {
        (m.names.actions[a].clone(), obj(vec![("rejected", int(no)), ("applied", int(yes))]))
    });
    let unmet = cases.iter().zip(results).filter(|(_, r)| r.status != "PASS").map(|(c, _)| c.id.clone());
    obj(vec![
        ("requirements", status(&[Purpose::Witness, Purpose::MustEnable])),
        ("boundaries", status(&[Purpose::Boundary])),
        ("distinct_confirmed_transitions", int(transitions.len())),
        ("transition_denominator", Json::Null),
        ("outcomes", Json::Object(outcomes.collect())),
        ("unmet_cases", strings(unmet)),
    ])
}

impl Report {
    pub fn code(&self) -> u8 {
        match self.status {
            "CONFORMS" => 0,
            "INCOMPLETE" | "COVERAGE_INSUFFICIENT" => 3,
            "INVALID_TRACE" => 5,
            _ => 1,
        }
    }
    fn selection(&self) -> String {
        self.settings.seed.map_or("fixed plan".into(), |s| format!("seed {s}"))
    }

    fn scope(&self, m: &Model) -> (String, String) {
        let undriven: Vec<&str> = self.undriven.iter().map(|&a| m.names.actions[a].as_str()).collect();
        let env = if undriven.is_empty() {
            String::new()
        } else {
            format!(", env actions the implementation did not declare ({})", undriven.join(", "))
        };
        let unmodeled = format!(
            "runs, states and interleavings not driven{env}, implementation behaviour the projection (obs.toml) does not \
             read, anything not declared in the spec"
        );
        let reason = self.violation.as_ref().map_or("None", |v| v.reason);
        let scope = match (self.status, self.violation.as_ref().and_then(|v| v.episode)) {
            ("INCOMPLETE", _) => format!("planned case incomplete: {reason}"),
            ("CONFORMS", _) => format!(
                "{} driven episode(s) ({} steps, {} parallel firings, depth <= {}, {}) of the implementation conform to \
                 the spec through the projection; dynamic conformance, not a proof",
                self.episodes, self.steps, self.firings, self.settings.depth, self.selection()
            ),
            ("COVERAGE_INSUFFICIENT", _) => "the driven episodes conform, but some drivable action was never applied \
                 (--require-action-coverage); dynamic conformance, not a proof".into(),
            ("INVALID_TRACE", _) if self.results.iter().any(|r| r.status == "CONFORMANCE_VIOLATED") => {
                format!("not a proof: a driven state could not be projected ({reason}), earlier violations are recorded in plan.results")
            }
            ("INVALID_TRACE", _) => {
                format!("not a proof: a driven state could not be projected ({reason}), conformance not judged")
            }
            (_, None) => format!(
                "the driven episodes never applied an action the spec enabled ({reason}); not a proof about other runs"
            ),
            (_, Some(e)) => format!(
                "one driven run (episode {e}) that the spec does not explain ({reason}); not a proof about other runs"
            ),
        };
        (scope, unmodeled)
    }

    fn log_item(&self, l: &LogItem, m: &Model) -> Json {
        let name = |a: usize| m.names.actions[a].clone();
        let state = ("state", maybe(l.state.as_ref(), received));
        // The plan reproduces the states of a planned case.
        let shown = self.plan.is_none();
        let mut f = vec![];
        match &l.event {
            Event::Reset => {
                f.push(("op", text("reset")));
                f.extend(shown.then_some(state));
            }
            Event::Step { action, outcome, detail } => {
                f.extend([("op", text("step")), ("action", text(name(*action))), ("outcome", text(*outcome))]);
                if shown {
                    f.extend([state, ("detail", maybe(detail.clone(), text))]);
                }
            }
            Event::Pair { actions, answers, order } => {
                f.extend([
                    ("op", text("parallel")),
                    ("actions", strings(actions.map(name))),
                    ("outcomes", strings(answers.iter().map(|a| a.0))),
                    state,
                    ("details", Json::Array(answers.iter().map(|a| maybe(a.1.clone(), text)).collect())),
                ]);
                f.extend(order.map(|o| ("linearization", strings(o.map(name)))));
            }
        }
        obj(f)
    }

    fn settings_json(&self, m: &Model, continue_on_violation: bool) -> Json {
        let s = &self.settings;
        let mut f = vec![
            ("episodes", int(s.episodes)),
            ("depth", int(s.depth)),
            ("seed", maybe(s.seed, Json::Int)),
            ("timeout_s", Json::Float(s.timeout)),
            ("parallel_rate", Json::Float(s.parallel_rate)),
            ("check_init", Json::Bool(s.check_init)),
            ("require_action_coverage", Json::Bool(s.require_action_coverage)),
        ];
        if s.require_enabled {
            f.push(("require_enabled", Json::Bool(true)));
        }
        if self.plan.is_some() {
            f.push(("check_properties", Json::Bool(s.check_properties)));
        }
        if continue_on_violation {
            f.push(("continue_on_violation", Json::Bool(true)));
        }
        match s.pbt {
            Some(Strategy::Coverage) => f.push(("pbt_strategy", text("coverage"))),
            Some(Strategy::Mutation(a)) => {
                f.push(("pbt_strategy", text("mutation")));
                f.push(("mutation_action", text(m.names.actions[a].clone())));
            }
            _ => {}
        }
        obj(f)
    }

    pub fn json(&self, m: &Model, cx: &Context<'_>) -> Json {
        self.json_with_policy(m, cx, false)
    }

    pub(crate) fn json_with_policy(&self, m: &Model, cx: &Context<'_>, continue_on_violation: bool) -> Json {
        let acts = |xs: &[usize]| strings(xs.iter().map(|&a| m.names.actions[a].clone()));
        let per_action = |f: &dyn Fn(usize) -> Json| {
            Json::Object((0..m.len()).map(|a| (m.names.actions[a].clone(), f(a))).collect())
        };
        let mut f = vec![
            ("schema", text("xiryu-conformance/v1")),
            ("status", text(self.status)),
            ("exit_code", Json::Int(self.code().into())),
            ("assurance", text("dynamic conformance of the driven runs only; not a proof")),
            ("command", if self.plan.is_some() { strings(["<external target>"]) } else { strings(self.argv.iter().cloned()) }),
            ("protocol", text("xiryu-stdio/v1")),
            ("settings", self.settings_json(m, continue_on_violation)),
            ("roles", per_action(&|a| text(m.roles[a].clone()))),
        ];
        if let Some(d) = cx.domain {
            f.push(("spec_domain", text(d.name.clone())));
            f.push(("translation_validation", obj(vec![
                ("status", text("PASS")),
                ("obligations", int(d.obligations)),
                ("transitions_included", Json::Bool(true)),
            ])));
            f.push(("action_name_mapping", Json::Object(d.mapping.iter().map(|(k, v)| (k.clone(), text(v.clone()))).collect())));
        }
        if let (Some(p), Some(d)) = (&self.plan, cx.domain) {
            let results = p.cases.iter().zip(&self.results).map(|(c, r)| {
                let mut f = vec![
                    ("id", text(c.id.clone())),
                    ("purpose", text(c.purpose.name())),
                    ("status", text(r.status)),
                    ("planned", int(r.planned)),
                    ("observations", Json::Array(r.rows.iter().map(|r| row_json(r, m)).collect())),
                ];
                f.extend(r.reason.map(|x| ("reason", text(x))));
                if let Some((step, action)) = r.failure {
                    f.push(("failure_step", int(step)));
                    f.extend(action.map(|a| ("failure_action", text(m.names.actions[a].clone()))));
                }
                obj(f)
            });
            let doc = document(p, m, d);
            let sha = p.sha256.clone().unwrap_or_else(|| crate::sha256::sha256_hex(encode(&doc).as_bytes()));
            f.push(("plan", obj(vec![
                ("document", doc),
                ("sha256", text(sha)),
                ("version", text(cx.version)),
                ("results", Json::Array(results.collect())),
                ("hidden", strings(m.hidden.iter().map(|&v| m.names.vars[v].clone()))),
                ("properties", if self.settings.check_properties { int(m.properties()) } else { Json::Null }),
            ])));
        }
        f.push(("handshake", obj(vec![("env", acts(&self.env)), ("parallel", Json::Bool(self.parallel))])));
        f.push(("undriven_env", acts(&self.undriven)));
        f.push(("implementation_exit_code", maybe(self.exit_code, |c| Json::Int(c.into()))));
        let sum = |g: fn(&Stats) -> usize| int(self.stats.iter().map(g).sum());
        f.push(("stats", obj(vec![
            ("episodes", int(self.episodes)),
            ("steps", int(self.steps)),
            ("parallel", int(self.firings)),
            ("applied", sum(|s| s.applied)),
            ("rejected", sum(|s| s.rejected)),
        ])));
        let pairs = self.pairs.iter().map(|p| {
            obj(vec![("pair", acts(&p.actions)), ("kind", text(p.kind)), ("fired", int(p.fired))])
        });
        let mut coverage = vec![
            ("actions", per_action(&|a| {
                let s = &self.stats[a];
                obj(vec![
                    ("role", text(m.roles[a].clone())),
                    ("attempted", int(s.attempted)),
                    ("attempted_enabled", int(s.attempted_enabled)),
                    ("applied", int(s.applied)),
                    ("rejected", int(s.rejected)),
                ])
            })),
            ("actions_never_applied", acts(&self.unapplied)),
            ("parallel_pairs", Json::Array(pairs.collect())),
            ("counted_over", text(if continue_on_violation {
                "every driven step across executed cases"
            } else {
                "every driven step until the first violation"
            })),
        ];
        coverage.extend(self.guidance.clone().map(|g| ("guidance", g)));
        coverage.extend(self.plan.as_ref().map(|p| ("plan", summary(&p.cases, &self.results, m))));
        f.push(("coverage", obj(coverage)));
        f.push(("violation", maybe(self.violation.as_ref(), |v| {
            let states = |b: &[State]| Json::Array(b.iter().map(|s| m.state_json(s, false)).collect());
            obj(vec![
                ("reason_code", text(v.reason)),
                ("episode", maybe(v.episode, int)),
                ("step", maybe(v.step, int)),
                ("detail", text(v.detail.clone())),
                ("observed", maybe(v.observed.as_ref(), |s| m.state_json(s, true))),
                ("prev_belief_size", maybe(v.belief.as_ref(), |b| int(b.len()))),
                ("prev_belief_sample", maybe(v.belief.as_ref(), |_| states(v.sample()))),
                ("log", Json::Array(v.log.iter().map(|l| self.log_item(l, m)).collect())),
            ])
        })));
        let (scope, unmodeled) = self.scope(m);
        f.push(("scope", text(scope)));
        f.push(("unmodeled", text(unmodeled)));
        obj(f)
    }

    /// `extra`: lines about saved PBT artifacts.
    pub fn text(&self, m: &Model, cx: &Context<'_>, extra: &[String]) -> String {
        self.text_with_policy(m, cx, extra, false)
    }

    pub(crate) fn text_with_policy(&self, m: &Model, cx: &Context<'_>, extra: &[String], continue_on_violation: bool) -> String {
        let act = |a: usize| m.names.actions[a].as_str();
        let list = |xs: &[usize]| if xs.is_empty() { "-".into() } else { xs.iter().map(|&a| act(a)).collect::<Vec<_>>().join(", ") };
        let each = |f: &dyn Fn(usize) -> String| (0..m.len()).map(f).collect::<Vec<_>>().join(", ");
        let total = |g: fn(&Stats) -> usize| self.stats.iter().map(g).sum::<usize>();
        let mut out = vec![
            format!("Result: {}", self.status),
            format!(
                "Detail: {} episode(s), {} step(s) + {} parallel firing(s) ({} applied, {} rejected); {}, depth {}; \
                 dynamic conformance, not a proof",
                self.episodes, self.steps, self.firings, total(|s| s.applied), total(|s| s.rejected), self.selection(), self.settings.depth
            ),
        ];
        if let Some(p) = &self.plan {
            for (c, r) in p.cases.iter().zip(&self.results) {
                let mut line = format!("Case {}: {}", printable(&c.id), r.status);
                if continue_on_violation {
                    if let Some(reason) = r.reason {
                        line.push_str(&format!(" {reason}"));
                    }
                    if let Some((step, action)) = r.failure {
                        line.push_str(&format!(" at step {step}"));
                        if let Some(a) = action {
                            line.push_str(&format!(" ({})", printable(act(a))));
                        }
                    }
                }
                out.push(line);
            }
        }
        out.extend(extra.iter().cloned());
        if let Some(d) = cx.domain {
            out.push(format!(
                "Domain: {} (1-step DRAT TV: PASS, {} obligations, transitions included)", printable(&d.name), d.obligations
            ));
        }
        out.push(format!(
            "Roles: {}; UNDRIVEN_ENV: {}", each(&|a| format!("{}={}", act(a), m.roles[a])), list(&self.undriven)
        ));
        out.push(format!(
            "Applied: {}; never applied: {}", each(&|a| format!("{} {}", act(a), self.stats[a].applied)), list(&self.unapplied)
        ));
        if !self.pairs.is_empty() {
            let pairs = self.pairs.iter().map(|p| format!("{}||{} {} x{}", act(p.actions[0]), act(p.actions[1]), p.kind, p.fired));
            out.push(format!("Parallel pairs: {}", pairs.collect::<Vec<_>>().join(", ")));
        } else if !self.parallel {
            out.push("Parallel pairs: - (the implementation did not declare `parallel`)".into());
        }
        if let Some(v) = &self.violation {
            out.push(format!("Violation ({}): {}", v.reason, printable(&v.detail)));
            if let Some(s) = &v.observed {
                out.push(format!("  observed abstract: {}", sorted(&m.state_json(s, true))));
            }
        }
        let (scope, unmodeled) = self.scope(m);
        let lines: String = out.iter().map(|l| format!("[conformance] {l}\n")).collect();
        lines + &crate::cli::agent::scope_line(&scope, &unmodeled) + "\n"
    }
}

/// `json.dumps(state, sort_keys=True)`: sorted keys, spaces after separators, ASCII only.
fn sorted(state: &Json) -> String {
    let Json::Object(fields) = state else { return state.to_json_string() };
    let mut fields: Vec<_> = fields.iter().collect();
    fields.sort_by(|a, b| a.0.cmp(&b.0));
    let ascii = |s: String| s.chars().fold(String::new(), |mut out, c| {
        if c.is_ascii() {
            out.push(c);
        } else {
            c.encode_utf16(&mut [0; 2]).iter().for_each(|u| out += &format!("\\u{u:04x}"));
        }
        out
    });
    let items = fields.iter().map(|(k, v)| format!("{}: {}", ascii(text(k.clone()).to_json_string()), ascii(v.to_json_string())));
    format!("{{{}}}", items.collect::<Vec<_>>().join(", "))
}
