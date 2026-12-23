//! `xiryu distinguish`: compare two models, replay the difference on an implementation and report both
//! (`xiryu-distinguish/v1`).
use super::product::{Hint, Limits, Pairing, Search, Side, Witness};
use super::replay::{Misfit, Replay, Subject};
use super::report::{inline, int, maybe, obj, raw_json, received, strings, text};
use super::{drive, ConfErr};
use crate::json::Json;
use crate::meta_common::{printable, Mutant};

const SCHEMA: &str = "xiryu-distinguish/v1";

pub struct Contrast<'a> {
    pub limits: Limits,
    /// Env actions to drive without an implementation, or `all`.
    pub env: Option<&'a str>,
    pub argv: Option<&'a [String]>,
    pub timeout: f64,
    pub check_init: bool,
    /// The mutation the right model comes from.
    pub mutant: Option<&'a Mutant>,
    /// The domain as given, and per side its action names and translation obligations.
    pub domain: Option<(&'a str, &'a [(String, String)], [usize; 2])>,
}

pub struct Compared {
    pub json: Json,
    pub text: String,
    pub code: u8,
    /// The replayed trace as JSON lines.
    pub trace: Option<String>,
}

/// The mutations of a spec, for `--list-mutants`.
pub fn listing(spec: &str, domain: Option<&str>, format: &str, mutants: &[Mutant]) -> (Json, String) {
    let (scope, unmodeled) = (
        format!("{} mutation(s) generated directly by the `#4` meta generator; not solved or replayed", mutants.len()),
        "whether any mutation is caught by `meta` or distinguished under an obs.toml",
    );
    let json = obj(vec![
        ("schema", text(SCHEMA)),
        ("status", text("MUTANTS_LISTED")),
        ("exit_code", int(0)),
        ("mode", text("list_mutants")),
        ("spec", text(spec)),
        ("spec_domain", maybe(domain, text)),
        ("format", text(format)),
        ("mutants", Json::Array(mutants.iter().map(|m| Json::Object(m.fields(true))).collect())),
        ("scope", text(scope.clone())),
        ("unmodeled", text(unmodeled)),
    ]);
    let mut lines = vec![
        format!("Result: MUTANTS_LISTED ({} meta mutant(s))", mutants.len()),
        format!("Source: {}{}", printable(spec), domain.map_or(String::new(), |d| format!(" (domain: {})", printable(d)))),
    ];
    lines.extend(mutants.iter().map(|m| {
        let tag = if m.unchanged() { " [transitions unchanged]" } else { "" };
        format!("  mutant {} ({}){tag} @ {}: {}", m.id, m.class(), printable(&m.place()), printable(&m.label))
    }));
    (json, lined(&lines, &scope, unmodeled))
}

fn lined(lines: &[String], scope: &str, unmodeled: &str) -> String {
    let body: String = lines.iter().map(|l| format!("[distinguish] {l}\n")).collect();
    format!("{body}{}\n", crate::cli::agent::scope_line(scope, unmodeled))
}

/// The part of the report about the two models.
struct Findings {
    status: &'static str,
    reason: Option<&'static str>,
    detail: String,
    search: Search,
    hints: [Vec<Hint>; 2],
}

impl Findings {
    /// A mutation of properties or fairness needs no search.
    fn unchanged(m: &Mutant) -> Findings {
        let reason = if m.scope() == "property_only" { "PROPERTY_ONLY_MUTATION" } else { "FAIRNESS_ONLY_MUTATION" };
        Findings {
            status: "NO_DIFFERENCE",
            reason: Some(reason),
            detail: format!(
                "selected meta mutation {} ({} / {}) leaves the finite transition relation unchanged; no finite input \
                 sequence can observationally distinguish the two transition models",
                m.id, m.category, m.kind
            ),
            search: Search { witness: None, stopped_by: m.scope(), explored: 0, deepest: 0 },
            hints: Default::default(),
        }
    }

