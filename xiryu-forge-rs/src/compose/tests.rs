use super::*;
use Value::{Bool, Int};

const LIMITS: Limits = Limits {
    depth: 3,
    tuples: 64,
};
fn unit(name: &str) -> Domain {
    Domain {
        name: name.into(),
        states: 2,
        initial: vec![0],
        public: [("done".into(), vec![Bool(false), Bool(true)])].into(),
        actions: vec![Action {
            name: "set".into(),
            edges: vec![(0, 1)],
            guard: vec![],
            required: true,
        }],
    }
}
fn pair() -> Product {
    Product {
        domains: vec![unit("a"), unit("b")],
        sync: vec![vec!["a.set".into(), "b.set".into()]],
        ..Default::default()
    }
}

#[test]
fn diagnostics_identify_the_bad_binding() {
    let mut p = pair();
    p.domains[0].actions[0].guard = vec![("b.secret".into(), Bool(true))];
    assert_eq!(
        p.check(LIMITS).unwrap_err(),
        "a.set[0]: unknown or private observation b.secret"
    );
    p.domains[0].actions[0].guard = vec![("b.done".into(), Int(1))];
    assert_eq!(
        p.check(LIMITS).unwrap_err(),
        "a.set[0]: type mismatch for b.done"
    );
    let mut p = pair();
    p.sync[0][1] = "missing.set".into();
    assert!(p
        .check(LIMITS)
        .unwrap_err()
        .contains("sync[0]: missing partner missing.set"));
    p.domains[0].actions.push(Action {
        name: "other".into(),
        ..Default::default()
    });
    p.sync[0][1] = "a.other".into();
    assert!(p
        .check(LIMITS)
        .unwrap_err()
        .contains("sync[0]: multiple writes to a"));
    let mut p = pair();
    p.domains[0].public.get_mut("done").unwrap()[1] = Int(1);
    assert_eq!(p.check(LIMITS).unwrap_err(), "a.done[1]: type mismatch");
}

#[test]
fn joint_guards_read_the_same_prestate_and_nonparticipants_stutter() {
    let mut p = pair();
    p.domains.push(unit("c"));
    p.domains[1].actions[0].guard = vec![("a.done".into(), Bool(false))];
    p.domains[0].actions[0].guard = vec![("b.done".into(), Bool(false))];
    let report = p.check(LIMITS).unwrap();
    assert!(report.safe());
    assert_eq!((report.states, report.prefixes.len()), (4, 5));
    for path in &report.prefixes {
        p.replay(path).unwrap();
        for s in path {
            assert_eq!(s.observations["a.done"], s.observations["b.done"]);
        }
    }
    let mut forged = report
        .prefixes
        .iter()
        .find(|p| p.len() == 2 && p[1].actions.len() == 2)
        .unwrap()
        .clone();
    forged[1] = p.step(vec![1, 1, 1], forged[1].actions.clone());
    assert!(p.replay(&forged).unwrap_err().contains("frame"));
    p.domains[1].actions[0].guard[0].1 = Bool(true);
    assert_eq!(
        p.check(LIMITS).unwrap().status,
        Status::Blocked(vec!["a.set".into(), "b.set".into()])
    );
}

#[test]
fn obligations_never_remove_paths_and_replay_checks_evidence() {
    let mut p = pair();
    for (i, kind) in [
        Kind::Assumption("a".into()),
        Kind::Guarantee("b".into()),
        Kind::Safety,
    ]
    .into_iter()
    .enumerate()
    {
        p.rules.push(Rule {
            name: format!("r{i}"),
            kind,
            forbidden: vec![("b.done".into(), Bool(i == 2))],
        });
    }
    let report = p.check(LIMITS).unwrap();
    assert!(!report.safe());
    assert_eq!(report.status, Status::Complete);
    let mut path = report.prefixes[1].clone();
    p.replay(&path).unwrap();
    assert_eq!(path[0].violations.len(), 2);
    assert_eq!(path[1].violations, vec![(Kind::Safety, "r2".into())]);
    path[1].actions.pop();
    assert!(p.replay(&path).is_err());
    let mut path = report.prefixes[1].clone();
    path[1].observations.insert("a.done".into(), Bool(false));
    assert!(p.replay(&path).is_err());
}

#[test]
fn insufficient_budgets_cannot_claim_safety_or_impossibility() {
    let mut p = pair();
    let report = p.check(Limits { depth: 0, ..LIMITS }).unwrap();
    assert!(!report.safe());
    assert_eq!(report.status, Status::DepthLimit);
    p.domains[0].initial = vec![0, 1];
    p.initial = vec![("a.done".into(), Bool(true)), ("b.done".into(), Bool(true))];
    let partial = p
        .check(Limits {
            tuples: 1,
            ..LIMITS
        })
        .unwrap();
    assert_eq!(partial.status, Status::TupleLimit);
    assert!(!partial.safe());
    assert_eq!(
        p.check(LIMITS).unwrap().status,
        Status::ContradictoryInitial
    );
}

#[test]
fn nondeterministic_joint_steps_keep_all_targets_and_cycles() {
    let mut p = pair();
    for d in &mut p.domains {
        d.actions[0].edges.push((0, 0));
    }
    let report = p
        .check(Limits {
            depth: 1,
            tuples: 5,
        })
        .unwrap();
    assert!(report.safe());
    assert_eq!((report.states, report.prefixes.len()), (4, 5));
    for path in &report.prefixes {
        p.replay(path).unwrap();
    }
    assert_eq!(
        p.check(Limits {
            depth: 1,
            tuples: 4
        })
        .unwrap()
        .status,
        Status::TupleLimit
    );
}

