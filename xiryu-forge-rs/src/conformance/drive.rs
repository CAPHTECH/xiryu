//! Drive the implementation and check every answer.
use std::collections::{BTreeMap, HashSet};

use super::child::Child;
use super::continuation_impl::decide;
use super::continuation_spec::Mode;
use super::judge::{projected, remark, violated, violation, Belief, Judge, MAX_SAMPLE};
use super::model::{Model, State};
use super::obs::{Ghosts, Image, Obs};
use super::plan::{observe, Case, CaseResult, Plan, Purpose, MAX_DEPTH, MAX_EPISODES};
use super::random::Random;
use super::report::Report;
use super::search::{random_action, random_pair, Search, Strategy, Unit};
use super::{plain, ConfErr, Halt, R};
use crate::json::Json;
use crate::trace_json::{jrepr, PyVal};

pub const PROTOCOL: &str = "xiryu-stdio/v1";

#[derive(Clone, Debug)]
pub struct Settings {
    pub episodes: usize,
    pub depth: usize,
    /// None for a fixed plan.
    pub seed: Option<i64>,
    pub timeout: f64,
    pub check_init: bool,
    pub require_action_coverage: bool,
    pub require_enabled: bool,
    /// How often to fire two actions at once, if the implementation can.
    pub parallel_rate: f64,
    pub check_properties: bool,
    /// Generate the plan while driving.
    pub pbt: Option<Strategy>,
    /// Gaps of unit tests to prefer in a guided run.
    pub unit: Option<Unit>,
}

impl Settings {
    /// The settings of a plain `--plan` run.
    pub fn planned(timeout: f64, check_properties: bool) -> Settings {
        Settings {
            episodes: 1,
            depth: 1,
            seed: None,
            timeout,
            check_init: true,
            require_action_coverage: false,
            require_enabled: false,
            parallel_rate: 0.0,
            check_properties,
            pbt: None,
            unit: None,
        }
    }
}

/// The checked inputs of a run. A fresh `Model` is built per run from `model`.
pub struct Input<'a> {
    pub obs: &'a Obs,
    pub argv: &'a [String],
}

#[derive(Debug)]
pub struct Violation {
    pub status: &'static str,
    pub reason: &'static str,
    pub detail: String,
    pub episode: Option<usize>,
    pub step: Option<usize>,
    pub observed: Option<State>,
    pub belief: Option<Vec<State>>,
    pub log: Vec<LogItem>,
}

impl Violation {
    pub fn sample(&self) -> &[State] {
        let b = self.belief.as_deref().unwrap_or(&[]);
        &b[..b.len().min(MAX_SAMPLE)]
    }
}

