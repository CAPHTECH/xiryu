//! One simulated incident, fixed observations and two interpretations (#177).
mod evaluation;
use super::model::{bank, State, System};

#[derive(Clone, Copy, Debug)]
enum Model {
    OnCompletion,
    OnActivation,
    #[cfg(test)]
    AlwaysLag,
    #[cfg(test)]
    OrderDependent,
    #[cfg(test)]
    FirstActivationOnly,
}

#[derive(Default)]
struct Progress {
    completed: State,
    active: State,
}

impl Progress {
    // Both deltas are simultaneous within one sample. A device can complete
    // and activate once, in the same sample or in separate samples.
    fn predict(
        &mut self,
        system: &System,
        model: Model,
        complete: State,
        activate: State,
    ) -> Option<(State, bool)> {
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
        let versions = match model {
            Model::OnCompletion => self.completed,
            Model::OnActivation => self.active,
            #[cfg(test)]
            Model::AlwaysLag if complete == 3 => return Some((self.completed, false)),
            #[cfg(test)]
            Model::AlwaysLag => self.completed,
            #[cfg(test)]
            Model::OrderDependent if self.active == 5 && activate == 4 => {
                return Some((self.active, false))
            }
            #[cfg(test)]
            Model::OrderDependent => self.active,
            #[cfg(test)]
            Model::FirstActivationOnly => self.active & !(activate & activate.wrapping_sub(1)),
        };
        Some((versions, system.available(versions)))
    }
}

// Simulated ticks from the all-old, available bank() configuration.
// (completion and activation deltas, expected cumulative masks, API probe).
// An unsupported event has no expected successor. The predictor sees only deltas.
type Sample = ((State, State), Option<(State, State)>, Option<bool>);
type Case = (&'static str, &'static [Sample]);
const INCIDENT: Case = (
    "lag",
    &[
        ((3, 2), Some((3, 2)), Some(false)),
        ((0, 1), Some((3, 3)), Some(true)),
    ],
);
const REGRESSIONS: &[Case] = &[
    INCIDENT,
    ("atomic", &[((3, 3), Some((3, 3)), Some(true))]),
    (
        "api-first",
        &[
            ((1, 1), Some((1, 1)), Some(true)),
            ((2, 2), Some((3, 3)), Some(true)),
        ],
    ),
    (
        "bank-first",
        &[
            ((2, 2), Some((2, 2)), Some(false)),
            ((1, 1), Some((3, 3)), Some(true)),
        ],
    ),
];

#[derive(Debug, PartialEq)]
enum Outcome {
    Match,
    Miss(usize),
    FalseAlarm(usize),
    Missing(usize),
    Outside(usize),
}

// Keep the first discrepancy for scoring, but validate the state through recovery.
fn replay(case: Case, model: Model) -> Outcome {
    let system = bank();
    let mut progress = Progress::default();
    let mut first = None;
    for (i, &((complete, activate), expected, observed)) in case.1.iter().enumerate() {
        let tick = i + 1;
        let predicted = progress.predict(&system, model, complete, activate);
        assert_eq!(
            predicted.map(|_| (progress.completed, progress.active)),
            expected,
            "{} tick {tick}: unexpected completion or activation state",
            case.0
        );
        let Some((versions, predicted)) = predicted else {
            return first.unwrap_or(Outcome::Outside(tick));
        };
        let (completed, active) = expected.unwrap();
        let expected_versions = match model {
            Model::OnCompletion => completed,
            Model::OnActivation => active,
            #[cfg(test)]
            Model::AlwaysLag => completed,
            #[cfg(test)]
            Model::OrderDependent | Model::FirstActivationOnly => active,
        };
        assert_eq!(
            versions, expected_versions,
            "{} tick {tick}: unexpected prediction versions for {model:?}",
            case.0
        );
        if first.is_none() {
            first = match observed {
                None => Some(Outcome::Missing(tick)),
                Some(false) if predicted => Some(Outcome::Miss(tick)),
                Some(true) if !predicted => Some(Outcome::FalseAlarm(tick)),
                _ => None,
            };
        }
    }
    if case.1.is_empty() {
        Outcome::Missing(1)
    } else {
        first.unwrap_or(Outcome::Match)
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
    check_laws(Model::OnActivation)
}

fn check_laws(model: Model) -> Result<(), String> {
    super::laws::check_replay(|system, ops| {
        let mut progress = Progress::default();
        let mut prediction = progress.predict(system, model, 0, 0).unwrap();
        let mut expected = 0;
        for &device in ops {
            let delta = 1 << device;
            assert_eq!(
                progress.predict(system, model, delta, 0).unwrap(),
                prediction
            );
            assert_eq!(
                (progress.completed, progress.active),
                (expected | delta, expected)
            );
            prediction = progress.predict(system, model, 0, delta).unwrap();
            expected |= delta;
            assert_eq!((progress.completed, progress.active), (expected, expected));
        }
        prediction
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
    fn exchange_detects_order_dependent_predictions() {
        assert!(check_laws(Model::OrderDependent)
            .unwrap_err()
            .contains("Exchange"));
    }

    #[test]
    #[should_panic(expected = "atomic tick 1: unexpected completion or activation state")]
    fn compatible_offers_cannot_hide_an_incorrect_activation_mask() {
        replay(
            ("atomic", &[((3, 1), Some((3, 3)), Some(true))]),
            Model::OnActivation,
        );
    }

    #[test]
    #[should_panic(expected = "atomic tick 1: unexpected prediction versions")]
    fn correct_progress_and_availability_cannot_hide_wrong_prediction_versions() {
        // Both masks reach 3, but using only the API update (1) also predicts up.
        replay(
            ("atomic", &[((3, 3), Some((3, 3)), Some(true))]),
            Model::FirstActivationOnly,
        );
    }

    #[test]
    fn assuming_every_joint_completion_causes_an_outage_breaks_atomic_updates() {
        let result = regressions(|case| replay(case, Model::AlwaysLag));
        assert_eq!(result.unwrap_err(), "atomic: FalseAlarm(1)");
    }
}
