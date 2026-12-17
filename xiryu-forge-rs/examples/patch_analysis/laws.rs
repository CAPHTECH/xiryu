//! Metamorphic checks. Expected relations do not call either implementation.
use super::model::*;
use xiryu_forge_rs::cnf::eval_ast;

#[derive(Debug, PartialEq)]
struct Observation {
    versions: State,
    available: bool,
}

fn observe(m: &System, ops: &[usize]) -> Observation {
    let spec = m.spec(m.size());
    assert!(agrees(m, &spec), "translation mismatch {m:?}");
    let mut state = 0;
    for &i in ops {
        let next = state | (1 << i);
        let action = &spec.actions[i];
        let s = atoms(m.size(), state);
        let t = atoms(m.size(), next);
        assert!(m.enabled(state, i));
        assert!(eval_ast(&action.guard, &s, None, None).unwrap());
        assert!(eval_ast(&action.effect, &s, Some(&t), None).unwrap());
        state = next;
    }
    let available = safe(&spec, state);
    assert_eq!(
        available,
        m.available(state),
        "translation mismatch {m:?} {ops:?}"
    );
    Observation {
        versions: state,
        available,
    }
}

#[derive(Clone, Copy, Debug)]
enum Law {
    Isolation,
    Extension,
    Exchange,
}

fn check(
    law: Law,
    original: &System,
    observe: impl Fn(&System, &[usize]) -> Observation,
) -> Result<bool, String> {
    let mut changed = original.clone();
    let (left, right) = match law {
        Law::Isolation => {
            // The fixture has two disjoint device groups. No shared resources in this domain.
            if original.needs.iter().any(|&(a, b)| (a < 2) != (b < 2)) || !original.enabled(0, 2) {
                return Ok(false);
            }
            (vec![], vec![2])
        }
        Law::Extension => {
            if original.protocols[0][0] & original.protocols[1][0] == 0 {
                return Ok(false);
            }
            changed.protocols[0][0] |= 4;
            (vec![], vec![])
        }
        Law::Exchange => {
            if !original.enabled(0, 0) || !original.enabled(0, 2) {
                return Ok(false);
            }
            (vec![0, 2], vec![2, 0])
        }
    };
    let a = observe(original, &left);
    let b = observe(&changed, &right);
    let ok = match law {
        Law::Isolation => a.available == b.available,
        Law::Extension => a.available && b.available,
        Law::Exchange => a == b,
    };
    if !ok {
        return Err(format!(
            "{law:?}: {original:?} {left:?} -> {a:?}; {changed:?} {right:?} -> {b:?}"
        ));
    }
    Ok(true)
}

pub fn run() -> Result<(), String> {
    run_with(observe)
}

pub(super) fn check_replay(
    predict: impl Fn(&System, &[usize]) -> (State, bool),
) -> Result<(), String> {
    run_with(|system, ops| {
        let (state, available) = predict(system, ops);
        let expected = observe(system, ops);
        assert_eq!(state, expected.versions);
        Observation {
            versions: state,
            available,
        }
    })
}

fn run_with(observe: impl Fn(&System, &[usize]) -> Observation) -> Result<(), String> {
    for law in [Law::Isolation, Law::Extension, Law::Exchange] {
        if !check(law, &bank(), &observe)? {
            return Err(format!("no applicable input for {law:?}"));
        }
        println!("{law:?} passed (1 applicable pair)");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn relations_hold() {
        run().unwrap()
    }
    #[test]
    fn inapplicable_is_not_evidence() {
        let mut m = bank();
        m.needs.push((0, 2));
        m.protocols[0][0] = 2;
        m.before.push((0, 2));
        for law in [Law::Isolation, Law::Extension, Law::Exchange] {
            assert_eq!(check(law, &m, observe), Ok(false));
        }
    }
    #[test]
    fn common_mode_faults_escape_agreement_but_break_laws() {
        for law in [Law::Isolation, Law::Extension, Law::Exchange] {
            let error = check(law, &bank(), |input, ops| {
                // Both consumers are fed the same mistaken domain interpretation.
                let mut m = input.clone();
                match law {
                    Law::Isolation => {
                        m.needs.push((0, 2));
                        m.protocols[2][1] = 2;
                    }
                    Law::Extension => {
                        // Only the highest protocol is offered, even with a common lower one.
                        let p = m.protocols[0][0];
                        m.protocols[0][0] = 1 << (7 - p.leading_zeros());
                    }
                    Law::Exchange => {
                        // A batch processor silently drops all but the last update.
                        return observe(&m, &ops[ops.len() - 1..]);
                    }
                }
                observe(&m, ops)
            })
            .unwrap_err();
            println!("{error}");
            assert!(error.contains("Observation") && error.contains("System"));
        }
    }
}
