use super::observation_spec::{Frame, Observation, OnlyIn};
use super::suggestion_impl::suggest_observations;
use super::suggestion_spec::Suggestion;
use super::Value;
use std::collections::{BTreeMap, BTreeSet};

fn names<const N: usize>(items: [&str; N]) -> BTreeSet<String> {
    items.map(String::from).into()
}

fn frame(actions: &[&str]) -> Frame {
    Frame {
        actions: actions.iter().map(|s| s.to_string()).collect(),
        state: BTreeMap::from([("v.n".into(), Value::Int(0))]),
        refused: false,
    }
}

#[test]
fn terminal_base_needs_no_comparisons() {
    // [Q1] Base results take precedence even with no candidate budget.
    for (base, expected) in [
        (
            Observation::Different(OnlyIn::Old, vec![frame(&[])]),
            Suggestion::AlreadyDifferent,
        ),
        (Observation::ProductLimit, Suggestion::ProductLimit),
        (Observation::PairLimit, Suggestion::PairLimit),
    ] {
        assert_eq!(
            suggest_observations(&base, &names(["v"]), &names(["a", "v"]), 0, |_| {
                panic!("[Q1] terminal base")
            }),
            expected
        );
    }
}

#[test]
fn singleton_wins_over_lexicographically_earlier_pair() {
    // [Q2-Q3] Both {a,b} and {c} distinguish. Keep both original owners.
    let owners = names(["v", "w"]);
    let available = names(["a", "b", "c", "v", "w"]);
    let mut calls = vec![];
    let result = suggest_observations(&Observation::Equivalent, &owners, &available, 3, |set| {
        calls.push(set.clone());
        if set.contains("c") {
            Observation::Different(OnlyIn::Old, vec![frame(&[]), frame(&["c.tick"])])
        } else if set.contains("a") && set.contains("b") {
            Observation::Different(OnlyIn::Old, vec![frame(&[]), frame(&["a.go", "b.go"])])
        } else {
            Observation::Equivalent
        }
    });
    assert_eq!(calls, ["a", "b", "c"].map(|s| names([s, "v", "w"])));
    assert_eq!(
        result,
        Suggestion::Found(
            names(["c"]),
            OnlyIn::Old,
            vec![frame(&[]), frame(&["c.tick"])]
        )
    );
}

#[test]
fn first_tied_pair_keeps_the_entire_history() {
    // [Q2-Q3] {a,d} precedes {b,c}. The shortest witness is for the union.
    let witness = vec![frame(&[]), frame(&["a.go", "d.fire"])];
    let mut calls = vec![];
    let result = suggest_observations(
        &Observation::Equivalent,
        &names(["v"]),
        &names(["a", "b", "c", "d", "v"]),
        15,
        |set| {
            calls.push(set.clone());
            if set.contains("a") && set.contains("d") {
                Observation::Different(OnlyIn::Model, witness.clone())
            } else if set.contains("b") && set.contains("c") {
                Observation::Different(OnlyIn::Old, vec![frame(&[]), frame(&["b.go", "c.go"])])
            } else {
                Observation::Equivalent
            }
        },
    );
    assert_eq!(
        calls,
        [
            names(["a", "v"]),
            names(["b", "v"]),
            names(["c", "v"]),
            names(["d", "v"]),
            names(["a", "b", "v"]),
            names(["a", "c", "v"]),
            names(["a", "d", "v"])
        ]
    );
    assert_eq!(
        result,
        Suggestion::Found(names(["a", "d"]), OnlyIn::Model, witness)
    );
}

#[test]
fn first_incomplete_candidate_stops_search() {
    // [Q3] A cutoff precludes a minimality claim, even with spare slots.
    for (cutoff, expected) in [
        (Observation::ProductLimit, Suggestion::ProductLimit),
        (Observation::PairLimit, Suggestion::PairLimit),
    ] {
        let mut answers = [Observation::Equivalent, cutoff].into_iter();
        let result = suggest_observations(
            &Observation::Equivalent,
            &names(["v"]),
            &names(["a", "b", "v"]),
            3,
            |_| answers.next().expect("[Q3] stop on cutoff"),
        );
        assert_eq!(result, expected);
    }
}

#[test]
fn exhaustion_and_budget_boundaries() {
    // [Q2-Q3] Three extra owners give seven candidates, including their triple.
    let owners = names(["v"]);
    let all = names(["v", "x", "y", "z"]);
    for (available, cap, expected) in [
        (&owners, 0, Suggestion::None),
        (&all, 0, Suggestion::CandidateLimit),
        (&all, 6, Suggestion::CandidateLimit),
        (&all, 7, Suggestion::None),
    ] {
        let mut calls = 0;
        let result =
            suggest_observations(&Observation::Equivalent, &owners, available, cap, |_| {
                calls += 1;
                Observation::Equivalent
            });
        assert_eq!((result, calls), (expected, cap));
    }
}

#[test]
fn small_budget_with_more_than_a_word_of_extra_owners() {
    // [Q2-Q3] A single comparison is enough to reach this cutoff.
    let mut available = names(["v"]);
    available.extend((0..100).map(|i| format!("extra{i}")));
    let mut calls = vec![];
    let result = suggest_observations(
        &Observation::Equivalent,
        &names(["v"]),
        &available,
        1,
        |set| {
            calls.push(set.clone());
            Observation::Equivalent
        },
    );
    assert_eq!(calls, [names(["extra0", "v"])]);
    assert_eq!(result, Suggestion::CandidateLimit);
}
