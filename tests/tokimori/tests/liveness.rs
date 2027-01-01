//! Check F(s2) and G(trigger -> F(s2)) on total graphs without fairness.
mod common;

use common::{compile, explore, replay, total_graphs, INEVITABLE, RESPONSE};
use tokimori::{atom, check, check_response, find_state, Verdict};

fn compare(rows: [u8; 3], property: &str, trigger: Option<usize>) -> (&'static str, bool) {
    let model = compile(rows, "", property);
    let reachable = [0, 1, 2].map(|p| find_state(&model, p).unwrap().is_some());
    let triggered = trigger.is_none_or(|p| reachable[p]);
    let verdict = match trigger {
        None => check(&model, &atom(2).eventually()).unwrap(),
        Some(p) => {
            let report = check_response(&model, p, 2).unwrap();
            assert_eq!(report.trigger_path.is_some(), triggered, "{rows:?}");
            if let Some(path) = report.trigger_path {
                path.replay(&model).unwrap();
                assert_eq!(path.states.last(), Some(&p));
            }
            report.verdict
        }
    };
    let expected = match &verdict {
        Verdict::Holds => "VERIFIED",
        Verdict::Violated(witness) => {
            assert!(triggered);
            replay(&model, witness, trigger);
            "VIOLATION"
        }
    };
    let result = explore(&model);
    assert_eq!(
        result.status, expected,
        "{property}, rows={rows:?}, {verdict:?}"
    );
    assert_eq!(
        result.states,
        reachable.into_iter().filter(|&r| r).count(),
        "{rows:?}"
    );
    (result.status, triggered)
}

#[test]
fn three_state_total_graphs() {
    let mut inevitable = 0;
    let mut responses = 0;
    let mut unreachable = 0;
    for rows in total_graphs() {
        let (goal, _) = compare(rows, INEVITABLE, None);
        let (response, triggered) = compare(rows, RESPONSE, Some(1));
        inevitable += usize::from(goal == "VERIFIED");
        responses += usize::from(response == "VERIFIED");
        unreachable += usize::from(!triggered);
    }
    // Independent cycle enumeration in Tokimori v0.6.0 tools/check_state_machine.py.
    assert_eq!((inevitable, responses, unreachable), (63, 135, 91));
}

#[test]
fn response_controls() {
    // s0 -> s1 -> s2 -> s2. Adding just s1 -> s1 permits indefinite delay.
    assert_eq!(compare([2, 4, 4], RESPONSE, Some(1)), ("VERIFIED", true));
    assert_eq!(compare([2, 6, 4], RESPONSE, Some(1)), ("VIOLATION", true));
    assert_eq!(compare([1, 4, 4], RESPONSE, Some(1)), ("VERIFIED", false));
    // A single visit to s2 discharges its own obligation immediately.
    assert_eq!(
        compare([4, 2, 2], "leads_to state == s2 -> state == s2", Some(2)),
        ("VERIFIED", true)
    );
}
