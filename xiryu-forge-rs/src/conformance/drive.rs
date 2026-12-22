//! Drive the implementation and check every answer.
use std::collections::{BTreeMap, HashSet};

use super::child::Child;
use super::model::{Model, State};
use super::obs::{Ghosts, Miss, Obs};
use super::plan::{observe, Case, CaseResult, Plan, Purpose, MAX_DEPTH, MAX_EPISODES};
use super::random::Random;
use super::report::Report;
use super::search::{random_action, random_pair, Search, Strategy};
use super::{plain, short, ConfErr};
use crate::json::Json;
use crate::trace_json::{jrepr, PyVal};

const PROTOCOL: &str = "xiryu-stdio/v1";
const MAX_SAMPLE: usize = 8;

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
type Answer = (&'static str, Option<String>);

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
    pub belief: Vec<State>,
    raw: Option<PyVal>,
    ghosts: Ghosts,
    rank: Option<i64>,
    pub log: Vec<LogItem>,
    pub deadlock_probed: bool,
}

#[derive(Clone, Default)]
pub struct Stats {
    pub attempted: usize,
    pub attempted_enabled: usize,
    pub applied: usize,
    pub rejected: usize,
}

/// A failed check, or an error without a verdict.
enum Halt {
    Violation(Box<Violation>),
    Error(ConfErr),
}
type R<T> = Result<T, Halt>;

impl<E: Into<ConfErr>> From<E> for Halt {
    fn from(e: E) -> Self {
        Halt::Error(e.into())
    }
}

fn violation<T>(status: &'static str, reason: &'static str, detail: String, observed: Option<&State>, belief: Option<&[State]>) -> R<T> {
    Err(Halt::Violation(Box::new(Violation {
        status,
        reason,
        detail,
        episode: None,
        step: None,
        observed: observed.cloned(),
        belief: belief.map(<[State]>::to_vec),
        log: vec![],
    })))
}

/// A verdict against the implementation.
fn violated<T>(reason: &'static str, detail: String, observed: Option<&State>, belief: Option<&[State]>) -> R<T> {
    violation("CONFORMANCE_VIOLATED", reason, detail, observed, belief)
}

