//! Two owners, interleaved atomic events and one optional completion barrier (#176).
use super::model::{atoms, has, safe, verify, State, System};
use std::collections::BTreeSet;
use xiryu_forge_rs::{
    cnf::{eval_ast, Spec},
    xry_parser::parse_xry_spec,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Scenario {
    PatchOnly,
    AuthOnly,
    Concurrent,
    Ordered,
}
use Scenario::*;

const PATCH: &str = "var started
var finished
init not started and not finished";
const PATCH_OPS: &str = "action patch_start: not started => next.started
action patch_finish: started and not finished => next.finished";
const AUTH: &str = "var retired
init not retired";

// An inactive owner has no actions. Automatic frames keep its initial state.
// Only the explicit synchronization policy restricts interleavings. The
// environment contracts below are obligations, never assumptions in guards.
fn compose(case: Scenario) -> String {
    let patch = if case == AuthOnly { "" } else { PATCH_OPS };
    let auth = match case {
        PatchOnly => "",
        Ordered => "action auth_retire: not retired and finished => next.retired",
        _ => "action auth_retire: not retired => next.retired",
    };
    format!("mode bmc\nsteps 3\n{PATCH}\n{AUTH}\n{patch}\n{auth}\nforbid started and not finished and retired\n")
}

#[derive(Clone, Debug, Eq, Ord, PartialEq, PartialOrd)]
struct Event {
    operation: String,
    client_new: bool, // client always offers old
    auth_old: bool,   // authentication service always offers new
    violation: bool,
}
type Trace = Vec<Event>;

// Evaluate both offers on the actual state, including the initial state.
// Every reachable post-state is also checked, even beyond a violation.
fn observe(spec: &Spec, state: State, op: &str) -> Result<Event, String> {
    let client_new = !has(state, 0) || has(state, 1);
    let auth_old = !has(state, 2);
    // Reuse the patch model's mandatory-link semantics. Its two version
    // bits select a protocol set, not the progress flags of the composition.
    let link = System {
        protocols: vec![[3, 1], [3, 2]],
        needs: vec![(0, 1)],
        before: vec![],
    };
    let versions = usize::from(!client_new) | (usize::from(!auth_old) << 1);
    let available = link.available(versions);
    if available != safe(spec, state) {
        return Err(format!("wrong availability mapping after {op}: client_new={client_new}, auth_old={auth_old}, available={available}"));
    }
    Ok(Event {
        operation: op.to_owned(),
        client_new,
        auth_old,
        violation: !available,
    })
}

// This fixture uses only Boolean variables, initial conditions, framed
// actions and a safety predicate. Enumerate actual parsed effects, including
// the other owner's frame, rather than inferring successors from event names.
fn traces(spec: &Spec, case: Scenario) -> Result<BTreeSet<Trace>, String> {
    if spec.num_atoms != 3
        || !spec
            .decls
            .iter()
            .map(|d| d.name.as_str())
            .eq(["started", "finished", "retired"])
        || !spec.rules.is_empty()
        || !spec.transitions.is_empty()
    {
        return Err("unexpected composition fragment".into());
    }
    let rows: Vec<_> = (0..8).map(|s| atoms(3, s)).collect();
    let initial: Vec<_> = (0..8)
        .filter(|&s| {
            spec.inits
                .iter()
                .all(|i| eval_ast(i, &rows[s], None, None).unwrap())
        })
        .collect();
    if initial != [0] {
        return Err(format!(
            "expected the unique dual-mode initial state, got {initial:?}"
        ));
    }
    let mut paths = BTreeSet::new();
    let mut todo = vec![(0, vec![observe(spec, 0, "init")?])];
    let goal = match case {
        PatchOnly => 3,
        AuthOnly => 4,
        _ => 7,
    };
    while let Some((s, path)) = todo.pop() {
        paths.insert(path.clone());
        if path.len() > spec.steps {
            if s != goal {
                return Err(format!("required operations incomplete at bound: {path:?}"));
            }
            continue;
        }
        let mut enabled = false;
        for action in &spec.actions {
            if !eval_ast(&action.guard, &rows[s], None, None)? {
                continue;
            }
            for (t, next) in rows.iter().enumerate() {
                if eval_ast(&action.effect, &rows[s], Some(next), None)? {
                    enabled = true;
                    let mut extended = path.clone();
                    extended.push(observe(spec, t, &action.name)?);
                    todo.push((t, extended));
                }
            }
        }
        if !enabled && s != goal {
            return Err(format!("required operations blocked after {path:?}"));
        }
    }
    Ok(paths)
}

// Independent flat reference. Each row fixes the action, published offers and
// business verdict. Include every prefix so matching only final states fails.
fn reference(case: Scenario) -> BTreeSet<Trace> {
    let init = ("init", true, true, false);
    let start = ("patch_start", false, true, false);
    let finish = ("patch_finish", true, true, false);
    let retire = ("auth_retire", true, false, false);
    let uninterrupted = vec![init, start, finish, retire];
    let runs = match case {
        PatchOnly => vec![vec![init, start, finish]],
        AuthOnly => vec![vec![init, retire]],
        Ordered => vec![uninterrupted],
        Concurrent => vec![
            uninterrupted,
            vec![
                init,
                start,
                ("auth_retire", false, false, true),
                ("patch_finish", true, false, false),
            ],
            vec![
                init,
                retire,
                ("patch_start", false, false, true),
                ("patch_finish", true, false, false),
            ],
        ],
    };
    let mut paths = BTreeSet::new();
    for run in runs {
        let mut path = Vec::new();
        for (op, client_new, auth_old, violation) in run {
            path.push(Event {
                operation: op.into(),
                client_new,
                auth_old,
                violation,
            });
            paths.insert(path.clone());
        }
    }
    paths
}

fn check(case: Scenario, spec: &Spec) -> Result<BTreeSet<Trace>, String> {
    let actual = traces(spec, case)?;
    let expected = reference(case);
    if let Some(path) = actual.symmetric_difference(&expected).next() {
        return Err(format!("{case:?}: observation mismatch {path:?}"));
    }
    Ok(actual)
}

// A native counterexample must match one complete violating prefix, not
// merely end in an incompatible configuration.
fn matches_witness(path: &[Event], states: &[State]) -> bool {
    let mut state = 0;
    path.len() == states.len()
        && path.iter().zip(states).all(|(event, &observed)| {
            state |= match event.operation.as_str() {
                "init" => 0,
                "patch_start" => 1,
                "patch_finish" => 2,
                "auth_retire" => 4,
                _ => return false,
            };
            state == observed
        })
}

pub fn run() -> Result<(), String> {
    for case in [PatchOnly, AuthOnly, Concurrent, Ordered] {
        let spec = parse_xry_spec(&compose(case))?;
        let paths = check(case, &spec)?;
        let bad: Vec<_> = paths
            .iter()
            .filter(|p| p.last().unwrap().violation)
            .collect();
        let native = verify(&spec)?;
        let agrees = match &native {
            None => bad.is_empty(),
            Some(states) => bad.iter().any(|path| matches_witness(path, states)),
        };
        if !agrees {
            return Err(format!(
                "{case:?}: native verdict disagrees with reachable traces"
            ));
        }
        println!(
            "{case:?}: {} prefixes, {} violating prefixes, native witness {native:?}",
            paths.len(),
            bad.len()
        );
        for path in bad {
            let ops = path
                .iter()
                .map(|e| e.operation.as_str())
                .collect::<Vec<_>>()
                .join(" -> ");
            let e = path.last().unwrap();
            println!(
                "  {ops}: patch requires old during update, auth requires new after retirement. \
                 client_new={}, auth_old={}. No common authentication method.",
                e.client_new, e.auth_old
            );
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn individual_and_ordered_checks_pass_but_both_overlaps_fail() {
        for (case, count, bad) in [
            (PatchOnly, 3, 0),
            (AuthOnly, 2, 0),
            (Concurrent, 9, 2),
            (Ordered, 4, 0),
        ] {
            let spec = parse_xry_spec(&compose(case)).unwrap();
            let paths = check(case, &spec).unwrap();
            assert_eq!(paths.len(), count);
            assert_eq!(
                paths.iter().filter(|p| p.last().unwrap().violation).count(),
                bad
            );
        }
    }
    #[test]
    fn witness_must_preserve_update_order_and_intermediate_states() {
        let bad: Vec<_> = reference(Concurrent)
            .into_iter()
            .filter(|p| p.last().unwrap().violation)
            .collect();
        for states in [[0, 1, 5], [0, 4, 5]] {
            assert!(bad.iter().any(|p| matches_witness(p, &states)));
        }
        assert!(!bad.iter().any(|p| matches_witness(p, &[0, 3, 5])));
    }

    #[test]
    fn missing_barrier_and_wrong_observation_are_detected() {
        let missing = compose(Ordered).replace("not retired and finished", "not retired");
        let wrong =
            compose(Concurrent).replace("forbid started and not finished", "forbid finished");
        for (case, src, why) in [
            (Ordered, missing, "observation mismatch"),
            (Concurrent, wrong, "wrong availability mapping"),
        ] {
            assert!(check(case, &parse_xry_spec(&src).unwrap())
                .unwrap_err()
                .contains(why));
        }
    }
    #[test]
    fn other_owner_cannot_silently_change_during_a_patch() {
        // Both methods are still compatible at finish. The final verdict alone
        // cannot distinguish this unauthorized retirement from an honest finish.
        let cross_write =
            compose(Ordered).replace("=> next.finished", "=> next.finished and next.retired");
        let spec = parse_xry_spec(&cross_write).unwrap();
        assert!(check(Ordered, &spec)
            .unwrap_err()
            .contains("observation mismatch"));
    }

    #[test]
    fn contradictory_initial_state_and_circular_wait_do_not_pass_vacuously() {
        let impossible = compose(Ordered) + "init retired\n";
        let wait = compose(Ordered).replace("not started =>", "not started and retired =>");
        for (src, why) in [(impossible, "initial state"), (wait, "operations blocked")] {
            assert!(check(Ordered, &parse_xry_spec(&src).unwrap())
                .unwrap_err()
                .contains(why));
        }
    }
}
