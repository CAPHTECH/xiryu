//! The verdict on one answer: which abstract states can explain it, and what it violates if none can.
use super::model::{Model, State};
use super::obs::{Image, Miss, Obs};
use super::{ConfErr, Halt, R};

pub const MAX_SAMPLE: usize = 8;

#[derive(Clone, Default)]
pub struct Stats {
    pub attempted: usize,
    pub attempted_enabled: usize,
    pub applied: usize,
    pub rejected: usize,
}

/// The states an implementation may be in, with the last `rank`.
#[derive(Default)]
pub struct Belief {
    pub states: Vec<State>,
    pub rank: Option<i128>,
}

pub struct Judge<'a> {
    pub m: &'a mut Model,
    pub obs: &'a Obs,
    pub check_init: bool,
    pub stats: Vec<Stats>,
}

pub fn violation<T>(status: &'static str, reason: &'static str, detail: String, observed: Option<&State>, belief: Option<&[State]>) -> R<T> {
    Err(Halt::Violation(Box::new(super::drive::Violation {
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
pub fn violated<T>(reason: &'static str, detail: String, observed: Option<&State>, belief: Option<&[State]>) -> R<T> {
    violation("CONFORMANCE_VIOLATED", reason, detail, observed, belief)
}

/// A state outside the projection ends the run without a judgement.
pub fn projected(result: Result<Image, Miss>, at: &str) -> R<Image> {
    match result {
        Ok(i) => Ok(i),
        Err(Miss::Step(reason, detail)) => violation("INVALID_TRACE", reason, format!("{at}: {detail}"), None, None),
        Err(Miss::Error(m)) => Err(ConfErr::Msg(m).into()),
    }
}

impl<'a> Judge<'a> {
    pub fn new(m: &'a mut Model, obs: &'a Obs, check_init: bool) -> Self {
        let stats = vec![Stats::default(); m.len()];
        Judge { m, obs, check_init, stats }
    }

    /// The states `image` may stand for.
    pub fn candidates(&self, b: &Belief, image: &Image, at: &str) -> R<Vec<State>> {
        if let Some(r) = image.rank.filter(|r| *r < 0) {
            return violated("RANK_NEGATIVE", format!("{at}: rank = {r} < 0 (RankNonNeg)"), Some(&image.state), None);
        }
        let found = self.m.candidates(&image.state);
        if found.is_empty() {
            let belief = (!b.states.is_empty()).then_some(&b.states[..]);
            let detail = format!("{at}: no abstract state consistent with the observation satisfies `assume`/`rule`");
            return violated("ASSUME_VIOLATED", detail, Some(&image.state), belief);
        }
        Ok(found)
    }

    pub fn reset(&self, b: &mut Belief, image: &Image, at: &str) -> R<()> {
        let mut start = self.candidates(b, image, at)?;
        if self.check_init {
            start.retain(|c| self.m.init_holds(c));
        }
        if start.is_empty() {
            let detail = format!("{at}: no abstract state consistent with the reset state satisfies `init`");
            return violated("INIT_VIOLATED", detail, Some(&image.state), None);
        }
        *b = Belief { states: start, rank: image.rank };
        Ok(())
    }

    /// Count a request; true if the spec could fire the action in every state it may have been in.
    pub fn request(&mut self, b: &Belief, act: usize) -> Result<bool, ConfErr> {
        // Existential enabledness counts only tries where the spec could really fire the action.
        let mut certain = true;
        for s in &b.states {
            certain = certain && self.m.can_fire(act, s)?;
        }
        self.stats[act].attempted += 1;
        self.stats[act].attempted_enabled += usize::from(certain);
        Ok(certain)
    }

    pub fn error<T>(b: &Belief, note: Option<&str>, at: &str) -> R<T> {
        violated("IMPLEMENTATION_ERROR", format!("{at}: the implementation reported an error{}", remark(note)), None, Some(&b.states))
    }

    /// `refusal`: a violation if the answer is `rejected`, for an action that had to be applied.
    pub fn answer(&mut self, b: &mut Belief, act: usize, applied: bool, refusal: bool, image: &Image, at: &str) -> R<()> {
        let candidates = self.candidates(b, image, at)?;
        let fail = |reason, detail: String| violated(reason, format!("{at}: {detail}"), Some(&image.state), Some(&b.states));
        let next: Vec<State>;
        if applied {
            self.stats[act].applied += 1;
            let name = &self.m.names.actions[act];
            let enabled: Vec<&State> = b.states.iter().filter(|s| self.m.guard(act, s)).collect();
            if enabled.is_empty() {
                return fail("GUARD_FALSE", format!("applied, but the spec guard of `{name}` is false in every belief state"));
            }
            // An abstract self-loop must decrease `rank`, if there is one.
            let loop_ok = self.obs.rank.is_none() || matches!((image.rank, b.rank), (Some(n), Some(p)) if n < p);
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
                let rank = |r: Option<i128>| r.map_or("None".to_owned(), |r| r.to_string());
                return if blocked {
                    fail("STUTTER_NOT_DECREASING", format!(
                        "abstract state unchanged but rank does not decrease ({} -> {})", rank(b.rank), rank(image.rank)
                    ))
                } else {
                    let name = &self.m.names.actions[act];
                    fail("EFFECT_MISMATCH", format!("the new state does not match `{name}` effect, auto-frame or `trans`"))
                };
            }
        } else {
            self.stats[act].rejected += 1;
            next = candidates.into_iter().filter(|c| b.states.contains(c)).collect();
            if next.is_empty() {
                return fail("REJECTED_STATE_CHANGED", "a rejected request changed the abstract state".into());
            }
            if refusal {
                return fail("ENABLED_REJECTED", "the action could fire in every possible pre-state".into());
            }
        }
        *b = Belief { states: next, rank: image.rank };
        Ok(())
    }

    /// Actions tried while the spec could certainly fire them, and never applied.
    pub fn never_applied(&self) -> Vec<usize> {
        (0..self.stats.len()).filter(|&a| self.stats[a].applied == 0 && self.stats[a].attempted_enabled > 0).collect()
    }
}

/// What the implementation says about an answer, as the end of a message.
pub fn remark(detail: Option<&str>) -> String {
    detail.filter(|d| !d.is_empty()).map_or(String::new(), |d| format!(": {}", super::short(d)))
}