    fn new(sides: &mut [Side; 2], pairing: &Pairing, driven: &[usize], undriven: &[usize], limits: Limits) -> Result<Findings, ConfErr> {
        let search = pairing.search(sides, driven, limits)?;
        if let Some(w) = &search.witness {
            let inputs = w.inputs();
            let detail = format!(
                "first observational difference ({}) at step {} via {}", w.kind, inputs.len(), quoted(&pairing.names(&inputs))
            );
            return Ok(Findings { status: "DISTINGUISHED", reason: None, detail, search, hints: Default::default() });
        }
        let hints = pairing.hints(sides, driven, undriven, limits)?;
        let depth = limits.depth;
        let (reason, detail) = if search.stopped_by == "state_budget" {
            ("STATE_BUDGET", format!(
                "no observational difference found before state budget ({} product states); search stopped early", limits.states
            ))
        } else if !hints[0].is_empty() {
            let vars: Vec<&str> = hints[0].iter().flat_map(|h| &h.vars).map(|v| v.0.as_str()).collect();
            ("HIDDEN_ONLY_DIFFERENCE", format!(
                "no observational difference under current obs.toml within horizon <= {depth}; internal state differs on \
                 hidden variable(s): {}", vars.join(", ")
            ))
        } else if let [h, ..] = &hints[1][..] {
            ("UNDRIVEN_ENV_ONLY", format!(
                "no observational difference over drivable actions within horizon <= {depth}; difference requires undriven \
                 env action(s): {}", pairing.names(&h.env).join(", ")
            ))
        } else if search.stopped_by == "depth_limit" {
            ("DEPTH_LIMIT", format!(
                "no observational difference found within horizon <= {depth} ({} product state(s) explored; depth limit reached)",
                search.explored
            ))
        } else {
            ("CLOSURE_NO_DIFFERENCE", format!(
                "no observational difference found across {} reachable product state(s) within horizon <= {depth} (under \
                 current obs.toml and drivable actions)", search.explored
            ))
        };
        let status = if reason == "STATE_BUDGET" { "INCOMPLETE" } else { "NO_DIFFERENCE" };
        Ok(Findings { status, reason: Some(reason), detail, search, hints })
    }

    fn json(&self, sides: &[Side; 2], p: &Pairing, limits: Limits, unchanged: bool) -> Json {
        let w = self.search.witness.as_ref();
        let changed = if unchanged {
            Json::Bool(false)
        } else if w.is_some() || self.hints.iter().any(|h| !h.is_empty()) {
            Json::Bool(true)
        } else {
            Json::Null
        };
        let hint_text = |h: &Hint, what: String| {
            let inputs = p.names(&h.inputs);
            let detail = format!("{what} distinguishes the models at step {} via {}", inputs.len(), quoted(&inputs));
            [("distinguishing_depth", int(inputs.len())), ("input_sequence", strings(inputs)), ("detail", text(detail))]
        };
        let observations = self.hints[0].iter().flat_map(|h| h.vars.iter().map(move |v| (h, v))).map(|(h, (name, [l, r]))| {
            let mut f = vec![("variable", text(name.clone())), ("kind", text("hidden_variable")), ("left_value", l.clone()), ("right_value", r.clone())];
            f.extend(hint_text(h, format!("exposing hidden variable `{name}` in obs.toml [map]")));
            obj(f)
        });
        let env = self.hints[1].iter().map(|h| {
            let vars: Vec<&str> = h.vars.iter().map(|v| v.0.as_str()).collect();
            let also = if vars.is_empty() { String::new() } else { format!(" and exposing hidden variable(s) {}", vars.join(", ")) };
            let what = format!("driving undriven env action(s) {}{also}", p.names(&h.env).join(", "));
            let mut f = vec![("actions", strings(p.names(&h.env))), ("requires_observations", strings(vars))];
            f.extend(hint_text(h, what));
            obj(f)
        });
        obj(vec![
            ("status", text(self.status)),
            ("reason_code", maybe(self.reason, text)),
            ("detail", text(self.detail.clone())),
            ("transitions_changed", changed),
            ("diverging_step", maybe(w, |w| int(w.stages.len() - 1))),
            ("divergence_kind", maybe(w, |w| text(w.kind))),
            ("input_sequence", maybe(w, |w| strings(p.names(&w.inputs())))),
            ("expected_trace", maybe(w, |w| expected(sides, p, w))),
            ("search", obj(vec![
                ("horizon", int(limits.depth)),
                ("max_states", int(limits.states)),
                ("explored_product_states", int(self.search.explored)),
                ("max_depth_explored", int(self.search.deepest)),
                ("exhaustive_within_horizon", Json::Bool(self.search.stopped_by != "state_budget")),
                ("reached_closure", Json::Bool(unchanged || self.search.stopped_by == "closure")),
                ("stopped_by", text(self.search.stopped_by)),
            ])),
            ("suggested_observations", Json::Array(observations.collect())),
            ("suggested_env_actions", Json::Array(env.collect())),
        ])
    }
}

