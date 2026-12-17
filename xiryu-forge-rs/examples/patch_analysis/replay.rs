//! One simulated incident, fixed observations and two interpretations (#177).
mod evaluation;
use super::model::{bank, State, System};

#[derive(Clone, Copy, Debug)]
enum Model {
    OnCompletion,
    OnActivation,
    #[cfg(test)]
    AlwaysLag,
}

#[derive(Default)]
struct Progress {
    completed: State,
    active: State,
}

impl Progress {
    // Both deltas are simultaneous within one sample. A device can complete
    // and activate once, in the same sample or in separate samples.
    fn advance(&mut self, system: &System, complete: State, activate: State) -> Option<()> {
        let completed = self.completed | complete;
        if completed & !system.all() != 0
            || complete & self.completed != 0
            || activate & !completed != 0
            || activate & self.active != 0
        {
            return None;
        }
        self.completed = completed;
        self.active |= activate;
        Some(())
    }

    fn versions(&self, model: Model) -> State {
        match model {
            Model::OnCompletion => self.completed,
            Model::OnActivation => self.active,
            #[cfg(test)]
            Model::AlwaysLag => self.completed,
        }
    }
}

// Simulated ticks from the all-old, available bank() configuration.
// (completion delta, activation delta, observed API availability)
type Sample = (State, State, Option<bool>);
type Case = (&'static str, &'static [Sample]);
const INCIDENT: Case = ("lag", &[(3, 2, Some(false)), (0, 1, Some(true))]);
const REGRESSIONS: &[Case] = &[
    INCIDENT,
    ("atomic", &[(3, 3, Some(true))]),
    ("api-first", &[(1, 1, Some(true)), (2, 2, Some(true))]),
    ("bank-first", &[(2, 2, Some(false)), (1, 1, Some(true))]),
];

#[derive(Debug, PartialEq)]
enum Outcome {
    Match,
    Miss(usize),
    FalseAlarm(usize),
    Missing(usize),
    Outside(usize),
}

// One result per trace. Stop at the first divergence or evidentiary gap.
fn replay(case: Case, model: Model) -> Outcome {
    let system = bank();
    let mut progress = Progress::default();
    for (i, &(complete, activate, observed)) in case.1.iter().enumerate() {
        let tick = i + 1;
        if progress.advance(&system, complete, activate).is_none() {
            return Outcome::Outside(tick);
        }
        let Some(up) = observed else {
            return Outcome::Missing(tick);
        };
        let predicted = system.available(progress.versions(model));
        #[cfg(test)]
        let predicted = predicted && !(matches!(model, Model::AlwaysLag) && complete == 3);
        if predicted != up {
            return if predicted {
                Outcome::Miss(tick)
            } else {
                Outcome::FalseAlarm(tick)
            };
        }
    }
    if case.1.is_empty() {
        Outcome::Missing(1)
    } else {
        Outcome::Match
    }
}

fn regressions(predict: impl Fn(Case) -> Outcome) -> Result<(), String> {
    for &case in REGRESSIONS {
        let result = predict(case);
        if result != Outcome::Match {
            return Err(format!("{}: {result:?}", case.0));
        }
    }
    Ok(())
}

fn recheck() -> Result<(), String> {
    regressions(|case| replay(case, Model::OnActivation))
        .map_err(|reason| format!("D177-1 regression: {reason}"))?;
    super::laws::check_replay(|system, ops| {
        let mut progress = Progress::default();
        for &device in ops {
            let delta = 1 << device;
            let before = progress.active;
            progress.advance(system, delta, 0).unwrap();
            assert_eq!(progress.versions(Model::OnActivation), before);
            progress.advance(system, 0, delta).unwrap();
        }
        progress.versions(Model::OnActivation)
    })
}

pub fn run() -> Result<(), String> {
    println!("D177-1 simulated lag: tick 1, expected up, observed down");
    if replay(INCIDENT, Model::OnCompletion) != Outcome::Miss(1) {
        return Err("D177-1: baseline no longer reproduces the incident".into());
    }
    recheck()?;
    for model in [Model::OnCompletion, Model::OnActivation] {
        println!(
            "{model:?} simulated evaluation: {}",
            evaluation::report(model)
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recovery_does_not_hide_the_first_miss() {
        assert_eq!(replay(INCIDENT, Model::OnCompletion), Outcome::Miss(1));
        recheck().unwrap();
    }

    #[test]
    fn assuming_every_joint_completion_causes_an_outage_breaks_atomic_updates() {
        let result = regressions(|case| replay(case, Model::AlwaysLag));
        assert_eq!(result.unwrap_err(), "atomic: FalseAlarm(1)");
    }
}
