//! The spec as a transition relation on concrete abstract states.
use std::collections::{BTreeSet, HashMap};

use super::names::{Names, Target};
use super::ConfErr;
use crate::cnf::{BoolAst, DeclKind, Spec, Val};
use crate::json::Json;

/// One value index per declaration (a bool is 0 or 1).
pub type State = Vec<u32>;

/// State-pair checks per run; running out is never a verdict.
pub const MAX_CHECKS: u64 = 5_000_000;
const MAX_PAIR_STATES: usize = 65_536;
const MAX_SUCCESSOR_ENUM: usize = 65_536;
const MAX_PAIR_CHECKS: u64 = 2_000_000;
const MAX_CACHED: usize = 1024;

/// A formula resolved to declarations and value indices.
enum F {
    Const(bool),
    Is { next: bool, var: usize, value: u32, positive: bool },
    Taken { action: Option<usize>, positive: bool },
    Not(Box<F>),
    And(Vec<F>),
    Or(Vec<F>),
    Imp(Box<F>, Box<F>),
    Iff(Box<F>, Box<F>, bool),
}

impl F {
    /// `next` must be the state itself for a formula about one state (`one_state` checks that at load).
    fn holds(&self, s: &State, next: &State, action: Option<usize>) -> bool {
        let sub = |f: &F| f.holds(s, next, action);
        match self {
            F::Const(b) => *b,
            F::Is { next: n, var, value, positive } => ((if *n { next } else { s })[*var] == *value) == *positive,
            F::Taken { action: a, positive } => (action.is_some() && action == *a) == *positive,
            F::Not(f) => !sub(f),
            F::And(fs) => fs.iter().all(sub),
            F::Or(fs) => fs.iter().any(sub),
            F::Imp(a, b) => !sub(a) || sub(b),
            F::Iff(a, b, negated) => (sub(a) == sub(b)) != *negated,
        }
    }
    fn reads(&self, next: bool, out: &mut BTreeSet<usize>) {
        match self {
            F::Is { next: n, var, .. } if *n == next => {
                out.insert(*var);
            }
            F::Not(f) => f.reads(next, out),
            F::And(fs) | F::Or(fs) => fs.iter().for_each(|f| f.reads(next, out)),
            F::Imp(a, b) | F::Iff(a, b, _) => {
                a.reads(next, out);
                b.reads(next, out);
            }
            _ => {}
        }
    }
}

impl F {
    /// Drop the values that a literal this formula needs rules out. `values[k]` belongs to `vars[k]`.
    fn narrow(&self, next: bool, vars: &[usize], values: &mut [Vec<u32>]) {
        match self {
            F::And(fs) => fs.iter().for_each(|f| f.narrow(next, vars, values)),
            F::Is { next: n, var, value, positive } if *n == next => {
                if let Some(k) = vars.iter().position(|v| v == var) {
                    values[k].retain(|x| (x == value) == *positive);
                }
            }
            _ => {}
        }
    }
}

/// How each solver atom reads a state.
pub(super) struct Atoms<'a> {
    pub spec: &'a Spec,
    /// Per atom, its variable and value index.
    pub owner: Vec<(usize, u32)>,
    actions: HashMap<&'a str, usize>,
}