/// Names as a list in a message.
fn quoted(names: &[&str]) -> String {
    let each: Vec<String> = names.iter().map(|n| crate::py_text::py_repr(n)).collect();
    format!("[{}]", each.join(", "))
}

fn verdict(applied: bool) -> &'static str {
    if applied { "applied" } else { "rejected" }
}

fn expected(sides: &[Side; 2], p: &Pairing, w: &Witness) -> Json {
    let last = w.stages.len() - 1;
    Json::Array(w.stages.iter().enumerate().map(|(t, s)| {
        let [l, r] = [0, 1].map(|k| sides[k].m.state_json(&s.states[k], true));
        let differs = ("differs", Json::Bool(t == last));
        if t == 0 {
            return obj(vec![("step", int(0)), ("op", text("reset")), ("left_observed", l), ("right_observed", r), differs]);
        }
        obj(vec![
            ("step", int(t)),
            ("op", text("step")),
            ("action", text(p.inputs[s.input].name.clone())),
            ("left_outcome", text(verdict(s.applied[0]))),
            ("left_observed", l),
            ("right_outcome", text(verdict(s.applied[1]))),
            ("right_observed", r),
            differs,
        ])
    }).collect())
}

fn measured(replay: &Replay, p: &Pairing, planned: usize) -> Json {
    let steps = replay.answers.iter().enumerate().map(|(t, a)| {
        let mut f = vec![("step", int(t)), ("op", text(if t == 0 { "reset" } else { "step" }))];
        if let Some(i) = a.input {
            f.push(("action", text(p.inputs[i].name.clone())));
            f.push(("outcome", text(a.answer.0)));
            f.push(("detail", maybe(a.answer.1.clone(), text)));
        }
        f.push(("raw_state", maybe(a.raw.as_ref(), received)));
        f.push(("observed", a.observed.clone().unwrap_or(Json::Null)));
        obj(f)
    });
    obj(vec![
        ("steps", Json::Array(steps.collect())),
        ("completed_steps", int(replay.answers.len() - 1)),
        ("planned_steps", int(planned)),
        ("stopped_early_at", maybe(replay.invalid.as_ref().map_or(replay.stopped, |m| m.step), int)),
    ])
}