fn check_keys(v: &PyVal, allowed: &[&str], required: &[&str], what: &str) -> Result<(), ConfErr> {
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

fn outcome(v: &PyVal, what: &str) -> Result<Answer, ConfErr> {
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

fn state_of(v: PyVal) -> Option<PyVal> {
    v.get("state").cloned()
}

struct Driver<'a> {
    m: &'a mut Model,
    obs: &'a Obs,
    child: Child,
    check_init: bool,
    keep_states: bool,
    steps: usize,
    firings: usize,
    stats: Vec<Stats>,
}

/// One observation: the abstract image, the states it may stand for and what the next one needs.
struct Seen {
    image: State,
    ghosts: Ghosts,
    rank: Option<i64>,
    candidates: Vec<State>,
}

impl Driver<'_> {
    fn message(&self, op: &str, rest: Vec<(String, Json)>) -> Json {
        Json::Object([vec![("op".to_owned(), Json::Str(op.to_owned()))], rest].concat())
    }
    fn shown(&self, act: usize) -> Json {
        Json::Str(self.m.names.actions[act].clone())
    }

    fn handshake(&mut self) -> Result<(Vec<usize>, bool), ConfErr> {
        let actions = (0..self.m.len()).map(|a| {
            Json::Object(vec![("name".into(), self.shown(a)), ("role".into(), Json::Str(self.m.roles[a].clone()))])
        });
        let msg = self.message("handshake", vec![
            ("protocol".into(), Json::Str(PROTOCOL.into())),
            ("actions".into(), Json::Array(actions.collect())),
        ]);
        let r = self.child.request(&msg, "handshake")?;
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
        let resolve = |n: &str| (0..self.m.len()).find(|&a| self.m.names.actions[a] == n && self.m.roles[a] == "env");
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

    fn observe(&mut self, ep: &Episode, raw: &PyVal, at: &str) -> R<Seen> {
        let prev = ep.raw.as_ref().map(|r| (r, &ep.ghosts));
        let seen = match self.obs.project(raw, prev, &self.m.names, at) {
            Ok(i) => i,
            Err(Miss::Step(reason, detail)) => return violation("INVALID_TRACE", reason, format!("{at}: {detail}"), None, None),
            Err(Miss::Error(m)) => return Err(ConfErr::Msg(m).into()),
        };
        if let Some(r) = seen.rank.filter(|r| *r < 0) {
            return violated("RANK_NEGATIVE", format!("{at}: rank = {r} < 0 (RankNonNeg)"), Some(&seen.state), None);
        }
        let candidates = self.m.candidates(&seen.state);
        if candidates.is_empty() {
            let belief = (!ep.belief.is_empty()).then_some(&ep.belief[..]);
            let detail = format!("{at}: no abstract state consistent with the observation satisfies `assume`/`rule`");
            return violated("ASSUME_VIOLATED", detail, Some(&seen.state), belief);
        }
        Ok(Seen { image: seen.state, ghosts: seen.ghosts, rank: seen.rank, candidates })
    }

    fn advance(ep: &mut Episode, raw: PyVal, seen: Seen, belief: Vec<State>) {
        (ep.raw, ep.ghosts, ep.rank, ep.belief) = (Some(raw), seen.ghosts, seen.rank, belief);
    }

    fn record(&self, ep: &mut Episode, event: Event, state: Option<&PyVal>) {
        ep.log.push(LogItem { event, state: state.filter(|_| self.keep_states).cloned() });
    }

    fn reset(&mut self, ep: &mut Episode, e: usize) -> R<()> {
        let r = self.child.request(&self.message("reset", vec![]), &format!("reset (episode {e})"))?;
        check_keys(&r, &["state"], &["state"], "reset")?;
        let Some(raw) = state_of(r) else { return Ok(()) };
        let at = format!("episode {e} reset");
        self.record(ep, Event::Reset, Some(&raw));
        let mut seen = self.observe(ep, &raw, &at)?;
        let mut start = std::mem::take(&mut seen.candidates);
        if self.check_init {
            start.retain(|c| self.m.init_holds(c));
        }
        if start.is_empty() {
            let detail = format!("{at}: no abstract state consistent with the reset state satisfies `init`");
            return violated("INIT_VIOLATED", detail, Some(&seen.image), None);
        }
        Self::advance(ep, raw, seen, start);
        Ok(())
    }

    /// Request one action; true if the spec could fire it in every state it may have been in.
    fn step(&mut self, ep: &mut Episode, e: usize, t: usize, act: usize, require_enabled: bool) -> R<bool> {
        let name = self.m.names.actions[act].clone();
        let what = format!("step `{name}` (episode {e}, step {t})");
        // Existential enabledness counts only tries where the spec could really fire the action.
        let mut certain = true;
        for s in &ep.belief {
            certain = certain && self.m.can_fire(act, s)?;
        }
        self.stats[act].attempted += 1;
        self.stats[act].attempted_enabled += usize::from(certain);
        let r = self.child.request(&self.message("step", vec![("action".into(), self.shown(act))]), &what)?;
        let (out, detail) = outcome(&r, &what)?;
        let required: &[&str] = if out == "error" { &[] } else { &["state"] };
        check_keys(&r, &["outcome", "state", "detail"], required, &what)?;
        self.steps += 1;
        let raw = state_of(r);
        let note = detail.as_deref().filter(|d| !d.is_empty()).map_or(String::new(), |d| format!(": {}", short(d)));
        self.record(ep, Event::Step { action: act, outcome: out, detail }, raw.as_ref());
        let at = format!("episode {e} step {t} (`{name}` {out})");
        let (Some(raw), false) = (raw, out == "error") else {
            return violated("IMPLEMENTATION_ERROR", format!("{at}: the implementation reported an error{note}"), None, Some(&ep.belief));
        };
        let mut seen = self.observe(ep, &raw, &at)?;
        let candidates = std::mem::take(&mut seen.candidates);
        let fail = |reason, detail: String| violated(reason, format!("{at}: {detail}"), Some(&seen.image), Some(&ep.belief));
        let next: Vec<State>;
        if out == "rejected" {
            self.stats[act].rejected += 1;
            next = candidates.into_iter().filter(|c| ep.belief.contains(c)).collect();
            if next.is_empty() {
                return fail("REJECTED_STATE_CHANGED", "a rejected request changed the abstract state".into());
            }
            if require_enabled && certain {
                return fail("ENABLED_REJECTED", "the action could fire in every possible pre-state".into());
            }
        } else {
            self.stats[act].applied += 1;
            let enabled: Vec<&State> = ep.belief.iter().filter(|s| self.m.guard(act, s)).collect();
            if enabled.is_empty() {
                return fail("GUARD_FALSE", format!("applied, but the spec guard of `{name}` is false in every belief state"));
            }
            // An abstract self-loop must decrease `rank`, if there is one.
            let loop_ok = self.obs.rank.is_none() || matches!((seen.rank, ep.rank), (Some(n), Some(p)) if n < p);
            let mut blocked = false;
            let mut found = vec![];
            for c in candidates {
                for s in &enabled {
                    if self.m.step_ok(act, s, &c)? {
                        if **s == c && !loop_ok {
                            blocked = true;
                            continue;
                        }
                        found.push(c);
                        break;
                    }
                }
            }
            next = found;
            if next.is_empty() {
                let rank = |r: Option<i64>| r.map_or("None".to_owned(), |r| r.to_string());
                return if blocked {
                    fail("STUTTER_NOT_DECREASING", format!(
                        "abstract state unchanged but rank does not decrease ({} -> {})", rank(ep.rank), rank(seen.rank)
                    ))
                } else {
                    fail("EFFECT_MISMATCH", format!("the new state does not match `{name}` effect, auto-frame or `trans`"))
                };
            }
        }
        Self::advance(ep, raw, seen, next);
        Ok(certain)
    }

    /// Fire two actions at once: one of their serial orders must explain the outcomes and the final state.
    fn pair(&mut self, ep: &mut Episode, e: usize, t: usize, acts: [usize; 2]) -> R<()> {
        let names = acts.map(|a| self.m.names.actions[a].clone());
        let what = format!("parallel {} (episode {e}, step {t})", names.join(" || "));
        for (a, other) in [(acts[0], acts[1]), (acts[1], acts[0])] {
            self.stats[a].attempted += 1;
            // A try counts as enabled only if the spec could still fire the action after the other one:
            // losing a race the spec allows is no refusal.
            let mut states = ep.belief.clone();
            for s in &ep.belief {
                states.extend(self.m.successors(other, s)?);
            }
            let mut certain = true;
            for s in &states {
                certain = certain && self.m.can_fire(a, s)?;
            }
            self.stats[a].attempted_enabled += usize::from(certain);
        }
        let shown = Json::Array(acts.iter().map(|&a| self.shown(a)).collect());
        let r = self.child.request(&self.message("parallel", vec![("actions".into(), shown)]), &what)?;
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
            let note = answers[i].1.as_deref().filter(|d| !d.is_empty()).map_or(String::new(), |d| format!(": {}", short(d)));
            let detail = format!("{at}: the implementation reported an error for `{}`{note}", names[i]);
            return violated("IMPLEMENTATION_ERROR", detail, None, Some(&ep.belief));
        }
        let Some(raw) = raw else { return Ok(()) };
        let mut seen = self.observe(ep, &raw, &at)?;
        let candidates: HashSet<State> = std::mem::take(&mut seen.candidates).into_iter().collect();
        let (mut reached, mut known, mut order) = (vec![], HashSet::new(), None);
        for turns in [[0, 1], [1, 0]] {
            let mut states = ep.belief.clone();
            for i in turns.into_iter().filter(|&i| answers[i].0 == "applied") {
                let (mut next, mut have) = (vec![], HashSet::new());
                for s in &states {
                    next.extend(self.m.successors(acts[i], s)?.into_iter().filter(|c| have.insert(c.clone())));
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
            let s = &mut self.stats[a];
            *(if answer.0 == "applied" { &mut s.applied } else { &mut s.rejected }) += 1;
        }
        if reached.is_empty() {
            let detail = format!("{at}: no serial order of the fired actions explains the outcomes and the final state");
            return violated("NON_LINEARIZABLE", detail, Some(&seen.image), Some(&ep.belief));
        }
        Self::advance(ep, raw, seen, reached);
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
                    let next = search.next(d.m, ep, rng, |a| d.stats[a].applied > 0);
                    self.cases[e].steps.extend(next);
                    self.results[e].planned += usize::from(next.is_some());
                    next
                }
            };
            let Some(act) = act else { break };
            pos += 1;
            let name = &d.m.names.actions[act];
            if self.undriven.contains(&act) {
                return violation("INCOMPLETE", "UNDRIVEN_ENV", format!("cannot drive {name}"), None, None);
            }
            let target = purpose.targeted() && pos == planned;
            if let (true, Some(before)) = (target, &before) {
                if !ep.belief.contains(before) {
                    return violation("INCOMPLETE", "PATH_NOT_REACHED", "target pre-state was not reached".into(), None, None);
                }
                if ep.belief.len() != 1 {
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
                let detail = format!("{} was not applied", d.m.names.actions[act]);
                return violation("INCOMPLETE", "PATH_NOT_REACHED", detail, None, None);
            }
        }
        self.results[e].status = "PASS";
        Ok(())
    }

    fn note(&mut self, d: &Driver<'_>, ep: &Episode, e: usize, id: &str) -> R<()> {
        let last = ep.log.last().and_then(|l| Some((l.action()?, l.applied())));
        let Some(reason) = observe(d.m, &ep.belief, last, &mut self.results[e], self.check_properties) else { return Ok(()) };
        let status = if reason == "PROPERTY_UNCERTAIN" { "INCOMPLETE" } else { "CONFORMANCE_VIOLATED" };
        let forbids = self.results[e].rows.last().map_or(String::new(), |r| {
            r.forbids.iter().map(|f| crate::py_text::py_repr(f)).collect::<Vec<_>>().join(", ")
        });
        violation(status, reason, format!("case {id}: [{forbids}]"), None, Some(&ep.belief))
    }
}

