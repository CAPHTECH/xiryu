//! Send a witness to an implementation and compare every answer with both models.
use super::child::Child;
use super::drive::{clean_exit, handshake, request_reset, request_step, Answer};
use super::judge::{projected, remark, Belief, Judge};
use super::model::{Model, State};
use super::obs::{Ghosts, Image};
use super::product::{Pairing, Side, Witness};
use super::report::inline;
use super::{ConfErr, Halt};
use crate::json::Json;
use crate::trace_json::PyVal;

/// Where and why the answers stop fitting a model.
pub struct Misfit {
    pub status: &'static str,
    pub reason: &'static str,
    pub step: Option<usize>,
    pub detail: String,
}

/// One answer. The first one is the reset, without an input.
pub struct Answered {
    pub input: Option<usize>,
    pub answer: Answer,
    pub raw: Option<PyVal>,
    pub observed: Option<Json>,
}

/// What the replay shows; both comparisons are per model.
#[derive(Default)]
pub struct Replay {
    pub answers: Vec<Answered>,
    pub stopped: Option<usize>,
    /// A state outside the projection.
    pub invalid: Option<Misfit>,
    /// Against the exact outcome and observation the model predicts.
    pub exact: [Option<Misfit>; 2],
    /// As `xiryu conformance` judges: a refusal that changes nothing is allowed.
    pub semantic: [Option<Misfit>; 2],
}

/// An implementation after its handshake.
pub struct Subject {
    child: Child,
    timeout: f64,
    pub env: Vec<usize>,
    pub parallel: bool,
}

impl Subject {
    pub fn start(argv: &[String], timeout: f64, m: &Model) -> Result<Subject, ConfErr> {
        let mut child = Child::start(argv, timeout)?;
        let (env, parallel) = handshake(&mut child, m)?;
        Ok(Subject { child, timeout, env, parallel })
    }
    /// End it. Unless a state was invalid, only a clean exit allows a verdict.
    pub fn end(&mut self, invalid: bool) -> Result<Option<i32>, ConfErr> {
        let code = self.child.close();
        if !invalid {
            clean_exit(&mut self.child, code, self.timeout)?;
        }
        Ok(code)
    }