impl<'a> Atoms<'a> {
    pub fn new(spec: &'a Spec) -> Self {
        let mut owner = vec![(0, 0); spec.num_atoms];
        for (var, d) in spec.decls.iter().enumerate() {
            for (value, &slot) in d.atom_slots.iter().enumerate() {
                owner[slot] = (var, if d.kind == DeclKind::Bool { 1 } else { value as u32 });
            }
        }
        let actions = spec.actions.iter().enumerate().map(|(i, a)| (a.name.as_str(), i)).collect();
        Atoms { spec, owner, actions }
    }
    fn formula(&self, x: &BoolAst) -> F {
        let list = |xs: &[BoolAst]| xs.iter().map(|x| self.formula(x)).collect();
        match x {
            BoolAst::Const(b) => F::Const(*b),
            BoolAst::Lit { positive, is_next, atom_idx } => {
                let (var, value) = self.owner[*atom_idx];
                F::Is { next: *is_next, var, value, positive: *positive }
            }
            BoolAst::ActionTaken { positive, name, .. } => {
                F::Taken { action: self.actions.get(name.as_str()).copied(), positive: *positive }
            }
            BoolAst::Not(a) => F::Not(self.formula(a).into()),
            BoolAst::And(xs) => F::And(list(xs)),
            BoolAst::Or(xs) => F::Or(list(xs)),
            BoolAst::Imp(a, b) => F::Imp(self.formula(a).into(), self.formula(b).into()),
            BoolAst::Iff { lhs, rhs, negated } => F::Iff(self.formula(lhs).into(), self.formula(rhs).into(), *negated),
        }
    }
    /// A formula about one state. A next-state literal in it would read the wrong state, so it is refused.
    fn one_state(&self, x: &BoolAst) -> Result<F, ConfErr> {
        let f = self.formula(x);
        let mut next = BTreeSet::new();
        f.reads(true, &mut next);
        if next.is_empty() {
            return Ok(f);
        }
        ConfErr::fail("internal error: a next-state literal in a one-state formula; no verdict")
    }
    /// The formula in emitted `.xry` names, as `trace refine` prints it.
    fn render(&self, x: &BoolAst) -> String {
        let join = |xs: &[BoolAst], op: &str, own: fn(&BoolAst) -> bool| {
            let part = |x: &BoolAst| {
                let wrap = own(x) || matches!(x, BoolAst::Imp(..) | BoolAst::Iff { .. });
                if wrap { format!("({})", self.render(x)) } else { self.render(x) }
            };
            xs.iter().map(part).collect::<Vec<_>>().join(op)
        };
        match x {
            BoolAst::Const(b) => b.to_string(),
            BoolAst::Lit { positive, is_next, atom_idx } => {
                let (var, value) = self.owner[*atom_idx];
                let d = &self.spec.decls[var];
                let name = format!("{}{}", if *is_next { "next." } else { "" }, d.name);
                let shown = match d.values.get(value as usize) {
                    _ if d.kind == DeclKind::Bool => return if *positive { name } else { format!("not {name}") },
                    Some(Val::Enum(s)) => s.clone(),
                    Some(Val::Int(i)) => i.to_string(),
                    _ => String::new(),
                };
                format!("{name} {} {shown}", if *positive { "==" } else { "!=" })
            }
            BoolAst::ActionTaken { positive, name, .. } => {
                format!("{}taken({name})", if *positive { "" } else { "not " })
            }
            BoolAst::Not(a) => format!("not ({})", self.render(a)),
            BoolAst::And(xs) => join(xs, " and ", |x| matches!(x, BoolAst::Or(_))),
            BoolAst::Or(xs) => join(xs, " or ", |x| matches!(x, BoolAst::And(_))),
            BoolAst::Imp(a, b) => format!("({}) -> ({})", self.render(a), self.render(b)),
            BoolAst::Iff { lhs, rhs, negated } => {
                format!("({}) {} ({})", self.render(lhs), if *negated { "!=" } else { "==" }, self.render(rhs))
            }
        }
    }
}

struct Action {
    guard: F,
    effect: F,
    writes: Vec<usize>,
    reads: BTreeSet<usize>,
}

/// Why a query about the spec has no answer.
#[derive(Debug)]
pub enum Stop {
    Budget(u64),
    /// An action writes too many variables to enumerate its successors.
    Wide(String),
}

impl From<Stop> for ConfErr {
    fn from(s: Stop) -> Self {
        match s {
            Stop::Budget(n) => {
                ConfErr::Limit("state_check_limit", format!("conformance checking exceeded {n} state checks (no verdict)"))
            }
            Stop::Wide(m) => ConfErr::Limit("enumeration_limit", m),
        }
    }
}