/// Drive the implementation; an error has no verdict.
pub fn drive(m: &mut Model, input: &Input<'_>, plan: Option<&Plan>, mut set: Settings) -> Result<Report, ConfErr> {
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
    let stats = vec![Stats::default(); m.len()];
    let mut d = Driver { m, obs: input.obs, child, check_init: set.check_init, keep_states: planned.is_none(), steps: 0, firings: 0, stats };
    let (env, parallel) = d.handshake()?;
    let undriven: Vec<usize> = (0..d.m.len()).filter(|a| d.m.roles[*a] == "env" && !env.contains(a)).collect();
    let drivable: Vec<usize> = (0..d.m.len()).filter(|a| !undriven.contains(a)).collect();
    if drivable.is_empty() && plan.is_none() {
        return ConfErr::fail("nothing to drive: every spec action is an env action the implementation did not declare (no verdict)");
    }
    if let Some(Strategy::Mutation(a)) = set.pbt {
        if !drivable.contains(&a) {
            return ConfErr::fail("--mutation-action must be a drivable public action");
        }
    }
    let mut search = set.pbt.map(|s| Search::new(&drivable, s));
    let mut pairs = if parallel && planned.is_none() { d.m.pairs(&drivable)? } else { vec![] };
    if let Some(c) = &mut planned {
        c.undriven.clone_from(&undriven);
    }

    let mut found: Option<Violation> = None;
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
                    if let Some(acts) = random_pair(&mut rng, d.m, &ep, &mut pairs, set.parallel_rate) {
                        t = i;
                        d.pair(&mut ep, e, i, acts)?;
                        continue;
                    }
                    let next = random_action(&mut rng, d.m, &drivable, &mut ep, |a| d.stats[a].applied > 0);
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
                }
                (v.episode, v.step, v.log) = (Some(e), Some(t), ep.log);
                let stop = set.pbt.is_some() || v.status != "INCOMPLETE";
                found = Some(*v);
                if stop {
                    break;
                }
            }
        }
    }
    let exit_code = d.child.close();
    // Without a violation the verdict would be CONFORMS, so an unclean shutdown must not be ignored.
    if planned.is_some() || found.is_none() {
        let Some(code) = exit_code else {
            return ConfErr::fail(format!("implementation did not exit within {}s after stdin was closed (killed; no verdict)", set.timeout));
        };
        if let Some(t) = &d.child.trailing {
            return ConfErr::fail(format!("implementation wrote {t} to stdout after its last answer (no verdict)"));
        }
        if code != 0 {
            let tail = d.child.stderr_tail();
            return ConfErr::fail(format!("implementation exited with code {code} (no verdict){tail}"));
        }
    }
    if found.as_ref().is_none_or(|v| v.status == "INCOMPLETE") {
        // An unreached witness creates no obligation; a probe that was never applied must still be reported.
        let never: Vec<usize> = (0..d.m.len()).filter(|&a| d.stats[a].applied == 0 && match &planned {
            None => d.stats[a].attempted_enabled > 0,
            Some(c) => c.probes.contains_key(&a),
        }).collect();
        if !never.is_empty() {
            let names: Vec<&str> = never.iter().map(|&a| d.m.names.actions[a].as_str()).collect();
            if let Some(c) = &mut planned {
                for e in never.iter().flat_map(|a| &c.probes[a]) {
                    c.results[*e].status = "CONFORMANCE_VIOLATED";
                    c.results[*e].reason = Some("NEVER_APPLIED");
                }
            }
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
    let unapplied: Vec<usize> = drivable.iter().copied().filter(|&a| d.stats[a].applied == 0).collect();
    let status = match &found {
        Some(v) => v.status,
        None if set.require_action_coverage && !unapplied.is_empty() => "COVERAGE_INSUFFICIENT",
        None => "CONFORMS",
    };
    let (cases, results) = planned.map_or((None, vec![]), |c| (Some(c.cases), c.results));
    let plan = cases.map(|cases| match plan {
        Some(p) => p.clone(),
        None => Plan { document: None, sha256: None, check_properties: true, cases },
    });
    Ok(Report {
        status,
        argv: input.argv.to_vec(),
        settings: set,
        env,
        parallel,
        undriven,
        exit_code,
        episodes,
        steps: d.steps,
        firings: d.firings,
        stats: d.stats,
        unapplied,
        pairs,
        violation: found,
        plan,
        results,
        guidance: search.and_then(|s| s.guidance.map(|g| g.summary())),
    })
}
