//! #482. Oracle and measurement scope in research/compositional/PROTOCOL.md.
use super::*;
use std::time::Instant;

const BUDGET: Limits = Limits {
    depth: 32,
    tuples: 30_000,
};

fn rings(n: usize) -> Product {
    // Same four phases and required labels as research/composition-limits.
    let domains = (0..n)
        .map(|i| Domain {
            name: format!("c{i}"),
            states: 4,
            initial: vec![0],
            public: [("state".into(), (0..4).map(Value::Int).collect())].into(),
            actions: (0..4)
                .map(|phase| Action {
                    name: format!("advance{phase}"),
                    edges: vec![(phase, (phase + 1) % 4)],
                    required: true,
                    ..Default::default()
                })
                .collect(),
        })
        .collect();
    Product {
        domains,
        ..Default::default()
    }
}

fn full(n: usize) {
    let p = rings(n);
    let start = Instant::now();
    let r = p.graph_report(BUDGET).unwrap();
    println!(
        "graph n={n} work={} ns={}",
        r.states,
        start.elapsed().as_nanos()
    );
    assert_eq!(r.status, Status::Complete);
    assert!(r.safe());
    // Q2: all phase tuples, one outgoing edge per component and tuple.
    assert_eq!(r.states, 4usize.pow(n as u32));
    assert_eq!(r.prefixes.len(), 1 + n * r.states);
    for trace in &r.prefixes {
        p.replay(trace).unwrap();
    }
}

fn local(n: usize) {
    let p = rings(n);
    let mut cache = Cache::default();
    let start = Instant::now();
    let r = cache.check(&p, BUDGET).unwrap();
    println!(
        "local n={n} work={} ns={}",
        r.states,
        start.elapsed().as_nanos()
    );
    assert!(r.safe() && r.fallback.is_none() && r.reused.is_empty());
    // Q1: no guard provider or synchronization partner to add.
    let jobs: Vec<_> = p
        .domains
        .iter()
        .map(|d| Obligation::Enabled(d.name.clone()))
        .collect();
    assert_eq!(r.checked, jobs);
    assert_eq!(r.states, 4 * n);
}

#[test]
fn independent_pairs() {
    full(2);
    local(2);
}

#[test]
fn dependent_and_incomplete_products() {
    // Q3: a guard on c0 cannot hold at the only phase where its joint
    // operation with c1 can fire. Solo checks would miss the blockage.
    let mut p = rings(2);
    p.sync
        .push(vec!["c0.advance0".into(), "c1.advance0".into()]);
    p.domains[0].actions[0]
        .guard
        .push(("c1.state".into(), Value::Int(1)));
    let mut missing = rings(2);
    missing.domains[0].actions[3].edges.clear();
    // c1 can keep cycling. The graph exhausts states, but the fallback
    // enumerates histories and cannot certify blockage within this budget.
    let graph = missing.graph_report(BUDGET).unwrap();
    let result = Cache::default().check(&missing, BUDGET).unwrap();
    assert!(!graph.safe() && !result.safe());
    assert_eq!(graph.status, Status::Blocked(vec!["c0.advance3".into()]));
    assert_eq!(result.fallback.unwrap().status, Status::TupleLimit);
    // Stop both rings so both searches can finish.
    missing.domains[1].actions[3].edges.clear();
    let mut empty = rings(2);
    empty.domains[0].initial.clear();
    for (model, limits) in [
        (&p, BUDGET),
        (&missing, BUDGET),
        (&empty, BUDGET),
        (
            &rings(2),
            Limits {
                tuples: 1,
                ..BUDGET
            },
        ),
    ] {
        let graph = model.graph_report(limits).unwrap();
        let result = Cache::default().check(model, limits).unwrap();
        assert!(!graph.safe() && !result.safe());
        assert_eq!(result.fallback.unwrap().status, graph.status);
    }
    assert_eq!(p.graph_report(BUDGET).unwrap().states, 1);
    assert!(
        matches!(p.graph_report(BUDGET).unwrap().status, Status::Blocked(actions) if actions.len()==8)
    );
    assert_eq!(
        missing.graph_report(BUDGET).unwrap().status,
        Status::Blocked(vec!["c0.advance3".into(), "c1.advance3".into()])
    );
    assert_eq!(
        empty.graph_report(BUDGET).unwrap().status,
        Status::ContradictoryInitial
    );
    assert_eq!(
        rings(2)
            .graph_report(Limits {
                tuples: 1,
                ..BUDGET
            })
            .unwrap()
            .status,
        Status::TupleLimit
    );
}

#[test]
fn replay_projected_failure() {
    let mut p = rings(2);
    p.rules.push(Rule {
        name: "phase two".into(),
        kind: Kind::Guarantee("c0".into()),
        forbidden: vec![("c0.state".into(), Value::Int(2))],
    });
    // Two increments are necessary and sufficient, c1 may stay idle.
    let graph = p.graph_report(BUDGET).unwrap();
    assert_eq!(graph.status, Status::Complete);
    let r = Cache::default().check(&p, BUDGET).unwrap();
    assert!(!graph.safe() && !r.safe());
    let witness = r.counterexample("phase two").unwrap();
    assert_eq!(witness.len(), 3);
    assert!(r.lifted.contains(witness));
    assert!(graph.prefixes.contains(witness));
    p.replay(witness).unwrap();
}

// Opt into the larger products by running the release suite. The measurement
// runner selects each test in a fresh process to isolate peak memory.
#[cfg(not(debug_assertions))]
mod scale {
    use super::*;

    fn measure(check: fn(usize), n: usize) {
        check(n);
        // Read the post-exec high water mark in the test process. The Linux
        // measurement script requires this line, ordinary Rust tests do not.
        if let Ok(status) = std::fs::read_to_string("/proc/self/status") {
            if let Some(peak) = status.lines().find(|line| line.starts_with("VmHWM:")) {
                println!("{peak}");
            }
        }
    }

    #[test]
    fn graph2() {
        measure(full, 2);
    }
    #[test]
    fn graph4() {
        measure(full, 4);
    }
    #[test]
    fn graph6() {
        measure(full, 6);
    }
    #[test]
    fn local2() {
        measure(local, 2);
    }
    #[test]
    fn local4() {
        measure(local, 4);
    }
    #[test]
    fn local6() {
        measure(local, 6);
    }

    #[test]
    fn separate_budgets() {
        let p = rings(6);
        let limits = Limits {
            tuples: 10_000,
            ..BUDGET
        };
        let graph = p.graph_report(limits).unwrap();
        assert_eq!(graph.status, Status::TupleLimit);
        assert!(!graph.safe());
        let r = Cache::default().check(&p, limits).unwrap();
        assert!(r.safe() && r.fallback.is_none());
    }
}