/// The outcome an implementation reports for an action, and its remark.
pub type Answer = (&'static str, Option<String>);

#[derive(Debug, Clone)]
pub enum Event {
    Reset,
    Step { action: usize, outcome: &'static str, detail: Option<String> },
    /// Two actions fired at once, and the serial order that explains the answers.
    Pair { actions: [usize; 2], answers: Vec<Answer>, order: Option<[usize; 2]> },
}

#[derive(Debug, Clone)]
pub struct LogItem {
    pub event: Event,
    /// The reported JSON; not kept for planned cases, whose plan reproduces it.
    pub state: Option<PyVal>,
}

impl LogItem {
    /// The single action requested.
    pub fn action(&self) -> Option<usize> {
        if let Event::Step { action, .. } = self.event { Some(action) } else { None }
    }
    pub fn applied(&self) -> bool {
        matches!(self.event, Event::Step { outcome: "applied", .. })
    }
}

#[derive(Default)]
pub struct Episode {
    pub belief: Belief,
    raw: Option<PyVal>,
    ghosts: Ghosts,
    pub log: Vec<LogItem>,
    pub deadlock_probed: bool,
}

pub fn check_keys(v: &PyVal, allowed: &[&str], required: &[&str], what: &str) -> Result<(), ConfErr> {
    let PyVal::Dict(ps) = v else {
        return ConfErr::fail(format!("implementation answer to {what}: each result must be an object"));
    };
    let mut extra: Vec<&str> = ps.iter().map(|p| p.0.as_str()).filter(|k| !allowed.contains(k)).collect();
    if !extra.is_empty() {
        extra.sort_unstable();
        return ConfErr::fail(format!("implementation answer to {what}: unknown key(s) {}", extra.join(", ")));
    }
    let missing: Vec<&str> = required.iter().copied().filter(|k| v.get(k).is_none()).collect();
    if !missing.is_empty() {
        return ConfErr::fail(format!("implementation answer to {what}: missing key(s) {}", missing.join(", ")));
    }
    Ok(())
}

pub fn outcome(v: &PyVal, what: &str) -> Result<Answer, ConfErr> {
    let given = match v.get("outcome") {
        Some(PyVal::Str(s)) => ["applied", "rejected", "error"].into_iter().find(|o| o == s),
        _ => None,
    };
    let Some(given) = given else {
        return ConfErr::fail(format!("implementation answer to {what}: `outcome` must be one of applied, rejected, error"));
    };
    match v.get("detail") {
        None | Some(PyVal::Null) => Ok((given, None)),
        Some(PyVal::Str(s)) => Ok((given, Some(plain(s)))),
        Some(_) => ConfErr::fail(format!("implementation answer to {what}: `detail` must be a string")),
    }
}

pub fn state_of(v: PyVal) -> Option<PyVal> {
    v.get("state").cloned()
}

fn message(op: &str, rest: Vec<(String, Json)>) -> Json {
    Json::Object([vec![("op".to_owned(), Json::Str(op.to_owned()))], rest].concat())
}

fn shown(m: &Model, act: usize) -> Json {
    Json::Str(m.names.actions[act].clone())
}

/// Tell the implementation the actions; the env actions it can drive, and whether it can fire two actions at once.
pub fn handshake(child: &mut Child, m: &Model) -> Result<(Vec<usize>, bool), ConfErr> {
    let actions = (0..m.len()).map(|a| {
        Json::Object(vec![("name".into(), shown(m, a)), ("role".into(), Json::Str(m.roles[a].clone()))])
    });
    let msg = message("handshake", vec![
        ("protocol".into(), Json::Str(PROTOCOL.into())),
        ("actions".into(), Json::Array(actions.collect())),
    ]);
    let r = child.request(&msg, "handshake")?;
    check_keys(&r, &["protocol", "env", "parallel"], &["protocol"], "handshake")?;
    match r.get("protocol") {
        Some(PyVal::Str(p)) if p == PROTOCOL => {}
        Some(PyVal::Str(p)) => return ConfErr::fail(format!("implementation speaks protocol {}, expected '{PROTOCOL}'", jrepr(p))),
        _ => return ConfErr::fail(format!("implementation speaks an unnamed protocol, expected '{PROTOCOL}'")),
    }
    let names: Option<Vec<&str>> = match r.get("env") {
        None => Some(vec![]),
        Some(PyVal::List(xs)) => xs.iter().map(|x| if let PyVal::Str(s) = x { Some(s.as_str()) } else { None }).collect(),
        Some(_) => None,
    };
    let Some(names) = names else {
        return ConfErr::fail("implementation answer to handshake: `env` must be a list of action names");
    };
    let resolve = |n: &str| (0..m.len()).find(|&a| m.names.actions[a] == n && m.roles[a] == "env");
    let bad: Vec<&str> = names.iter().copied().filter(|n| resolve(n).is_none()).collect();
    if !bad.is_empty() {
        return ConfErr::fail(format!(
            "implementation answer to handshake: `env` names {}, which are not env-role spec actions", bad.join(", ")
        ));
    }
    let mut env: Vec<usize> = names.into_iter().filter_map(resolve).collect();
    env.sort_unstable();
    env.dedup();
    match r.get("parallel") {
        None => Ok((env, false)),
        Some(PyVal::Bool(b)) => Ok((env, *b)),
        Some(_) => ConfErr::fail("implementation answer to handshake: `parallel` must be a boolean"),
    }
}

/// Reset the implementation; the state it reports.
pub fn request_reset(child: &mut Child, what: &str) -> Result<PyVal, ConfErr> {
    let r = child.request(&message("reset", vec![]), what)?;
    check_keys(&r, &["state"], &["state"], "reset")?;
    Ok(state_of(r).unwrap_or(PyVal::Null))
}

/// Request one action: its outcome, the remark and the state reported with it.
pub fn request_step(child: &mut Child, m: &Model, act: usize, what: &str) -> Result<(Answer, Option<PyVal>), ConfErr> {
    let r = child.request(&message("step", vec![("action".into(), shown(m, act))]), what)?;
    let answer = outcome(&r, what)?;
    let required: &[&str] = if answer.0 == "error" { &[] } else { &["state"] };
    check_keys(&r, &["outcome", "state", "detail"], required, what)?;
    Ok((answer, state_of(r)))
}

/// Without a violation the verdict would be positive, so an unclean end must not be ignored.
pub fn clean_exit(child: &mut Child, code: Option<i32>, timeout: f64) -> Result<(), ConfErr> {
    let Some(code) = code else {
        return ConfErr::fail(format!("implementation did not exit within {timeout}s after stdin was closed (killed; no verdict)"));
    };
    if let Some(t) = &child.trailing {
        return ConfErr::fail(format!("implementation wrote {t} to stdout after its last answer (no verdict)"));
    }
    if code != 0 {
        let tail = child.stderr_tail();
        return ConfErr::fail(format!("implementation exited with code {code} (no verdict){tail}"));
    }
    Ok(())
}

struct Driver<'a> {
    judge: Judge<'a>,
    child: Child,
    keep_states: bool,
    steps: usize,
    firings: usize,
}

impl Driver<'_> {
    fn observe(&self, ep: &Episode, raw: &PyVal, at: &str) -> R<Image> {
        let prev = ep.raw.as_ref().map(|r| (r, &ep.ghosts));
        projected(self.judge.obs.project(raw, prev, &self.judge.m.names, at), at)
    }

    /// The next answer is read against this one.
    fn keep(ep: &mut Episode, raw: PyVal, image: Image) {
        (ep.raw, ep.ghosts) = (Some(raw), image.ghosts);
    }

    fn record(&self, ep: &mut Episode, event: Event, state: Option<&PyVal>) {
        ep.log.push(LogItem { event, state: state.filter(|_| self.keep_states).cloned() });
    }

    fn reset(&mut self, ep: &mut Episode, e: usize) -> R<()> {
        let raw = request_reset(&mut self.child, &format!("reset (episode {e})"))?;
        let at = format!("episode {e} reset");
        self.record(ep, Event::Reset, Some(&raw));
        let image = self.observe(ep, &raw, &at)?;
        self.judge.reset(&mut ep.belief, &image, &at)?;
        Self::keep(ep, raw, image);
        Ok(())
    }

    /// Request one action; true if the spec could fire it in every state it may have been in.
    fn step(&mut self, ep: &mut Episode, e: usize, t: usize, act: usize, require_enabled: bool) -> R<bool> {
        let name = self.judge.m.names.actions[act].clone();
        let certain = self.judge.request(&ep.belief, act)?;
        let ((out, detail), raw) =
            request_step(&mut self.child, self.judge.m, act, &format!("step `{name}` (episode {e}, step {t})"))?;
        self.steps += 1;
        self.record(ep, Event::Step { action: act, outcome: out, detail: detail.clone() }, raw.as_ref());
        let at = format!("episode {e} step {t} (`{name}` {out})");
        let (Some(raw), false) = (raw, out == "error") else {
            return Judge::error(&ep.belief, detail.as_deref(), &at);
        };
        let image = self.observe(ep, &raw, &at)?;
        self.judge.answer(&mut ep.belief, act, out == "applied", require_enabled && certain, &image, &at)?;
        Self::keep(ep, raw, image);
        Ok(certain)
    }

    /// Fire two actions at once: one of their serial orders must explain the outcomes and the final state.
    fn pair(&mut self, ep: &mut Episode, e: usize, t: usize, acts: [usize; 2]) -> R<()> {
        let names = acts.map(|a| self.judge.m.names.actions[a].clone());
        let what = format!("parallel {} (episode {e}, step {t})", names.join(" || "));
        for (a, other) in [(acts[0], acts[1]), (acts[1], acts[0])] {
            self.judge.stats[a].attempted += 1;
            // A try counts as enabled only if the spec could still fire the action after the other one:
            // losing a race the spec allows is no refusal.
            let mut states = ep.belief.states.clone();
            for s in &ep.belief.states {
                states.extend(self.judge.m.successors(other, s)?);
            }
            let mut certain = true;
            for s in &states {
                certain = certain && self.judge.m.can_fire(a, s)?;
            }
            self.judge.stats[a].attempted_enabled += usize::from(certain);
        }
        let shown = Json::Array(acts.iter().map(|&a| shown(self.judge.m, a)).collect());
        let r = self.child.request(&message("parallel", vec![("actions".into(), shown)]), &what)?;
        let results = match r.get("results") {
            Some(PyVal::List(xs)) if xs.len() == acts.len() => xs,
            _ => {
                let m = format!("implementation answer to {what}: `results` must be a list of {} objects", acts.len());
                return Err(ConfErr::Msg(m).into());
            }
        };
        let mut answers: Vec<Answer> = vec![];
        for x in results {
            check_keys(x, &["outcome", "detail"], &["outcome"], &what)?;
            answers.push(outcome(x, &what)?);
        }
        let failed = answers.iter().position(|a| a.0 == "error");
        let required: &[&str] = if failed.is_some() { &[] } else { &["state"] };
        check_keys(&r, &["results", "state"], required, &what)?;
        self.firings += 1;
        let raw = state_of(r);
        self.record(ep, Event::Pair { actions: acts, answers: answers.clone(), order: None }, raw.as_ref());
        let each: Vec<String> = names.iter().zip(&answers).map(|(n, a)| format!("`{n}` {}", a.0)).collect();
        let at = format!("episode {e} step {t} ({})", each.join(" || "));
        if let Some(i) = failed {
            let note = remark(answers[i].1.as_deref());
            let detail = format!("{at}: the implementation reported an error for `{}`{note}", names[i]);
            return violated("IMPLEMENTATION_ERROR", detail, None, Some(&ep.belief.states));
        }
        let Some(raw) = raw else { return Ok(()) };
        let image = self.observe(ep, &raw, &at)?;
        let candidates: HashSet<State> = self.judge.candidates(&ep.belief, &image, &at)?.into_iter().collect();
        let (mut reached, mut known, mut order) = (vec![], HashSet::new(), None);
        for turns in [[0, 1], [1, 0]] {
            let mut states = ep.belief.states.clone();
            for i in turns.into_iter().filter(|&i| answers[i].0 == "applied") {
                let (mut next, mut have) = (vec![], HashSet::new());
                for s in &states {
                    next.extend(self.judge.m.successors(acts[i], s)?.into_iter().filter(|c| have.insert(c.clone())));
                }
                states = next;
            }
            states.retain(|s| candidates.contains(s));
            if !states.is_empty() {
                order = order.or(Some(turns.map(|i| acts[i])));
            }
            reached.extend(states.into_iter().filter(|s| known.insert(s.clone())));
        }
        for (&a, answer) in acts.iter().zip(&answers) {
            let s = &mut self.judge.stats[a];
            *(if answer.0 == "applied" { &mut s.applied } else { &mut s.rejected }) += 1;
        }
        if reached.is_empty() {
            let detail = format!("{at}: no serial order of the fired actions explains the outcomes and the final state");
            return violated("NON_LINEARIZABLE", detail, Some(&image.state), Some(&ep.belief.states));
        }
        ep.belief = Belief { states: reached, rank: image.rank };
        Self::keep(ep, raw, image);
        if let Some(LogItem { event: Event::Pair { order: o, .. }, .. }) = ep.log.last_mut() {
            *o = order;
        }
        Ok(())
    }
}