/// Visit every choice of values for `vars`, the last one fastest, until `f` returns false. Variable `k` has
/// `sizes[k]` values, numbered by `value`.
fn each(vars: &[usize], sizes: &[u32], value: impl Fn(usize, u32) -> u32, s: &State, mut f: impl FnMut(&State) -> Result<bool, Stop>)
    -> Result<(), Stop> {
    if sizes.contains(&0) {
        return Ok(());
    }
    let mut at = vec![0; vars.len()];
    let mut c = s.clone();
    vars.iter().enumerate().for_each(|(k, &v)| c[v] = value(k, 0));
    while f(&c)? {
        let Some(k) = (0..vars.len()).rev().find(|&k| at[k] + 1 < sizes[k]) else { break };
        at[k] += 1;
        at[k + 1..].fill(0);
        (k..vars.len()).for_each(|k| c[vars[k]] = value(k, at[k]));
    }
    Ok(())
}

#[derive(Clone)]
pub struct Pair {
    pub actions: [usize; 2],
    pub kind: &'static str,
    pub fired: usize,
}

pub struct Model {
    pub names: Names,
    pub roles: Vec<String>,
    actions: Vec<Action>,
    inits: Vec<F>,
    rules: Vec<F>,
    transitions: Vec<F>,
    /// Each forbidden condition with its text.
    forbids: Vec<(F, String)>,
    /// Variables in the order states are reported: mapped ones first, then hidden ones.
    pub order: Vec<usize>,
    pub hidden: Vec<usize>,
    budget: u64,
    pub(super) limit: u64,
    /// Verification mode and depth of the spec.
    pub horizon: (&'static str, usize),
    fire_cache: HashMap<(usize, State), (bool, u64)>,
}

impl Model {
    /// `frames`: per action, the variables it leaves unchanged automatically.
    pub fn new(spec: &Spec, names: Names, roles: Vec<String>, frames: &[Vec<String>], order: Vec<usize>, hidden: Vec<usize>) -> Result<Model, ConfErr> {
        let atoms = Atoms::new(spec);
        let one = |xs: &[BoolAst]| xs.iter().map(|x| atoms.one_state(x)).collect::<Result<Vec<_>, _>>();
        let mut actions = vec![];
        for (a, frame) in spec.actions.iter().zip(frames) {
            let guard = atoms.one_state(&a.guard)?;
            let written = match &a.effect {
                BoolAst::And(xs) if !frame.is_empty() && !xs.is_empty() => &xs[0],
                x => x,
            };
            let mut reads = BTreeSet::new();
            guard.reads(false, &mut reads);
            atoms.formula(written).reads(false, &mut reads);
            let writes = (0..spec.decls.len()).filter(|&i| !frame.contains(&spec.decls[i].name)).collect();
            actions.push(Action { guard, effect: atoms.formula(&a.effect), writes, reads });
        }
        let forbids = spec.forbids.iter().map(|x| Ok((atoms.one_state(x)?, atoms.render(x)))).collect::<Result<_, ConfErr>>()?;
        Ok(Model {
            actions,
            inits: one(&spec.inits)?,
            rules: one(Self::written_rules(spec))?,
            transitions: spec.transitions.iter().map(|x| atoms.formula(x)).collect(),
            forbids,
            names,
            roles,
            order,
            hidden,
            budget: MAX_CHECKS,
            limit: MAX_CHECKS,
            horizon: (spec.mode.as_str(), spec.steps),
            fire_cache: HashMap::new(),
        })
    }

    /// The `rule` / `assume` lines. The rules before them say that each enum / int variable has exactly one value,
    /// which is true of every `State`.
    pub fn written_rules(spec: &Spec) -> &[BoolAst] {
        let own: usize = spec.decls.iter().filter(|d| d.kind != DeclKind::Bool)
            .map(|d| 1 + d.values.len() * (d.values.len() - 1) / 2).sum();
        spec.rules.get(own..).unwrap_or(&[])
    }
    /// The variables an action writes and those it reads.
    pub fn footprint(&self, act: usize) -> (Vec<usize>, Vec<usize>) {
        let a = &self.actions[act];
        (a.writes.clone(), a.reads.iter().copied().collect())
    }

