use super::*;
use Obligation::*;
use Value::Bool;

const LIMITS: Limits = Limits {
    depth: 4,
    tuples: 64,
};
fn unit(owner: &str) -> Domain {
    Domain {
        name: owner.into(),
        states: 2,
        initial: vec![0],
        public: [("up".into(), vec![Bool(true), Bool(false)])].into(),
        actions: vec![Action {
            name: "stop".into(),
            edges: vec![(0, 1)],
            ..Default::default()
        }],
    }
}
fn rule(name: &str, kind: Kind, key: &str) -> Rule {
    Rule {
        name: name.into(),
        kind,
        forbidden: vec![(format!("{key}.up"), Bool(false))],
    }
}
fn cycle() -> Product {
    let mut p = Product {
        domains: vec![unit("a"), unit("b")],
        ..Default::default()
    };
    for (owner, peer) in [("a", "b"), ("b", "a")] {
        p.rules.push(rule(
            &format!("requires {peer}"),
            Kind::Assumption(owner.into()),
            peer,
        ));
        p.rules.push(rule(
            &format!("provides {owner}"),
            Kind::Guarantee(owner.into()),
            owner,
        ));
    }
    p.rules.push(rule("service", Kind::Safety, "a"));
    p.sync.push(vec!["a.stop".into(), "b.stop".into()]);
    p
}

#[test]
fn mutually_conditional_guarantees_are_not_evidence_for_their_own_assumptions() {
    let mut p = cycle();
    let mut cache = Cache::default();
    // Both local implications hold, including after both providers fail together.
    let r = cache.check(&p, LIMITS).unwrap();
    assert!(!r.safe());
    assert_eq!(
        r.failures,
        vec![
            Failure::Environment("a".into()),
            Failure::Environment("b".into())
        ]
    );
    let path = r.counterexample("service").unwrap();
    assert_eq!(path[1].actions, ["a.stop", "b.stop"]);
    assert_eq!(path[1].observations["b.up"], Bool(false));
    p.replay(path).unwrap();
    // Initial violations are checked even without a transition.
    for d in &mut p.domains {
        d.initial = vec![1];
    }
    let r = cache.check(&p, LIMITS).unwrap();
    assert_eq!(r.counterexample("service").unwrap().len(), 1);
    // No reliance on a hypothesis cycle when both providers actually stay up.
    for d in &mut p.domains {
        d.initial = vec![0];
        d.actions[0].edges = vec![(0, 0)];
    }
    let r = cache.check(&p, LIMITS).unwrap();
    assert!(r.safe() && r.fallback.is_none());
}

#[test]
fn separate_contradiction_vacuity_weak_proof_and_real_violation() {
    let mut cache = Cache::default();
    let mut p = Product {
        domains: vec![unit("a")],
        rules: vec![rule("service", Kind::Safety, "a")],
        ..Default::default()
    };
    p.domains[0].actions[0].edges.clear();
    let weak = cache.check(&p, LIMITS).unwrap();
    assert_eq!(
        weak.failures,
        [Failure::InsufficientGuarantees("service".into())]
    );
    assert!(weak.safe() && weak.fallback.is_some());
    assert!(weak.counterexample("service").is_none());
    p.domains[0].actions[0].required = true;
    let blocked = cache.check(&p, LIMITS).unwrap();
    assert!(!blocked.safe());
    assert!(blocked
        .failures
        .contains(&Failure::Blocked(vec!["a.stop".into()])));
    p.domains[0].actions[0].edges.push((0, 1));
    let bad = cache.check(&p, LIMITS).unwrap();
    assert!(!bad.safe());
    p.replay(bad.counterexample("service").unwrap()).unwrap();
    for value in [true, false] {
        p.rules.push(Rule {
            name: value.to_string(),
            kind: Kind::Assumption("a".into()),
            forbidden: vec![("a.up".into(), Bool(value))],
        });
    }
    let impossible = cache.check(&p, LIMITS).unwrap();
    assert!(impossible
        .failures
        .contains(&Failure::ContradictoryAssumptions));
    p.initial.push(("a.up".into(), Bool(false)));
    let empty = cache.check(&p, LIMITS).unwrap();
    assert_eq!(empty.failures, [Failure::EmptyInitial]);
    assert!(!empty.safe());
}