/// Where the requests of a case come from.
enum Requests<'a> {
    Fixed,
    Generated { search: &'a mut Search, rng: &'a mut Random, depth: usize },
}

type Probes = BTreeMap<usize, Vec<usize>>;

struct Cases {
    cases: Vec<Case>,
    results: Vec<CaseResult>,
    /// Per action, the cases that tried it while it was certainly enabled.
    probes: Probes,
    undriven: Vec<usize>,
    check_properties: bool,
}

impl Cases {
    fn run(&mut self, d: &mut Driver<'_>, ep: &mut Episode, e: usize, mut requests: Requests<'_>) -> R<()> {
        let Case { id, purpose, before, .. } = self.cases[e].clone();
        let planned = self.cases[e].steps.len();
        self.results[e].status = "RUNNING";
        d.reset(ep, e)?;
        self.note(d, ep, e, &id)?;
        let mut pos = 0;
        loop {
            let act = match &mut requests {
                Requests::Fixed => self.cases[e].steps.get(pos).copied(),
                Requests::Generated { depth, .. } if pos == *depth => None,
                Requests::Generated { search, rng, .. } => {
                    let next = search.next(d.judge.m, ep, rng, |a| d.judge.stats[a].applied > 0);
                    self.cases[e].steps.extend(next);
                    self.results[e].planned += usize::from(next.is_some());
                    next
                }
            };
            let Some(act) = act else { break };
            pos += 1;
            let name = &d.judge.m.names.actions[act];
            if self.undriven.contains(&act) {
                return violation("INCOMPLETE", "UNDRIVEN_ENV", format!("cannot drive {name}"), None, None);
            }
            let target = purpose.targeted() && pos == planned;
            if let (true, Some(before)) = (target, &before) {
                if !ep.belief.states.contains(before) {
                    return violation("INCOMPLETE", "PATH_NOT_REACHED", "target pre-state was not reached".into(), None, None);
                }
                if ep.belief.states.len() != 1 {
                    return violation("INCOMPLETE", "CONDITION_UNCERTAIN", "target pre-state is not fully observed".into(), None, None);
                }
            }
            let strict = matches!(purpose, Purpose::RequiredPath | Purpose::StrictProbe) || (target && purpose == Purpose::MustEnable);
            let probe = matches!(purpose, Purpose::Probe | Purpose::StrictProbe) || (target && purpose == Purpose::Boundary);
            let certain = d.step(ep, e, pos, act, strict)?;
            if probe && certain {
                let seen = self.probes.entry(act).or_default();
                if seen.last() != Some(&e) {
                    seen.push(e);
                }
            }
            self.note(d, ep, e, &id)?;
            if let Some(r) = self.results[e].rows.last_mut() {
                r.certainly_enabled = Some(certain);
            }
            if !probe && !ep.log.last().is_some_and(LogItem::applied) {
                let detail = format!("{} was not applied", d.judge.m.names.actions[act]);
                return violation("INCOMPLETE", "PATH_NOT_REACHED", detail, None, None);
            }
        }
        self.results[e].status = "PASS";
        Ok(())
    }