    /// Start a run: the whole budget and no remembered answers.
    pub fn renew(&mut self) {
        self.budget = self.limit;
        self.fire_cache.clear();
    }
    pub fn len(&self) -> usize {
        self.actions.len()
    }
    pub fn properties(&self) -> usize {
        self.forbids.len()
    }
    fn tick(&mut self, n: u64) -> Result<(), Stop> {
        self.budget = self.budget.checked_sub(n).ok_or(Stop::Budget(self.limit))?;
        Ok(())
    }
    pub fn rules_hold(&self, s: &State) -> bool {
        self.rules.iter().all(|r| r.holds(s, s, None))
    }
    pub fn init_holds(&self, s: &State) -> bool {
        self.inits.iter().all(|r| r.holds(s, s, None))
    }
    pub fn guard(&self, act: usize, s: &State) -> bool {
        self.actions[act].guard.holds(s, s, None)
    }
    /// The texts of the forbidden conditions that hold in `s`.
    pub fn forbidden(&self, s: &State) -> Vec<&str> {
        self.forbids.iter().filter(|(f, _)| f.holds(s, s, None)).map(|(_, t)| t.as_str()).collect()
    }
    pub fn step_ok(&mut self, act: usize, s: &State, c: &State) -> Result<bool, Stop> {
        self.tick(1)?;
        Ok(self.actions[act].effect.holds(s, c, None) && self.transitions.iter().all(|t| t.holds(s, c, Some(act))))
    }

    /// Visit every assignment of `vars` from `s`.
    fn assignments(&self, vars: &[usize], s: &State, f: impl FnMut(&State) -> Result<bool, Stop>) -> Result<(), Stop> {
        let sizes: Vec<u32> = vars.iter().map(|&v| self.names.targets[v].size() as u32).collect();
        each(vars, &sizes, |_, i| i, s, f)
    }

    /// The first two assignments of `vars` that `ok` accepts, among the values the literals in `needed` allow.
    /// Err: the number of candidates, if there are too many to try.
    fn first_two(&self, vars: &[usize], s: &State, next: bool, needed: &[&F], mut ok: impl FnMut(&State) -> Result<bool, Stop>)
        -> Result<Result<Vec<State>, usize>, Stop> {
        let mut values: Vec<Vec<u32>> = vars.iter().map(|&v| (0..self.names.targets[v].size() as u32).collect()).collect();
        needed.iter().for_each(|f| f.narrow(next, vars, &mut values));
        let mut total = 1usize;
        for v in &values {
            total = total.saturating_mul(v.len());
            if total > MAX_SUCCESSOR_ENUM {
                return Ok(Err(total));
            }
        }
        let sizes: Vec<u32> = values.iter().map(|v| v.len() as u32).collect();
        let mut found = vec![];
        each(vars, &sizes, |k, i| values[k][i as usize], s, |c| {
            if ok(c)? {
                found.push(c.clone());
            }
            Ok(found.len() < 2)
        })?;
        Ok(Ok(found))
    }

    /// The only legal initial state.
    pub fn only_start(&self, label: &str) -> Result<State, ConfErr> {
        let vars: Vec<usize> = (0..self.names.vars.len()).collect();
        let needed: Vec<&F> = self.inits.iter().chain(&self.rules).collect();
        let found = self.first_two(&vars, &vec![0; vars.len()], false, &needed, |s| Ok(self.init_holds(s) && self.rules_hold(s)))?;
        let mut found = found.map_err(|_| ConfErr::Limit("enumeration_limit", format!(
            "{label}: initial-state search space exceeds {MAX_SUCCESSOR_ENUM} candidates \
             (distinguish requires finite deterministic models with enumerable initial states)"
        )))?;
        match (found.pop(), found.is_empty()) {
            (Some(s), true) => Ok(s),
            (None, _) => Err(ConfErr::Unsupported(format!("{label}: empty legal initial set (init + assume unsatisfiable)"))),
            _ => Err(ConfErr::Unsupported(format!(
                "{label}: unsupported nondeterministic initial state (more than one legal initial state; distinguish \
                 currently supports deterministic models with a unique legal initial state)"
            ))),
        }
    }

