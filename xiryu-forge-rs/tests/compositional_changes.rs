//! Persistent checks for the change sequence in research/compositional/changes.md.
use std::time::{Duration, Instant};
use xiryu_forge_rs::compose::{
    contracts::{Assessment, Cache, Failure, Obligation, Obligation::*},
    Action, Domain, Kind, Limits, Product, Report, Rule, Status,
    Value::Bool,
};

const LIMITS: Limits = Limits {
    depth: 8,
    tuples: 1024,
};

// [Q1] A grants permission; B signs; C publishes in sync with D's notification.
// E records an independent event. A and E reserve a third private state.
fn publication() -> Product {
    let mut p = Product::default();
    for (name, guard) in [
        ("a", None),
        ("b", Some("a")),
        ("c", Some("b")),
        ("d", None),
        ("e", None),
    ] {
        let mut done = vec![Bool(false), Bool(true)];
        if name == "a" || name == "e" {
            done.push(Bool(name == "e"));
        }
        p.domains.push(Domain {
            name: name.into(),
            states: done.len(),
            initial: vec![0],
            public: [("done".into(), done)].into(),
            actions: vec![Action {
                name: "go".into(),
                guard: guard.map_or_else(Vec::new, |owner| {
                    vec![(format!("{owner}.done"), Bool(true))]
                }),
                edges: vec![(0, 1)],
                required: true,
            }],
        });
    }
    p.sync = vec![vec!["c.go".into(), "d.go".into()]];
    // [Q2] C and D each assume the other respects permission.
    let without_permission = |name: &str, kind, owner| Rule {
        name: name.into(),
        kind,
        forbidden: vec![
            (format!("{owner}.done"), Bool(true)),
            ("a.done".into(), Bool(false)),
        ],
    };
    p.rules = vec![
        without_permission("assume-d", Kind::Assumption("c".into()), "d"),
        without_permission("promise-c", Kind::Guarantee("c".into()), "c"),
        without_permission("assume-c", Kind::Assumption("d".into()), "c"),
        without_permission("promise-d", Kind::Guarantee("d".into()), "d"),
        without_permission("published", Kind::Safety, "c"),
    ];
    p
}

fn compare(p: &Product, full: &Report, a: &Assessment) {
    assert_eq!(full.safe(), a.safe());
    for rule in &p.rules {
        let failure = full.prefixes.iter().any(|path| {
            path.last()
                .unwrap()
                .violations
                .iter()
                .any(|(_, name)| *name == rule.name)
        });
        let witness = a.counterexample(&rule.name);
        assert_eq!(witness.is_some(), failure, "{}", rule.name);
        if let Some(trace) = witness {
            p.replay(trace).unwrap();
            assert!(full.prefixes.contains(trace));
        }
    }
}

#[test]
fn simultaneous_failures_do_not_validate_circular_promises() {
    let mut p = publication();
    p.domains[0].actions.push(revocation());
    let full = p.check(LIMITS).unwrap();
    assert_eq!(full.status, Status::Complete);
    let a = Cache::default().check(&p, LIMITS).unwrap();
    // Both implications hold vacuously at the failure, but neither premise does.
    assert_eq!(
        a.failures,
        [
            Failure::Environment("c".into()),
            Failure::Environment("d".into())
        ]
    );
    compare(&p, &full, &a);
    let trace = a.counterexample("published").unwrap();
    assert_eq!(trace.len(), 5); // A, B, C+D and revoke, in a permitted order.
    assert_eq!(trace.last().unwrap().violations.len(), 5);
}

#[test]
fn missing_guarantee_needs_full_search_not_a_spurious_witness() {
    let mut p = publication();
    p.rules.retain(|r| r.name != "promise-c");
    let full = p.check(LIMITS).unwrap();
    assert!(full.safe());
    let a = Cache::default().check(&p, LIMITS).unwrap();
    assert_eq!(
        a.failures,
        [Failure::InsufficientGuarantees("published".into())]
    );
    assert!(a.fallback.as_ref().unwrap().safe());
    compare(&p, &full, &a);
}

fn revocation() -> Action {
    Action {
        name: "revoke".into(),
        required: true,
        edges: vec![(1, 2)],
        ..Default::default()
    }
}

struct Case {
    label: &'static str,
    product: Product,
    limits: Limits,
    fresh: Vec<Obligation>,
}