#[test]
fn structural_dependencies_control_reuse() {
    let mut p = cycle();
    for d in &mut p.domains {
        d.actions[0].edges = vec![(0, 0)];
    }
    let mut c = unit("c");
    c.actions[0].required = true;
    p.domains.push(c);
    let mut cache = Cache::default();
    let cold = cache.check(&p, LIMITS).unwrap();
    assert!(cold.safe() && cold.reused.is_empty());
    let warm = cache.check(&p, LIMITS).unwrap();
    assert_eq!(warm.reused, cold.checked);
    assert_eq!(warm.states, 0);
    p.domains[2].actions[0].edges.push((1, 1));
    assert_eq!(
        cache.check(&p, LIMITS).unwrap().checked,
        [Enabled("c".into())]
    );
    p.rules[1].forbidden.push(("a.up".into(), Bool(true)));
    let weak = cache.check(&p, LIMITS).unwrap();
    assert_eq!(
        weak.checked,
        [Local("a".into()), Business("service".into())]
    );
    assert!(weak.safe() && weak.fallback.is_some());
    p.rules[1].forbidden.pop();
    cache.check(&p, LIMITS).unwrap();
    p.domains[0].public.get_mut("up").unwrap()[1] = Bool(true);
    let mapped = cache.check(&p, LIMITS).unwrap();
    assert_eq!(mapped.reused, [Enabled("c".into())]);
    p.sync.clear();
    let unsynced = cache.check(&p, LIMITS).unwrap();
    assert_eq!(
        unsynced.reused,
        [Enabled("c".into()), Business("service".into())]
    );
    let short = cache.check(&p, Limits { depth: 0, ..LIMITS }).unwrap();
    assert!(short.reused.is_empty() && !short.safe());
    assert_eq!(short.fallback.unwrap().status, Status::DepthLimit);
}

#[test]
fn projection_keeps_guard_providers_and_their_sync_partners() {
    let mut p = Product {
        domains: vec![unit("a"), unit("b"), unit("c"), unit("idle")],
        ..Default::default()
    };
    p.domains[0].actions[0].guard = vec![("b.up".into(), Bool(false))];
    p.domains[2].actions[0].edges.clear();
    p.sync.push(vec!["b.stop".into(), "c.stop".into()]);
    p.rules
        .push(rule("a remains up", Kind::Guarantee("a".into()), "a"));
    let mut cache = Cache::default();
    assert!(cache.check(&p, LIMITS).unwrap().safe());
    p.domains[2].actions[0].edges.push((0, 1));
    let bad = cache.check(&p, LIMITS).unwrap();
    assert_eq!(bad.failures, [Failure::Local("a".into())]);
    assert!(!bad.safe());
    let trace = bad.counterexample("a remains up").unwrap();
    assert_eq!(trace.len(), 3);
    p.replay(trace).unwrap();
}

#[test]
fn partial_full_search_does_not_erase_a_replayed_local_failure() {
    let mut idle = unit("idle");
    idle.initial = vec![0, 1];
    let p = Product {
        domains: vec![idle, unit("a")],
        rules: vec![rule("a remains up", Kind::Guarantee("a".into()), "a")],
        ..Default::default()
    };
    let mut cache = Cache::default();
    let r = cache
        .check(
            &p,
            Limits {
                tuples: 2,
                ..LIMITS
            },
        )
        .unwrap();
    assert_eq!(r.fallback.as_ref().unwrap().status, Status::TupleLimit);
    assert!(!r.safe());
    let path = r.counterexample("a remains up").unwrap();
    assert_eq!(path[1].actions, ["a.stop"]);
    assert_eq!(path[1].observations["idle.up"], Bool(true));
    p.replay(path).unwrap();
    let again = cache
        .check(
            &p,
            Limits {
                tuples: 2,
                ..LIMITS
            },
        )
        .unwrap();
    assert!(again.reused.is_empty());
}

#[test]
fn all_pairs_of_boolean_transition_relations_agree_with_the_full_product() {
    // Vary every edge of each local relation, synchronization and a guard.
    // Four joint states imply that depth four suffices to expand every state.
    let limits = Limits {
        depth: 4,
        tuples: 512,
    };
    let mut cache = Cache::default();
    for mask in 0..1024 {
        let mut p = cycle();
        for (i, d) in p.domains.iter_mut().enumerate() {
            let op = &mut d.actions[0];
            op.edges = (0..4)
                .filter(|j| mask & (1 << (4 * i + j)) != 0)
                .map(|j| (j / 2, j % 2))
                .collect();
        }
        if mask & 256 == 0 {
            p.sync.clear();
        }
        if mask & 512 != 0 {
            p.domains[0].actions[0].guard = vec![("b.up".into(), Bool(false))];
        }
        let full = p.check(limits).unwrap();
        assert_eq!(full.status, Status::Complete);
        let r = cache.check(&p, limits).unwrap();
        assert_eq!(r.safe(), full.safe(), "case {mask}");
        for rule in &p.rules {
            let actual = r.counterexample(&rule.name);
            let reachable = full.prefixes.iter().any(|path| {
                path.last()
                    .unwrap()
                    .violations
                    .iter()
                    .any(|(_, n)| n == &rule.name)
            });
            assert_eq!(
                actual.is_some(),
                reachable,
                "case {mask}, rule {}",
                rule.name
            );
            if let Some(path) = actual {
                assert!(full.prefixes.contains(path));
            }
        }
    }
}

#[test]
fn a_limit_never_discards_a_concrete_violation_seen_before_the_cutoff() {
    let mut p = Product {
        domains: vec![unit("idle"), unit("a")],
        rules: vec![rule("a remains up", Kind::Guarantee("a".into()), "a")],
        ..Default::default()
    };
    p.domains[0].initial = vec![0, 1];
    p.domains[1].actions[0].edges.push((1, 0));
    let r = Cache::default()
        .check(
            &p,
            Limits {
                tuples: 2,
                ..LIMITS
            },
        )
        .unwrap();
    assert_eq!(r.fallback.as_ref().unwrap().status, Status::TupleLimit);
    assert!(!r.safe());
    p.replay(r.counterexample("a remains up").unwrap()).unwrap();
}