    /// The only successor of `s` by `act`; none if the guard is false or no successor is legal.
    pub fn only_step(&mut self, act: usize, s: &State, label: &str) -> Result<Option<State>, ConfErr> {
        if !self.guard(act, s) {
            return Ok(None);
        }
        let (mut budget, limit) = (self.budget, self.limit);
        let a = &self.actions[act];
        let needed: Vec<&F> = std::iter::once(&a.effect).chain(&self.transitions).collect();
        let found = self.first_two(&a.writes, s, true, &needed, |c| {
            budget = budget.checked_sub(1).ok_or(Stop::Budget(limit))?;
            Ok(a.effect.holds(s, c, None) && self.transitions.iter().all(|t| t.holds(s, c, Some(act))) && self.rules_hold(c))
        })?;
        let name = &self.names.actions[act];
        let mut found = found.map_err(|total| ConfErr::Limit("enumeration_limit", format!(
            "{label}: action `{name}` successor space ({total}) exceeds {MAX_SUCCESSOR_ENUM} (no verdict)"
        )))?;
        if found.len() > 1 {
            return Err(ConfErr::Unsupported(format!(
                "{label}: unsupported nondeterministic action `{name}` (multiple legal successors from one state)"
            )));
        }
        self.budget = budget;
        Ok(found.pop())
    }

    fn legal(&mut self, act: usize, s: &State, stop_at_first: bool) -> Result<Vec<State>, Stop> {
        let writes = std::mem::take(&mut self.actions[act].writes);
        let mut spent = 0;
        let (budget, limit) = (self.budget, self.limit);
        let mut out = vec![];
        let result = self.assignments(&writes, s, |c| {
            spent += 1;
            if spent > budget {
                return Err(Stop::Budget(limit));
            }
            let a = &self.actions[act];
            if a.effect.holds(s, c, None) && self.transitions.iter().all(|t| t.holds(s, c, Some(act))) && self.rules_hold(c) {
                out.push(c.clone());
            }
            Ok(!(stop_at_first && !out.is_empty()))
        });
        self.actions[act].writes = writes;
        self.budget = budget.saturating_sub(spent);
        result.map(|()| out)
    }

    /// Every abstract successor of `s` by `act`.
    pub fn successors(&mut self, act: usize, s: &State) -> Result<Vec<State>, Stop> {
        if !self.guard(act, s) {
            return Ok(vec![]);
        }
        let writes = &self.actions[act].writes;
        let total = writes.iter().fold(1usize, |n, &v| n.saturating_mul(self.names.targets[v].size()));
        if total > MAX_SUCCESSOR_ENUM {
            return Err(Stop::Wide(format!(
                "action `{}` writes {} variables ({total} assignments > {MAX_SUCCESSOR_ENUM}); the pair \
                 analysis needs a smaller write set (no verdict)",
                self.names.actions[act], writes.len()
            )));
        }
        self.legal(act, s, false)
    }

    /// Guard true and some legal successor. Only the budget bounds the search; running out of it is never
    /// read as "enabled" or "disabled". A repeated query costs the budget again.
    pub fn can_fire(&mut self, act: usize, s: &State) -> Result<bool, Stop> {
        if !self.guard(act, s) {
            return Ok(false);
        }
        let key = (act, s.clone());
        if let Some(&(possible, cost)) = self.fire_cache.get(&key) {
            self.tick(cost)?;
            return Ok(possible);
        }
        let before = self.budget;
        let possible = !self.legal(act, s, true)?.is_empty();
        if self.fire_cache.len() < MAX_CACHED {
            self.fire_cache.insert(key, (possible, before - self.budget));
        }
        Ok(possible)
    }

    /// Every state that agrees with `image` on the observed variables and satisfies `assume` / `rule`.
    pub fn candidates(&self, image: &State) -> Vec<State> {
        let mut out = vec![];
        let all = self.assignments(&self.hidden, image, |c| {
            if self.rules_hold(c) {
                out.push(c.clone());
            }
            Ok(true)
        });
        debug_assert!(all.is_ok());
        out
    }