    pub fn replay(&mut self, sides: &mut [Side; 2], pairing: &Pairing, w: &Witness, check_init: bool) -> Result<Replay, ConfErr> {
        let [l, r] = sides;
        let mut judges = [Judge::new(&mut l.m, &l.obs, check_init), Judge::new(&mut r.m, &r.obs, check_init)];
        let mut beliefs = [Belief::default(), Belief::default()];
        let mut ghosts: [Ghosts; 2] = Default::default();
        let mut before: Option<(PyVal, [State; 2])> = None;
        let mut out = Replay::default();
        let null = PyVal::Null;
        for (t, stage) in w.stages.iter().enumerate() {
            if out.exact.iter().all(Option::is_some) {
                out.stopped = Some(t - 1);
                break;
            }
            let input = (t > 0).then_some(stage.input);
            let name = input.map_or("", |i| pairing.inputs[i].name.as_str());
            let (answer, raw) = if input.is_none() {
                (("applied", None), Some(request_reset(&mut self.child, "reset")?))
            } else {
                request_step(&mut self.child, judges[0].m, pairing.inputs[stage.input].at[0], &format!("step `{name}` (step {t})"))?
            };
            let given = answer.0;
            let at = if input.is_none() { "reset".to_owned() } else { format!("step {t} (`{name}` {given})") };
            let mut images: Vec<Image> = vec![];
            if given != "error" {
                let state = raw.as_ref().unwrap_or(&null);
                for (j, g) in judges.iter().zip(&ghosts) {
                    let at = format!("replay {at}");
                    let prev = before.as_ref().map(|(raw, _)| (raw, g));
                    match projected(j.obs.project(state, prev, &j.m.names, &at), &at) {
                        Ok(i) => images.push(i),
                        Err(Halt::Error(e)) => return Err(e),
                        Err(Halt::Violation(v)) => {
                            out.invalid = Some(Misfit { status: v.status, reason: v.reason, step: Some(t), detail: v.detail });
                            break;
                        }
                    }
                }
            }
            let observed = (images.len() == 2).then(|| judges[0].m.state_json(&images[0].state, true));
            out.answers.push(Answered { input, answer, raw, observed });
            if out.invalid.is_some() {
                break;
            }
            let answer = &out.answers[t].answer;
            for k in [0, 1] {
                let (j, b, image) = (&mut judges[k], &mut beliefs[k], images.get(k));
                if out.exact[k].is_none() {
                    let previous = before.as_ref().map(|(_, s)| &s[k]);
                    let expected = (stage.applied[k], &stage.states[k]);
                    out.exact[k] = exact(j.m, answer, image, previous, expected).map(|(reason, detail)| {
                        let detail = if input.is_none() { detail } else { format!("step {t} (`{name}`): {detail}") };
                        Misfit { status: "MISMATCH", reason, step: Some(t), detail }
                    });
                }
                if out.semantic[k].is_none() {
                    let judged = match (input, image) {
                        (None, Some(i)) => j.reset(b, i, &at),
                        (Some(input), _) => {
                            let act = pairing.inputs[input].at[k];
                            j.request(b, act)?;
                            match image {
                                Some(i) => j.answer(b, act, given == "applied", false, i, &at),
                                None => Judge::error(b, answer.1.as_deref(), &at),
                            }
                        }
                        (None, None) => Ok(()),
                    };
                    match judged {
                        Ok(()) => {}
                        Err(Halt::Error(e)) => return Err(e),
                        Err(Halt::Violation(v)) => {
                            out.semantic[k] = Some(Misfit { status: v.status, reason: v.reason, step: Some(t), detail: v.detail });
                        }
                    }
                }
            }
            let (Some(raw), Ok([a, b])) = (&out.answers[t].raw, <[Image; 2]>::try_from(images)) else {
                out.stopped = Some(t);
                break;
            };
            before = Some((raw.clone(), [a.state, b.state]));
            ghosts = [a.ghosts, b.ghosts];
        }
        if out.invalid.is_none() {
            for (j, found) in judges.iter().zip(&mut out.semantic).filter(|(_, f)| f.is_none()) {
                let never: Vec<&str> = j.never_applied().into_iter().map(|a| j.m.names.actions[a].as_str()).collect();
                *found = (!never.is_empty()).then(|| Misfit {
                    status: "CONFORMANCE_VIOLATED",
                    reason: "NEVER_APPLIED",
                    step: None,
                    detail: format!(
                        "action(s) {} were tried while the spec guard held in every belief state but were never applied \
                         (existential enabledness)",
                        never.join(", ")
                    ),
                });
            }
        }
        Ok(out)
    }
}

/// Why an answer is not the one the model predicts. No `before`: the reset.
fn exact(m: &Model, answer: &Answer, image: Option<&Image>, before: Option<&State>, expected: (bool, &State)) -> Option<(&'static str, String)> {
    let Some(image) = image else {
        return Some(("IMPLEMENTATION_ERROR", format!("the implementation returned `error`{}", remark(answer.1.as_deref()))));
    };
    let same = |s: &State| (0..s.len()).all(|v| m.hidden.contains(&v) || s[v] == image.state[v]);
    let show = |s: &State| inline(&m.state_json(s, true));
    let (seen, wanted) = (show(&image.state), show(expected.1));
    let Some(before) = before else {
        return (!same(expected.1)).then(|| ("INIT_VIOLATED", format!("reset observation {seen} != expected {wanted}")));
    };
    let applied = answer.0 == "applied";
    if !applied && !same(before) {
        return Some(("REJECTED_STATE_CHANGED", format!("rejected, but the observation changed from {} to {seen}", show(before))));
    }
    match (applied, expected.0) {
        (false, true) => Some(("REJECTION_GUARD_TRUE", format!("rejected, but the model expects `applied` -> {wanted}"))),
        (true, false) => Some(("GUARD_FALSE", format!("applied -> {seen}, but the model expects `rejected`"))),
        _ if !same(expected.1) => Some(("OBSERVATION_MISMATCH", format!("{} -> observed {seen} != expected {wanted}", answer.0))),
        _ => None,
    }
}