    fn note(&mut self, d: &Driver<'_>, ep: &Episode, e: usize, id: &str) -> R<()> {
        let last = ep.log.last().and_then(|l| Some((l.action()?, l.applied())));
        let Some(reason) = observe(d.judge.m, &ep.belief.states, last, &mut self.results[e], self.check_properties) else { return Ok(()) };
        let status = if reason == "PROPERTY_UNCERTAIN" { "INCOMPLETE" } else { "CONFORMANCE_VIOLATED" };
        let forbids = self.results[e].rows.last().map_or(String::new(), |r| {
            r.forbids.iter().map(|f| crate::py_text::py_repr(f)).collect::<Vec<_>>().join(", ")
        });
        violation(status, reason, format!("case {id}: [{forbids}]"), None, Some(&ep.belief.states))
    }
}

/// Drive the implementation; an error has no verdict.
pub fn drive(m: &mut Model, input: &Input<'_>, plan: Option<&Plan>, set: Settings) -> Result<Report, ConfErr> {
    drive_with_policy(m, input, plan, set, false)
}

pub(crate) fn drive_with_policy(
    m: &mut Model, input: &Input<'_>, plan: Option<&Plan>, mut set: Settings, continue_on_violation: bool,
) -> Result<Report, ConfErr> {
    if input.argv.is_empty() {
        return ConfErr::fail("--cmd is empty");
    }
    if !(1..=MAX_EPISODES).contains(&set.episodes) {
        return ConfErr::fail(format!("--episodes must be in 1..{MAX_EPISODES}"));
    }
    if !(1..=MAX_DEPTH).contains(&set.depth) {
        return ConfErr::fail(format!("--depth must be in 1..{MAX_DEPTH}"));
    }
    if !(set.timeout > 0.0 && set.timeout <= 3600.0) {
        return ConfErr::fail("--timeout must be in (0, 3600] seconds");
    }
    if !(0.0..=1.0).contains(&set.parallel_rate) {
        return ConfErr::fail("--parallel-rate must be in [0, 1]");
    }
    if m.len() == 0 {
        return ConfErr::fail("conformance needs a spec with `action` declarations (the driver fires actions)");
    }
    let mut planned = plan.map(|p| p.cases.clone()).or_else(|| set.pbt.map(|_| vec![])).map(|cases| Cases {
        results: cases.iter().map(|c| CaseResult::new(c.steps.len())).collect(),
        cases,
        probes: Probes::new(),
        undriven: vec![],
        check_properties: set.check_properties,
    });
    if let Some(p) = plan {
        set.episodes = p.cases.len();
        set.depth = p.cases.iter().map(|c| c.steps.len()).max().unwrap_or(0);
        set.seed = None;
    }
    let seed = set.seed.unwrap_or(0);
    m.renew();
    let mut rng = Random::new(seed);
    let child = Child::start(input.argv, set.timeout)?;
    let mut d = Driver { judge: Judge::new(m, input.obs, set.check_init), child, keep_states: planned.is_none(), steps: 0, firings: 0 };
    let (env, parallel) = handshake(&mut d.child, d.judge.m)?;
    let undriven: Vec<usize> = (0..d.judge.m.len()).filter(|a| d.judge.m.roles[*a] == "env" && !env.contains(a)).collect();
    let drivable: Vec<usize> = (0..d.judge.m.len()).filter(|a| !undriven.contains(a)).collect();
    if drivable.is_empty() && plan.is_none() {
        return ConfErr::fail("nothing to drive: every spec action is an env action the implementation did not declare (no verdict)");
    }
    if let Some(Strategy::Mutation(a)) = set.pbt {
        if !drivable.contains(&a) {
            return ConfErr::fail("--mutation-action must be a drivable public action");
        }
    }
    let mut search = set.pbt.map(|s| Search::new(d.judge.m, &drivable, s, set.unit.as_ref())).transpose()?;
    let mut pairs = if parallel && planned.is_none() { d.judge.m.pairs(&drivable)? } else { vec![] };
    if let Some(c) = &mut planned {
        c.undriven.clone_from(&undriven);
    }

    let mut found: Option<Violation> = None;
    let mode = if set.pbt.is_some() { Mode::Pbt } else if continue_on_violation { Mode::Continue } else { Mode::Default };
    let mut stopped = false;
    let mut episodes = 0;
    for e in 0..set.episodes {
        let mut ep = Episode::default();
        let mut t = 0;
        episodes += 1;
        let result = match &mut planned {
            Some(c) => {
                let requests = match &mut search {
                    Some(search) => {
                        c.cases.push(Case { id: format!("pbt/{seed}/{e}"), purpose: Purpose::StrictProbe, before: None, steps: vec![] });
                        c.results.push(CaseResult::new(0));
                        Requests::Generated { search, rng: &mut rng, depth: set.depth }
                    }
                    None => Requests::Fixed,
                };
                c.run(&mut d, &mut ep, e, requests)
            }
            None => (|| {
                d.reset(&mut ep, e)?;
                for i in 1..=set.depth {
                    if let Some(acts) = random_pair(&mut rng, d.judge.m, &ep, &mut pairs, set.parallel_rate) {
                        t = i;
                        d.pair(&mut ep, e, i, acts)?;
                        continue;
                    }
                    let next = random_action(&mut rng, d.judge.m, &drivable, &mut ep, |a| d.judge.stats[a].applied > 0);
                    let Some(act) = next else { break };
                    t = i;
                    d.step(&mut ep, e, i, act, set.require_enabled)?;
                }
                Ok(())
            })(),
        };
        match result {
            Ok(()) => {}
            Err(Halt::Error(err)) => return Err(err),
            Err(Halt::Violation(mut v)) => {
                if let Some(c) = &mut planned {
                    t = ep.log.len().saturating_sub(1);
                    c.results[e].status = v.status;
                    c.results[e].reason = Some(v.reason);
                    if continue_on_violation && v.status != "INCOMPLETE" {
                        c.results[e].failure = Some((t, ep.log.last().and_then(LogItem::action)));
                    }
                }
                let decision = decide(mode, found.as_ref().map(|f| f.status), v.status, v.reason);
                if decision.replace {
                    (v.episode, v.step, v.log) = (Some(e), Some(t), ep.log);
                    found = Some(*v);
                }
                if decision.stop {
                    stopped = true;
                    break;
                }
            }
        }
    }
    let exit_code = d.child.close();
    if planned.is_some() || found.is_none() {
        clean_exit(&mut d.child, exit_code, set.timeout)?;
    }
    let no_violation = found.as_ref().is_none_or(|v| v.status == "INCOMPLETE");
    if no_violation || (continue_on_violation && !stopped) {
        // An unreached witness creates no obligation; a probe that was never applied must still be reported.
        let never: Vec<usize> = match &planned {
            None => d.judge.never_applied(),
            Some(c) if !no_violation => {
                // A continued run can contain an invalid "applied" answer. Only
                // steps accepted by the judge reached the observation rows.
                let applied: HashSet<_> = c.results.iter().flat_map(|r| &r.rows)
                    .filter(|r| r.applied).filter_map(|r| r.action).collect();
                c.probes.keys().copied().filter(|a| !applied.contains(a)).collect()
            }
            Some(c) => c.probes.keys().copied().filter(|&a| d.judge.stats[a].applied == 0).collect(),
        };
        if let Some(c) = &mut planned {
            for e in never.iter().flat_map(|a| &c.probes[a]) {
                if c.results[*e].failure.is_none() {
                    c.results[*e].status = "CONFORMANCE_VIOLATED";
                    c.results[*e].reason = Some("NEVER_APPLIED");
                }
            }
        }
        if no_violation && !never.is_empty() {
            let names: Vec<&str> = never.iter().map(|&a| d.judge.m.names.actions[a].as_str()).collect();
            found = Some(Violation {
                status: "CONFORMANCE_VIOLATED",
                reason: "NEVER_APPLIED",
                detail: format!(
                    "action(s) {} were tried while the spec guard held in every belief state but were never applied \
                     (existential enabledness; an implementation that rejects them always does not conform)",
                    names.join(", ")
                ),
                episode: None,
                step: None,
                observed: None,
                belief: None,
                log: vec![],
            });
        }
    }
    let unapplied: Vec<usize> = drivable.iter().copied().filter(|&a| d.judge.stats[a].applied == 0).collect();
    let status = match &found {
        Some(v) => v.status,
        None if set.require_action_coverage && !unapplied.is_empty() => "COVERAGE_INSUFFICIENT",
        None => "CONFORMS",
    };
    let (cases, results) = planned.map_or((None, vec![]), |c| (Some(c.cases), c.results));
    let guidance = search.and_then(|s| s.guidance.map(|g| g.summary(d.judge.m)));
    let plan = cases.map(|cases| match plan {
        Some(p) => p.clone(),
        None => Plan { document: None, sha256: None, check_properties: true, cases },
    });
    Ok(Report {
        status,
        continue_on_violation,
        argv: input.argv.to_vec(),
        settings: set,
        env,
        parallel,
        undriven,
        exit_code,
        episodes,
        steps: d.steps,
        firings: d.firings,
        stats: d.judge.stats,
        unapplied,
        pairs,
        violation: found,
        plan,
        results,
        guidance,
    })
}