    /// Every state that satisfies `assume` / `rule`; none if the variables have more than `limit` assignments.
    pub fn all_states(&self, limit: usize) -> Option<Vec<State>> {
        let every: Vec<usize> = (0..self.names.vars.len()).collect();
        let total = every.iter().fold(1usize, |n, &v| n.saturating_mul(self.names.targets[v].size()));
        if total > limit {
            return None;
        }
        let mut states = vec![];
        let all = self.assignments(&every, &vec![0; every.len()], |c| {
            if self.rules_hold(c) {
                states.push(c.clone());
            }
            Ok(true)
        });
        debug_assert!(all.is_ok());
        Some(states)
    }
    /// How many `assume` / `rule` lines there are.
    pub fn assumptions(&self) -> usize {
        self.rules.len()
    }
    /// The checks a run may still spend.
    pub fn left(&self) -> u64 {
        self.budget
    }
    /// Charge `n` checks made before.
    pub fn charge(&mut self, n: u64) -> Result<(), Stop> {
        self.tick(n)
    }
    /// Answer `query` on the budget `other` instead of the one of the run.
    pub fn aside<T>(&mut self, other: &mut u64, query: impl FnOnce(&mut Self) -> T) -> T {
        std::mem::swap(&mut self.budget, other);
        let answer = query(self);
        std::mem::swap(&mut self.budget, other);
        answer
    }

    /// The value index of a reported value.
    pub fn index_of(&self, var: usize, given: &Json) -> Option<u32> {
        (0..self.names.targets[var].size() as u32).find(|&i| self.value(var, i) == *given)
    }
    pub fn value(&self, var: usize, v: u32) -> Json {
        match &self.names.targets[var] {
            Target::Bool => Json::Bool(v == 1),
            Target::Int(lo, _) => Json::Int(lo + i64::from(v)),
            Target::Enum { shown, .. } => Json::Str(shown[v as usize].clone()),
        }
    }
    /// A state in public names; `observed` leaves out the hidden variables.
    pub fn state_json(&self, s: &State, observed: bool) -> Json {
        let shown = self.order.iter().filter(|v| !(observed && self.hidden.contains(v)));
        Json::Object(shown.map(|&v| (self.names.vars[v].clone(), self.value(v, s[v]))).collect())
    }

    /// Action pairs worth firing in parallel, strongest first. A pair interferes when one action writes what
    /// the other reads or writes; it is a CONFLICT when firing one can disable the other, and NON-COMMUTATIVE
    /// when the two orders reach different states. The order never decides a verdict.
    pub fn pairs(&mut self, drivable: &[usize]) -> Result<Vec<Pair>, ConfErr> {
        let mut pairs = vec![];
        for (i, &a) in drivable.iter().enumerate() {
            for &b in &drivable[i..] {
                let (x, y) = (&self.actions[a], &self.actions[b]);
                let meets = |p: &Action, q: &Action| p.writes.iter().any(|v| q.writes.contains(v) || q.reads.contains(v));
                if meets(x, y) || meets(y, x) {
                    pairs.push(Pair { actions: [a, b], kind: "INTERFERING", fired: 0 });
                }
            }
        }
        if let Some(states) = self.all_states(MAX_PAIR_STATES) {
            let saved = (self.budget, self.limit);
            (self.budget, self.limit) = (MAX_PAIR_CHECKS, MAX_PAIR_CHECKS);
            // Pairs left unclassified by the separate budget stay INTERFERING.
            let _ = pairs.iter_mut().try_for_each(|p| self.classify(p, &states));
            (self.budget, self.limit) = saved;
        }
        let rank = |k: &str| ["CONFLICT", "NON-COMMUTATIVE", "INTERFERING"].iter().position(|x| *x == k);
        pairs.sort_by_key(|p| rank(p.kind));
        Ok(pairs)
    }

    fn classify(&mut self, p: &mut Pair, states: &[State]) -> Result<(), Stop> {
        let [a, b] = p.actions;
        for s in states {
            if !(self.guard(a, s) && self.guard(b, s)) {
                continue;
            }
            let (sa, sb) = (self.successors(a, s)?, self.successors(b, s)?);
            if sa.iter().any(|x| !self.guard(b, x)) || sb.iter().any(|x| !self.guard(a, x)) {
                p.kind = "CONFLICT";
                return Ok(());
            }
            let mut ends = [BTreeSet::new(), BTreeSet::new()];
            for (end, (from, act)) in ends.iter_mut().zip([(&sa, b), (&sb, a)]) {
                for x in from {
                    end.extend(self.successors(act, x)?);
                }
            }
            if ends[0] != ends[1] {
                p.kind = "NON-COMMUTATIVE";
            }
        }
        Ok(())
    }
}