#[test]
fn partial_fallback_keeps_each_failed_rule_of_the_same_owner() {
    let mut a = unit("a");
    a.states = 3;
    a.public.insert(
        "phase".into(),
        vec![Value::Int(0), Value::Int(1), Value::Int(2)],
    );
    a.public.get_mut("up").unwrap().push(Bool(false));
    a.actions[0].edges.push((1, 2));
    let mut idle = unit("idle");
    idle.initial = vec![0, 1];
    let mut p = Product {
        domains: vec![idle, a],
        ..Default::default()
    };
    for phase in [1, 2] {
        p.rules.push(Rule {
            name: format!("phase {phase}"),
            kind: Kind::Guarantee("a".into()),
            forbidden: vec![("a.phase".into(), Value::Int(phase))],
        });
    }
    let r = Cache::default()
        .check(
            &p,
            Limits {
                tuples: 3,
                ..LIMITS
            },
        )
        .unwrap();
    assert_eq!(r.fallback.as_ref().unwrap().status, Status::TupleLimit);
    for phase in [1, 2] {
        let path = r
            .counterexample(&format!("phase {phase}"))
            .expect("missing local failure");
        assert_eq!(path.len(), phase + 1);
        p.replay(path).unwrap();
    }
}

#[test]
fn irrelevant_states_do_not_hide_contradictory_assumptions() {
    let mut p = Product {
        domains: vec![unit("idle"), unit("a")],
        ..Default::default()
    };
    for value in [true, false] {
        p.rules.push(Rule {
            name: value.to_string(),
            kind: Kind::Assumption("a".into()),
            forbidden: vec![("a.up".into(), Bool(value))],
        });
    }
    let mut cache = Cache::default();
    let r = cache
        .check(
            &p,
            Limits {
                tuples: 2,
                ..LIMITS
            },
        )
        .unwrap();
    assert!(r.failures.contains(&Failure::ContradictoryAssumptions));
    assert!(!r.safe());
    let partial = cache
        .check(
            &p,
            Limits {
                tuples: 1,
                ..LIMITS
            },
        )
        .unwrap();
    assert!(partial
        .failures
        .contains(&Failure::AssumptionConsistencyLimit));
    assert!(!partial
        .failures
        .contains(&Failure::ContradictoryAssumptions));
}

#[test]
fn lift_keeps_a_transient_business_failure_before_the_failing_guarantee() {
    let mut a = unit("a");
    a.states = 3;
    a.public.get_mut("up").unwrap().push(Bool(true));
    a.public
        .insert("end".into(), vec![Bool(false), Bool(false), Bool(true)]);
    a.actions[0].edges.push((1, 2));
    let mut idle = unit("idle");
    idle.initial = vec![0, 1];
    let p = Product {
        domains: vec![idle, a],
        rules: vec![
            rule("service", Kind::Safety, "a"),
            Rule {
                name: "unexpected end".into(),
                kind: Kind::Guarantee("a".into()),
                forbidden: vec![("a.end".into(), Bool(true))],
            },
        ],
        ..Default::default()
    };
    let r = Cache::default()
        .check(
            &p,
            Limits {
                tuples: 3,
                ..LIMITS
            },
        )
        .unwrap();
    assert_eq!(r.fallback.as_ref().unwrap().status, Status::TupleLimit);
    let path = r.counterexample("service").unwrap();
    assert_eq!(path.len(), 2);
    p.replay(path).unwrap();
    let later = r.counterexample("unexpected end").unwrap();
    assert_eq!(later.len(), 3);
    p.replay(later).unwrap();
}

#[test]
fn generated_assumptions_match_truth_table() {
    // Both units can stop independently, so all four valuations are reachable.
    let mut cache = Cache::default();
    for mask in 0u8..16 {
        let mut p = Product {
            domains: vec![unit("a"), unit("b")],
            ..Default::default()
        };
        for row in 0..4 {
            if mask & (1 << row) != 0 {
                p.rules.push(Rule {
                    name: format!("exclude {row}"),
                    kind: Kind::Assumption("a".into()),
                    forbidden: vec![
                        ("a.up".into(), Bool(row & 2 == 0)),
                        ("b.up".into(), Bool(row & 1 == 0)),
                    ],
                });
            }
        }
        let result = cache.check(&p, LIMITS).unwrap();
        assert_eq!(result.safe(), mask == 0, "mask={mask}");
        assert_eq!(result.fallback.is_some(), mask != 0, "mask={mask}");
        assert_eq!(
            result.failures.contains(&Failure::ContradictoryAssumptions),
            mask == 15,
            "mask={mask}"
        );
        if mask != 0 {
            let name = format!("exclude {}", mask.trailing_zeros());
            let path = result.counterexample(&name).unwrap();
            p.replay(path).unwrap();
        }
    }
}
