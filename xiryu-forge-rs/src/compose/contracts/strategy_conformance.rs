use super::strategy_spec::{Reduction, Strategy};
use super::*;
use Value::Bool;

const BUDGET: Limits = Limits {
    depth: 8,
    tuples: 256,
};

fn switches() -> Product {
    let domains = ["a", "b", "c", "idle"]
        .into_iter()
        .map(|name| Domain {
            name: name.into(),
            states: 2,
            initial: vec![0],
            public: [("on".into(), vec![Bool(false), Bool(true)])].into(),
            actions: vec![Action {
                name: "start".into(),
                edges: vec![(0, 1)],
                required: name == "a",
                ..Default::default()
            }],
        })
        .collect();
    Product {
        domains,
        ..Default::default()
    }
}

#[test]
fn validate_omitted_owners_and_their_initials() {
    // Q1: even an unobserved owner must be valid and have an admissible start.
    let mut p = switches();
    p.domains[3].actions[0]
        .guard
        .push(("absent.on".into(), Bool(true)));
    assert_eq!(
        reduce(&p, BUDGET).unwrap_err(),
        p.graph_report(BUDGET).unwrap_err()
    );
    let mut p = switches();
    p.initial.push(("idle.on".into(), Bool(true)));
    assert_eq!(reduce(&p, BUDGET).unwrap(), None);
    p.domains[3].initial.push(1);
    assert_eq!(reduce(&p, BUDGET).unwrap().unwrap().checked_states, 2);
}

#[test]
fn require_coverage_of_every_obligation() {
    let mut p = switches();
    p.domains[1].actions[0].required = true;
    // Q2: two independently enabled actions, each with off and on reachable.
    assert_eq!(
        reduce(&p, BUDGET).unwrap(),
        Some(Reduction {
            strategy: Strategy::Local,
            checked_states: 4,
            required_actions: 2,
        })
    );
    p.domains[1].actions[0].edges.clear();
    assert_eq!(reduce(&p, BUDGET).unwrap(), None);
    // Q1: a forbidden initial observation cannot be ignored.
    let mut p = switches();
    p.rules.push(Rule {
        name: "bad".into(),
        kind: Kind::Safety,
        forbidden: vec![],
    });
    assert_eq!(reduce(&p, BUDGET).unwrap(), None);
    p.rules.clear();
    p.domains[0].actions[0].required = false;
    assert_eq!(reduce(&p, BUDGET).unwrap(), None);
}

#[test]
fn guard_and_sync_closure_is_transitive() {
    let mut p = switches();
    p.domains[0].actions[0]
        .guard
        .push(("b.on".into(), Bool(true)));
    p.sync.push(vec!["b.start".into(), "c.start".into()]);
    // Q2: initial, b+c, then a. Idle is independent of this contract.
    assert_eq!(
        reduce(&p, BUDGET).unwrap(),
        Some(Reduction {
            strategy: Strategy::Contracts,
            checked_states: 3,
            required_actions: 1,
        })
    );
    let mut all = p.clone();
    all.domains.pop();
    assert_eq!(reduce(&all, BUDGET).unwrap(), None);
    p.domains[2].actions[0].edges.clear();
    assert!(!p.graph_report(BUDGET).unwrap().safe());
    assert_eq!(reduce(&p, BUDGET).unwrap(), None);
}

#[test]
fn never_promote_a_cutoff() {
    let p = switches();
    // Q3: an initial tuple consumes the first candidate. Firing consumes another.
    for limits in [
        Limits { depth: 0, ..BUDGET },
        Limits {
            tuples: 1,
            ..BUDGET
        },
    ] {
        assert_eq!(reduce(&p, limits).unwrap(), None);
    }
    let limits = Limits {
        depth: 1,
        tuples: 2,
    };
    assert_eq!(p.graph_report(limits).unwrap().status, Status::TupleLimit);
    assert!(reduce(&p, limits).unwrap().is_some());
}

#[test]
fn every_pair_of_boolean_relations_matches_full_reachability() {
    // Q2-Q3: independent oracle is the complete graph, including loops and
    // nondeterministic steps. A blocked owner must trigger fallback.
    for bits in 0..256 {
        let mut p = switches();
        p.domains.truncate(2);
        for (i, domain) in p.domains.iter_mut().enumerate() {
            let a = &mut domain.actions[0];
            a.required = true;
            a.edges = (0..4)
                .filter(|k| bits & (1 << (4 * i + k)) != 0)
                .map(|k| (k / 2, k % 2))
                .collect();
        }
        let full = p.graph_report(BUDGET).unwrap();
        assert!(matches!(full.status, Status::Complete | Status::Blocked(_)));
        assert_eq!(reduce(&p, BUDGET).unwrap().is_some(), full.safe(), "{bits}");
    }
}
