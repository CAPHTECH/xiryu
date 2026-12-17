//! Synthetic holdout written after the candidate in f7e2905.
use super::{replay, Case, Model, Outcome};

const CASES: [Case; 6] = [
    (
        "split-lag",
        &[
            ((1, 0), Some((1, 0)), Some(true)),
            ((2, 2), Some((3, 2)), Some(false)),
            ((0, 1), Some((3, 3)), Some(true)),
        ],
    ),
    (
        "bank-waits",
        &[
            ((2, 0), Some((2, 0)), Some(true)),
            ((1, 3), Some((3, 3)), Some(true)),
        ],
    ),
    (
        "isolated",
        &[
            ((4, 0), Some((4, 0)), Some(true)),
            ((0, 4), Some((4, 4)), Some(true)),
        ],
    ),
    (
        "bank-and-peer",
        &[
            ((6, 6), Some((6, 6)), Some(false)),
            ((1, 1), Some((7, 7)), Some(true)),
        ],
    ),
    (
        "probe-gap",
        &[
            ((1, 1), Some((1, 1)), Some(true)),
            ((2, 2), Some((3, 3)), None),
        ],
    ),
    (
        "repeat-upgrade",
        &[
            ((1, 1), Some((1, 1)), Some(true)),
            ((1, 0), None, Some(true)),
        ],
    ),
];

pub(super) fn report(model: Model) -> String {
    let (mut misses, mut alarms, mut missing, mut outside) = (0, 0, 0, 0);
    for case in CASES {
        let outcome = replay(case, model);
        println!("  {model:?} {}: {outcome:?}", case.0);
        match outcome {
            Outcome::Match => (),
            Outcome::Miss(_) => misses += 1,
            Outcome::FalseAlarm(_) => alarms += 1,
            Outcome::Missing(_) => missing += 1,
            Outcome::Outside(_) => outside += 1,
        }
    }
    let n = CASES.len();
    let unknown = missing + outside;
    format!("misses={misses}/{n}, false alarms={alarms}/{n}, unknown={unknown}/{n} (missing={missing}, outside={outside})")
}

#[test]
fn first_differences_and_unknowns_are_preserved() {
    use Outcome::*;
    assert_eq!(
        CASES.map(|case| replay(case, Model::OnCompletion)),
        [Miss(2), FalseAlarm(1), Match, Match, Missing(2), Outside(2)]
    );
    assert_eq!(
        CASES.map(|case| replay(case, Model::OnActivation)),
        [Match, Match, Match, Match, Missing(2), Outside(2)]
    );
}