#[test]
fn import_preserves_framed_effects_and_rejects_unhandled_properties() {
    let src =
        "mode bmc\nsteps 2\nvar x\nvar y\ninit not x\naction set: not x => next.x\nforbid false\n";
    let d = Domain::from_xry("unit", src).unwrap();
    assert_eq!(d.initial, [0, 2]);
    assert_eq!(d.actions[0].edges, [(0, 1), (2, 3)]);
    assert!(d.public.is_empty());
    assert!(Domain::from_xry("unit", &src.replace("forbid false", "forbid y")).is_err());
}

#[test]
fn all_initial_states_are_checked_even_with_identical_public_values() {
    let mut d = unit("hidden");
    d.public.clear();
    d.initial = vec![0, 1];
    let p = Product {
        domains: vec![d],
        ..Default::default()
    };
    let report = p.check(LIMITS).unwrap();
    assert!(report.safe());
    assert_eq!((report.states, report.prefixes.len()), (2, 3));
    for path in &report.prefixes {
        p.replay(path).unwrap();
    }
}

#[test]
fn same_product_checker_handles_any_number_of_partners() {
    for n in [2, 3, 7] {
        let p = Product {
            domains: (0..n).map(|i| unit(&format!("d{i}"))).collect(),
            sync: vec![(0..n).map(|i| format!("d{i}.set")).collect()],
            ..Default::default()
        };
        let report = p.check(LIMITS).unwrap();
        assert!(report.safe());
        assert_eq!((report.states, report.prefixes.len()), (2, 2));
        assert_eq!(report.prefixes[1][1].state, vec![1; n]);
        p.replay(&report.prefixes[1]).unwrap();
    }
}

#[test]
fn actionless_xry_cannot_silently_freeze_an_unconstrained_variable() {
    let src = "mode bmc\nsteps 1\nvar x\ninit not x\nforbid false\n";
    assert!(Domain::from_xry("free", src)
        .unwrap_err()
        .contains("at least one action"));

    // An explicit havoc step preserves both possible successors.
    let mut d = Domain::from_xry(
        "free",
        &src.replace("forbid", "action choose: true => havoc(x)\nforbid"),
    )
    .unwrap();
    d.public.insert("x".into(), vec![Bool(false), Bool(true)]);
    let p = Product {
        domains: vec![d],
        rules: vec![Rule {
            name: "no x".into(),
            kind: Kind::Safety,
            forbidden: vec![("free.x".into(), Bool(true))],
        }],
        ..Default::default()
    };
    let r = p.check(LIMITS).unwrap();
    assert_eq!(r.status, Status::Complete);
    assert_eq!(r.states, 2);
    assert!(!r.safe());
}

#[test]
fn consuming_a_witness_does_not_reverse_the_verdict() {
    let mut p = pair();
    p.rules.push(Rule {
        name: "no finish".into(),
        kind: Kind::Safety,
        forbidden: vec![("a.done".into(), Bool(true))],
    });
    let mut report = p.check(LIMITS).unwrap();
    assert!(!report.safe());
    let witness = report.prefixes.pop().unwrap();
    p.replay(&witness).unwrap();
    assert!(!report.safe());
}

#[test]
fn generated_products_match_four_state_graph() {
    // Each four-bit mask describes a binary relation on {0,1}.
    for a in 0usize..16 {
        for b in 0usize..16 {
            for sync in [false, true] {
                let mut p = pair();
                if !sync {
                    p.sync.clear();
                }
                for (domain, mask) in p.domains.iter_mut().zip([a, b]) {
                    let action = &mut domain.actions[0];
                    action.required = false;
                    action.edges = (0..4)
                        .filter(|i| mask & (1 << i) != 0)
                        .map(|i| (i / 2, i % 2))
                        .collect();
                }
                p.rules.push(Rule {
                    name: "both".into(),
                    kind: Kind::Safety,
                    forbidden: vec![("a.done".into(), Bool(true)), ("b.done".into(), Bool(true))],
                });

                // Relax all 16 candidate edges. A shortest simple path has at most three edges.
                let mut distance = [0, usize::MAX, usize::MAX, usize::MAX];
                for _ in 0..3 {
                    for src in 0..4 {
                        for dst in 0..4 {
                            let left = a & (1 << (2 * (src / 2) + dst / 2)) != 0;
                            let right = b & (1 << (2 * (src % 2) + dst % 2)) != 0;
                            let edge = if sync {
                                left && right
                            } else {
                                (left && src % 2 == dst % 2) || (right && src / 2 == dst / 2)
                            };
                            if edge {
                                distance[dst] = distance[dst].min(distance[src].saturating_add(1));
                            }
                        }
                    }
                }
                // At most 1 + 4 + 16 + 64 + 256 prefixes, including cycles.
                let report = p
                    .check(Limits {
                        depth: 4,
                        tuples: 341,
                    })
                    .unwrap();
                let case = format!("a={a} b={b} sync={sync}");
                assert_eq!(report.status, Status::Complete, "{case}");
                let mut observed = [usize::MAX; 4];
                for trace in &report.prefixes {
                    let last = trace.last().unwrap();
                    let index = 2 * last.state[0] + last.state[1];
                    observed[index] = observed[index].min(trace.len() - 1);
                    assert_eq!(!last.violations.is_empty(), index == 3, "{case}");
                    if index == 3 {
                        p.replay(trace).unwrap_or_else(|e| panic!("{case}: {e}"));
                    }
                }
                assert_eq!(observed, distance, "{case}");
                assert_eq!(
                    report.states,
                    distance.iter().filter(|&&d| d != usize::MAX).count(),
                    "{case}"
                );
                assert_eq!(report.safe(), distance[3] == usize::MAX, "{case}");
            }
        }
    }
}
