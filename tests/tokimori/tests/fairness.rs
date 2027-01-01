//! Compare only runs satisfying the declared fairness constraint.
mod common;

use common::{compile, explore, replay, total_graphs, INEVITABLE, RESPONSE};
use tokimori::{atom, check_fair, FairVerdict, Fairness, Step};

const JUSTICE: &str = "fair state == s1";
const WEAK: &str = "weak_fair t12";
const WEAK_LOOP: &str = "weak_fair t11";
const STRONG: &str = "strong_fair t12";

fn compare(rows: [u8; 3], directive: &str, property: &str, trigger: Option<usize>) -> &'static str {
    let model = compile(rows, directive, property);
    let action = |label: &str| {
        model
            .0
            .transitions
            .iter()
            .position(|t| t.label == label)
            .unwrap()
    };
    let assumption = match directive {
        JUSTICE => Fairness::Justice(1),
        WEAK => Fairness::Weak(action("t12")),
        WEAK_LOOP => Fairness::Weak(action("t11")),
        STRONG => Fairness::Strong(action("t12")),
        _ => panic!("unknown fairness directive {directive}"),
    };
    let formula = match trigger {
        None => atom(2).eventually(),
        Some(p) => atom(p).implies(atom(2).eventually()).globally(),
    };
    let verdict = check_fair(&model, &formula, std::slice::from_ref(&assumption)).unwrap();
    let expected = match &verdict {
        FairVerdict::Holds => "VERIFIED",
        FairVerdict::NoFairExecutions => "VACUOUS",
        FairVerdict::Violated(witness) => {
            replay(&model, witness, trigger);
            let cycle = &witness.path.states[witness.loop_start..witness.path.steps.len()];
            let steps = &witness.path.steps[witness.loop_start..];
            // Both t11 and t12 are enabled exactly at s1. Include the closing action exactly once.
            match assumption {
                Fairness::Justice(s) => assert!(cycle.contains(&s)),
                Fairness::Weak(action) => {
                    assert!(cycle.iter().any(|&s| s != 1) || steps.contains(&Step::Action(action)))
                }
                Fairness::Strong(action) => {
                    assert!(!cycle.contains(&1) || steps.contains(&Step::Action(action)))
                }
            }
            "VIOLATION"
        }
    };
    let result = explore(&model);
    assert_eq!(
        result.status, expected,
        "{directive}, {property}, rows={rows:?}, {verdict:?}"
    );
    result.status
}

#[test]
fn three_state_fair_graphs() {
    let mut checked = 0;
    for rows in total_graphs() {
        for (property, trigger) in [(INEVITABLE, None), (RESPONSE, Some(1))] {
            compare(rows, JUSTICE, property, trigger);
            checked += 1;
            // Only declare fairness for an action that exists in this graph.
            if rows[1] & (1 << 2) != 0 {
                compare(rows, WEAK, property, trigger);
                compare(rows, STRONG, property, trigger);
                checked += 2;
            }
        }
    }
    assert_eq!(checked, 1470);
}

#[test]
fn intermittent_enablement_and_impossible_justice() {
    // Alternating s0 and s1 enables t12 infinitely often but never continuously.
    assert_eq!(compare([2, 5, 4], WEAK, INEVITABLE, None), "VIOLATION");
    assert_eq!(compare([2, 5, 4], STRONG, INEVITABLE, None), "VERIFIED");
    // s1 is reachable once, but no cycle visits it.
    assert_eq!(compare([2, 4, 4], JUSTICE, RESPONSE, Some(1)), "VACUOUS");
}

#[test]
fn weak_fair_action_taken_in_cycle() {
    // Repeating t11 at s1 satisfies weak fairness by taking the continuously
    // enabled action. This fair run never reaches s2, even though t12 is available.
    assert_eq!(compare([2, 6, 4], WEAK_LOOP, INEVITABLE, None), "VIOLATION");
}