fn revisions() -> Vec<Case> {
    // [Q3] #183 retains successful obligations only from the preceding generation.
    let environments = vec![Environment("c".into()), Environment("d".into())];
    let mut joint = environments.clone();
    joint.extend([
        Local("c".into()),
        Local("d".into()),
        Enabled("c".into()),
        Enabled("d".into()),
    ]);
    let mut transitive = joint.clone();
    transitive.extend([Enabled("a".into()), Enabled("b".into())]);
    let mut all = transitive.clone();
    all.extend([Enabled("e".into()), Business("published".into())]);

    let mut cases = Vec::new();
    let mut add = |label, p: &Product, fresh| {
        cases.push(Case {
            label,
            product: p.clone(),
            limits: if label == "cutoff" {
                Limits { depth: 0, ..LIMITS }
            } else {
                LIMITS
            },
            fresh,
        })
    };
    let mut p = publication();
    add("start", &p, all.clone());
    add("unchanged", &p, vec![]);
    p.domains[4].actions[0].edges = vec![(0, 2)];
    add("local", &p, vec![Enabled("e".into())]);
    p.domains[0].actions.push(revocation());
    add("revoke", &p, transitive.clone());
    add("repeat", &p, environments);
    p.domains[0].actions.pop();
    add("restore", &p, transitive);
    let sync = std::mem::take(&mut p.sync);
    add("separate", &p, joint.clone());
    p.sync = sync;
    add("rejoin", &p, joint);
    add("cutoff", &p, all.clone());
    add("resume", &p, all);
    cases
}

#[test]
fn revision_sequence_matches_full_and_cold() {
    let mut cache = Cache::default();
    for case in revisions() {
        let p = &case.product;
        let full = p.check(case.limits).unwrap();
        let cold = Cache::default().check(p, case.limits).unwrap();
        let warm = cache.check(p, case.limits).unwrap();
        assert_eq!(cold.checked.len(), 10);
        assert!(cold.reused.is_empty());
        let mut checked = warm.checked.clone();
        checked.sort();
        let mut expected = case.fresh;
        expected.sort();
        assert_eq!(checked, expected, "{}", case.label);
        let reusable: Vec<_> = cold
            .checked
            .iter()
            .filter(|o| !checked.contains(o))
            .cloned()
            .collect();
        assert_eq!(warm.reused, reusable);
        assert_eq!(warm.failures, cold.failures);
        if case.label == "cutoff" {
            assert_eq!(full.status, Status::DepthLimit);
            for a in [&cold, &warm] {
                assert_eq!(a.fallback.as_ref().unwrap().status, Status::DepthLimit);
                assert!(!a.safe());
            }
        } else {
            assert_eq!(full.status, Status::Complete);
            assert_eq!(
                full.safe(),
                !matches!(case.label, "revoke" | "repeat" | "separate")
            );
            compare(p, &full, &warm);
            compare(p, &full, &cold);
            if case.label == "separate" {
                // D can notify immediately without C's guard when sync is removed.
                assert_eq!(warm.counterexample("promise-d").unwrap().len(), 2);
                assert!(warm.counterexample("published").is_none());
            }
        }
    }
}

// Keep measurement separate from correctness. One complete sequence per cache.
#[test]
fn report_costs() {
    let cases = revisions();
    let mut times = vec![[Duration::ZERO; 3]; cases.len()];
    let rounds = if cfg!(debug_assertions) { 1 } else { 100 };
    for round in 0..rounds {
        let mut cache = Cache::default();
        for (case, elapsed) in cases.iter().zip(&mut times) {
            let p = &case.product;
            let now = Instant::now();
            let full = p.check(case.limits).unwrap();
            elapsed[0] += now.elapsed();
            let now = Instant::now();
            let mut empty = Cache::default();
            let cold = empty.check(p, case.limits).unwrap();
            elapsed[1] += now.elapsed();
            let now = Instant::now();
            let warm = cache.check(p, case.limits).unwrap();
            elapsed[2] += now.elapsed();
            if round + 1 == rounds {
                let micros = elapsed.map(|d| d.as_secs_f64() * 1e6 / rounds as f64);
                println!(
                    "{} work={}/{}/{} checked={} reused={} fallback={} us={micros:.2?}",
                    case.label,
                    full.states,
                    cold.states,
                    warm.states,
                    warm.checked.len(),
                    warm.reused.len(),
                    warm.fallback.is_some()
                );
            }
        }
    }
}