fn evaluation(replay: &Replay, matches: &str) -> Json {
    let side = |m: &Option<Misfit>, first: (&'static str, Json), step: &'static str| {
        obj(vec![
            first,
            (step, maybe(m.as_ref().and_then(|m| m.step), int)),
            ("reason_code", maybe(m.as_ref(), |m| text(m.reason))),
            ("detail", maybe(m.as_ref(), |m| text(m.detail.clone()))),
        ])
    };
    let exact = |m: &Option<Misfit>| side(m, ("matches", Json::Bool(m.is_none())), "mismatch_step");
    let semantic = |m: &Option<Misfit>| {
        side(m, ("status", text(m.as_ref().map_or("CONFORMS", |m| m.status))), "failed_step")
    };
    obj(vec![
        ("exact_observation", obj(vec![
            ("matches_model", text(matches)), ("left", exact(&replay.exact[0])), ("right", exact(&replay.exact[1])),
        ])),
        ("conformance_semantics", obj(vec![
            ("left", semantic(&replay.semantic[0])), ("right", semantic(&replay.semantic[1])),
        ])),
    ])
}

/// The rows of a trace that `trace refine --jsonl` reads, numbers as received.
fn trace(replay: &Replay, p: &Pairing) -> String {
    replay.answers.iter().map(|a| {
        let state = a.raw.as_ref().map_or("null".into(), raw_json);
        match a.input {
            None => format!("{{\"state\":{state}}}\n"),
            Some(i) => {
                let (action, outcome) = (text(p.inputs[i].name.clone()), text(a.answer.0));
                format!("{{\"action\":{},\"outcome\":{},\"state\":{state}}}\n", action.to_json_string(), outcome.to_json_string())
            }
        }
    }).collect()
}

/// Env actions named by `--env`; the rest stay undriven.
fn allowed(p: &Pairing, given: Option<&str>) -> Result<Vec<usize>, ConfErr> {
    let env: Vec<usize> = (0..p.inputs.len()).filter(|&i| p.inputs[i].role == "env").collect();
    match given.map(str::trim) {
        None => Ok(vec![]),
        Some("all") => Ok(env),
        Some(list) => {
            let wanted: Vec<&str> = list.split(',').map(str::trim).filter(|n| !n.is_empty()).collect();
            let known = p.names(&env);
            let bad: Vec<&str> = wanted.iter().copied().filter(|n| !known.contains(n)).collect();
            if !bad.is_empty() {
                return ConfErr::fail(format!(
                    "--env names {}, which are not env-role actions (declared env actions: {})",
                    bad.join(", "), if known.is_empty() { "-".into() } else { known.join(", ") }
                ));
            }
            Ok(env.into_iter().filter(|&i| wanted.contains(&p.inputs[i].name.as_str())).collect())
        }
    }
}

/// What the replay part says when it is judged.
struct Outcome {
    status: &'static str,
    reason: Option<&'static str>,
    detail: String,
    matches: &'static str,
    top: (&'static str, u8),
}

fn outcome(replay: &Replay, labels: [&str; 2]) -> Result<Outcome, ConfErr> {
    if let Some(m) = &replay.invalid {
        let top = ("INVALID_TRACE", 5);
        return Ok(Outcome { status: "INVALID_TRACE", reason: Some(m.reason), detail: m.detail.clone(), matches: "", top });
    }
    let at = |m: &Misfit| format!("{} at step {}", m.reason, m.step.unwrap_or(0));
    let fits = |status, k: usize, other: &Misfit| {
        let name = ["left", "right"];
        let detail = format!(
            "measured replay matches {} ({}) and diverges from {} ({}) at step {} ({})",
            labels[k], name[k], labels[1 - k], name[1 - k], other.step.unwrap_or(0), other.reason
        );
        Outcome { status, reason: None, detail, matches: name[k], top: ("DISTINGUISHED", 0) }
    };
    match &replay.exact {
        [None, Some(r)] => Ok(fits("MATCHES_LEFT", 0, r)),
        [Some(l), None] => Ok(fits("MATCHES_RIGHT", 1, l)),
        [Some(l), Some(r)] => {
            let own = ["IMPLEMENTATION_ERROR", "REJECTED_STATE_CHANGED"].contains(&l.reason);
            Ok(Outcome {
                status: "MISMATCH_BOTH",
                reason: Some(if own { l.reason } else { "RESPONSE_MISMATCH" }),
                detail: format!("measured replay disagreed with both models (left: {}; right: {})", at(l), at(r)),
                matches: "neither",
                top: ("REPLAY_MISMATCH", 1),
            })
        }
        [None, None] => ConfErr::fail("internal error: measured replay matched both models on a distinguishing sequence (no verdict)"),
    }
}

fn scope(status: &str, f: &Findings, replayed: Option<&str>, limits: Limits) -> String {
    let (horizon, explored) = (limits.depth, f.search.explored);
    let step = f.search.witness.as_ref().map_or(0, |w| w.stages.len() - 1);
    match (status, replayed) {
        ("DISTINGUISHED", None) => format!(
            "shortest observational difference between the two deterministic models at step {step} (horizon <= {horizon}, \
             {explored} product state(s) explored); implementation not replayed"
        ),
        ("DISTINGUISHED", Some(r)) => format!(
            "shortest model difference at step {step} replayed via {} ({r}); dynamic single-sequence replay, not a proof of \
             implementation equivalence", drive::PROTOCOL
        ),
        ("REPLAY_MISMATCH", _) => format!(
            "shortest model difference at step {step} replayed via {}, but measured implementation disagreed with both \
             models (dynamic replay, not a proof)", drive::PROTOCOL
        ),
        ("INVALID_TRACE", _) => "not a proof: implementation response failed obs.toml projection during replay".into(),
        _ if f.reason.is_some_and(|r| r.ends_with("_ONLY_MUTATION")) => format!(
            "not a proof of equivalence: selected meta mutation ({}) leaves the finite transition relation unchanged",
            f.reason.unwrap_or("")
        ),
        _ => format!(
            "no observational difference found within horizon <= {horizon} ({explored} product state(s) explored, \
             stopped_by={}); does NOT establish full indistinguishability or implementation equivalence", f.search.stopped_by
        ),
    }
}

fn contract(left: &Side) -> Json {
    let m = &left.m;
    let vars = |hidden: bool| strings((0..m.names.vars.len()).filter(|v| m.hidden.contains(v) == hidden).map(|v| m.names.vars[v].clone()));
    obj(vec![
        ("projection_direction", text("implementation_json_to_abstract_state (no inverse mapping)")),
        ("observed_variables", vars(false)),
        ("hidden_variables", vars(true)),
        ("ghost_variables", strings(left.obs.ghost_names())),
        ("rank", Json::Bool(left.obs.rank.is_some())),
        ("matching_rule", text(
            "compare projected implementation observations over observed_variables (and step outcome `applied`/`rejected`) \
             against each deterministic model's restriction to observed_variables",
        )),
        ("outcome_contract", obj(vec![
            ("model_and_exact_replay", text(
                "deterministic step is `applied` when the action guard holds and yields a unique legal successor, else \
                 `rejected` with state unchanged; matches serial `trace refine` (rejecting while guard holds yields \
                 REJECTION_GUARD_TRUE)",
            )),
            ("conformance_semantics", text(
                "#29 conformance allows per-step `rejected` with unchanged abstract state even when the spec guard holds, and \
                 checks existential enabledness across the run (NEVER_APPLIED)",
            )),
        ])),
        ("audit_findings", Json::Array(left.obs.audit(&m.names).into_iter().map(|(code, severity, detail)| {
            obj(vec![("code", text(code)), ("severity", text(severity)), ("detail", text(detail))])
        }).collect())),
    ])
}

pub fn contrast(sides: &mut [Side; 2], cx: &Contrast<'_>) -> Result<Compared, ConfErr> {
    let pairing = Pairing::new(&sides[0], &sides[1])?;
    let p = &pairing;
    let unchanged = cx.mutant.filter(|m| m.unchanged());
    let mut subject = match (cx.argv, unchanged) {
        (Some(argv), None) => Some(Subject::start(argv, cx.timeout, &sides[0].m)?),
        _ => None,
    };
    let env = match &subject {
        Some(s) => (0..p.inputs.len()).filter(|&i| s.env.contains(&p.inputs[i].at[0])).collect(),
        None => allowed(p, cx.env)?,
    };
    let (undriven, driven): (Vec<usize>, Vec<usize>) =
        (0..p.inputs.len()).partition(|i| p.inputs[*i].role == "env" && !env.contains(i));
    let found = match unchanged {
        Some(m) => Findings::unchanged(m),
        None => Findings::new(sides, p, &driven, &undriven, cx.limits)?,
    };
    let replay = match (&mut subject, &found.search.witness) {
        (Some(s), Some(w)) => Some(s.replay(sides, p, w, cx.check_init)?),
        _ => None,
    };
    let exit = subject.as_mut().map(|s| s.end(replay.as_ref().is_some_and(|r| r.invalid.is_some()))).transpose()?.flatten();
    let labels = [sides[0].label.clone(), sides[1].label.clone()];
    let judged = replay.as_ref().map(|r| outcome(r, [&labels[0], &labels[1]])).transpose()?;
    let hidden_reason = found.reason.unwrap_or("NO_CMD");
    let (status, code) = judged.as_ref().map_or((found.status, if found.search.witness.is_some() { 0 } else { 3 }), |o| o.top);
    let (r_status, r_reason, r_detail) = match (&judged, &subject, unchanged) {
        (Some(o), ..) => (o.status, o.reason, o.detail.clone()),
        (_, _, Some(_)) => ("UNPLAYED", found.reason, "implementation not replayed: selected mutation leaves transitions unchanged".into()),
        (_, Some(_), _) => ("UNPLAYED", found.reason, format!("implementation not replayed: {}", found.detail)),
        _ if found.search.witness.is_some() => ("UNPLAYED", Some("NO_CMD"), "no --cmd provided; implementation not replayed".into()),
        _ => ("UNPLAYED", found.reason, format!("no --cmd provided and no distinguishing sequence found ({hidden_reason})")),
    };
    let undriven_names = p.names(&undriven);
    let planned = found.search.witness.as_ref().map_or(0, |w| w.stages.len() - 1);
    let handshake = subject.as_ref().map(|s| obj(vec![("env", strings(p.names(&env))), ("parallel", Json::Bool(s.parallel))]));
    let judged_only = judged.as_ref().filter(|o| !o.matches.is_empty());
    let replay_json = obj(vec![
        ("status", text(r_status)),
        ("reason_code", maybe(r_reason, text)),
        ("detail", text(r_detail.clone())),
        ("command", maybe(cx.argv, |a| strings(a.iter().cloned()))),
        ("protocol", maybe(cx.argv, |_| text(drive::PROTOCOL))),
        ("handshake", handshake.unwrap_or(Json::Null)),
        ("undriven_env", strings(undriven_names.clone())),
        ("implementation_exit_code", maybe(exit, |c| Json::Int(c.into()))),
        ("measured", maybe(replay.as_ref(), |r| measured(r, p, planned))),
        ("evaluation", maybe(replay.as_ref().zip(judged_only), |(r, o)| evaluation(r, o.matches))),
    ]);

    let contract = contract(&sides[0]);
    let scope = scope(status, &found, judged.as_ref().map(|o| o.status), cx.limits);
    let hidden: Vec<String> = sides[0].m.hidden.iter().map(|&v| sides[0].m.names.vars[v].clone()).collect();
    let mut unmodeled = "executions beyond the search horizon or state budget; properties (forbid/invariant/liveness) and fairness \
                         unless checked separately; implementation behavior outside the replayed input sequence and obs.toml \
                         projection".to_owned();
    if !hidden.is_empty() {
        unmodeled += &format!("; hidden variables ({})", hidden.join(", "));
    }
    if !undriven.is_empty() {
        unmodeled += &format!("; undriven env actions ({})", undriven_names.join(", "));
    }
    let evidence = if cx.domain.is_some() {
        "1-step DRAT translation validation (transitions included) on both declarative models; explicit product-automaton BFS \
         with no equivalence certificate"
    } else {
        "explicit product-automaton BFS on both .xry models with no equivalence certificate"
    };
    let mut fields = vec![
        ("schema", text(SCHEMA)),
        ("status", text(status)),
        ("exit_code", Json::Int(code.into())),
        ("mode", text(if cx.mutant.is_some() { "mutant" } else { "compare" })),
        ("left_spec", text(labels[0].clone())),
        ("right_spec", text(labels[1].clone())),
        ("spec_domain", maybe(cx.domain, |d| text(d.0))),
        ("mutant", maybe(cx.mutant, |m| Json::Object(m.fields(false)))),
        ("roles", Json::Object(p.inputs.iter().map(|i| (i.name.clone(), text(i.role.clone()))).collect())),
        ("drivable_actions", strings(p.names(&driven))),
        ("undriven_env", strings(undriven_names.clone())),
        ("obs_contract", contract),
        ("evidence", text(evidence)),
        ("model", found.json(sides, p, cx.limits, unchanged.is_some())),
        ("replay", replay_json),
        ("scope", text(scope.clone())),
        ("unmodeled", text(unmodeled.clone())),
    ];
    if let Some((_, mapping, obligations)) = cx.domain {
        let mut sorted = mapping.to_vec();
        sorted.sort();
        fields.push(("action_name_mapping", Json::Object(sorted.into_iter().map(|(a, b)| (a, text(b))).collect())));
        let tv = |n| obj(vec![("status", text("PASS")), ("obligations", int(n)), ("transitions_included", Json::Bool(true))]);
        fields.push(("translation_validation", obj(vec![("left", tv(obligations[0])), ("right", tv(obligations[1]))])));
    }

    // The text form.
    let coded = |s: &str, reason: Option<&str>| reason.map_or(s.to_owned(), |r| format!("{s} ({r})"));
    let list = |xs: &[&str]| if xs.is_empty() { "-".to_owned() } else { xs.join(",") };
    let mut lines = vec![
        format!("Result: {status}"),
        format!("Model: {} -- {}", coded(found.status, found.reason), printable(&found.detail)),
    ];
    if let Some(m) = cx.mutant {
        lines.push(format!("Mutant: {} ({}, transitions_unchanged={}) @ {}", m.id, m.class(), m.unchanged(), printable(&m.place())));
    }
    if let Some((name, _, [l, r])) = cx.domain {
        lines.push(format!("Domain: {} (1-step DRAT TV: PASS, left={l} / right={r} obligations, transitions included)", printable(name)));
    }
    let observed: Vec<&str> = (0..sides[0].m.names.vars.len()).filter(|v| !sides[0].m.hidden.contains(v))
        .map(|v| sides[0].m.names.vars[v].as_str()).collect();
    let hidden: Vec<&str> = hidden.iter().map(String::as_str).collect();
    lines.push(format!("Observation: observed={}, hidden={}, undriven_env={}", list(&observed), list(&hidden), list(&undriven_names)));
    lines.push(format!(
        "Search: horizon={}, explored_product_states={}, stopped_by={}, exhaustive_within_horizon={}",
        cx.limits.depth, found.search.explored, found.search.stopped_by, found.search.stopped_by != "state_budget"
    ));
    if let Some(w) = &found.search.witness {
        lines.push(format!("Input sequence: {}", inline(&strings(p.names(&w.inputs())))));
        for (t, s) in w.stages.iter().enumerate() {
            let head = if t == 0 { "reset".into() } else { printable(&p.inputs[s.input].name) };
            let side = |k: usize| {
                let state = inline(&sides[k].m.state_json(&s.states[k], true));
                if t == 0 { state } else { format!("{} {state}", verdict(s.applied[k])) }
            };
            let mark = if t == planned { "  <-- DIFFERS" } else { "" };
            lines.push(format!("  step {t} ({head}): left={} | right={}{mark}", side(0), side(1)));
        }
    }
    let details = |key: &str, title: &str| -> Vec<String> {
        let rows = fields.iter().find(|f| f.0 == "model").and_then(|f| f.1.get(key)).and_then(Json::as_array).unwrap_or(&[]);
        rows.iter().filter_map(|c| c.get("detail")?.as_str()).map(|d| format!("{title}: {}", printable(d))).collect()
    };
    lines.extend(details("suggested_observations", "Suggested observation"));
    lines.extend(details("suggested_env_actions", "Suggested env action"));
    lines.push(format!("Replay: {} -- {}", coded(r_status, r_reason), printable(&r_detail)));
    for (t, a) in replay.iter().flat_map(|r| r.answers.iter().enumerate()) {
        let state = inline(a.observed.as_ref().unwrap_or(&Json::Null));
        lines.push(match a.input {
            None => format!("  measured step 0 (reset): {state}"),
            Some(i) => format!("  measured step {t} ({}): {} {state}", printable(&p.inputs[i].name), a.answer.0),
        });
    }
    if let (Some(r), Some(o)) = (&replay, judged_only) {
        let exact = |k: usize| r.exact[k].as_ref().map_or("match", |m| m.reason);
        lines.push(format!("Exact observation: matches={} (left={}; right={})", o.matches, exact(0), exact(1)));
        let semantic = |k: usize| r.semantic[k].as_ref().map_or("CONFORMS".into(), |m| coded(m.status, Some(m.reason)));
        lines.push(format!("Conformance semantics: left={}; right={}", semantic(0), semantic(1)));
    }
    lines.push(format!("Evidence: {evidence}"));
    Ok(Compared {
        text: lined(&lines, &scope, &unmodeled),
        json: obj(fields),
        code,
        trace: replay.as_ref().map(|r| trace(r, p)),
    })
}

impl Pairing {
    pub fn names(&self, inputs: &[usize]) -> Vec<&str> {
        inputs.iter().map(|&i| self.inputs[i].name.as_str()).collect()
    }
}
