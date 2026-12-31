use super::observation_spec::*;
use super::*;

const LIMITS: Limits = Limits {
    depth: 8,
    tuples: 256,
};

fn owners() -> BTreeSet<String> {
    BTreeSet::from(["v".into()])
}

fn action(name: &str, edges: &[(usize, usize)]) -> Action {
    Action {
        name: name.into(),
        edges: edges.to_vec(),
        ..Default::default()
    }
}

fn product(actions: Vec<Action>) -> Product {
    Product {
        domains: vec![Domain {
            name: "v".into(),
            states: 3,
            initial: vec![0],
            public: BTreeMap::from([("n".into(), vec![Value::Int(0); 3])]),
            actions,
        }],
        ..Default::default()
    }
}

fn frame(actions: &[&str], n: i64) -> Frame {
    Frame {
        actions: actions.iter().map(|s| s.to_string()).collect(),
        state: BTreeMap::from([("v.n".into(), Value::Int(n))]),
        refused: false,
    }
}

fn graph(p: &Product) -> Report {
    p.graph_report(LIMITS).unwrap()
}

#[test]
fn initial_values_multiple_starts_and_zero_step_difference() {
    // Q1, Q3. The same visible start may have more than one continuation.
    let mut p = product(vec![action("a", &[(1, 2)])]);
    p.domains[0].initial.push(1);
    let mut q = p.clone();
    q.domains[0].initial = vec![1];
    assert_eq!(
        compare_observed(&graph(&p), &graph(&q), &owners(), 2),
        Observation::Equivalent
    );
    q.domains[0].public.get_mut("n").unwrap()[1] = Value::Int(1);
    q.domains[0].initial.push(0);
    assert_eq!(
        compare_observed(&graph(&p), &graph(&q), &owners(), 2),
        Observation::Different(OnlyIn::Model, vec![frame(&[], 1)])
    );
}

#[test]
fn hidden_cycles_and_partial_sync_keep_visible_self_loops() {
    // Q1-Q2. v.tick requires an invisible h.arm before each tick.
    let solo = product(vec![action("tick", &[(0, 0)])]);
    let mut p = solo.clone();
    let mut hidden = product(vec![
        action("arm", &[(0, 1)]),
        action("reset", &[(1, 0)]),
        action("fire", &[(1, 0)]),
    ])
    .domains
    .remove(0);
    hidden.name = "h".into();
    p.domains.push(hidden);
    p.sync.push(vec!["h.fire".into(), "v.tick".into()]);
    assert_eq!(
        compare_observed(&graph(&p), &graph(&solo), &owners(), 1),
        Observation::Equivalent
    );
    let mut blocked = p.clone();
    blocked.domains[1].actions[0].edges.clear();
    blocked.domains[0].actions[0].required = true;
    assert!(matches!(graph(&blocked).status, Status::Blocked(_)));
    assert_eq!(
        compare_observed(&graph(&p), &graph(&blocked), &owners(), 1),
        Observation::Different(OnlyIn::Old, vec![frame(&[], 0), frame(&["v.tick"], 0)])
    );
}

#[test]
fn identical_projected_edges_can_have_different_histories() {
    // Q2. Both have a and b self-loops in the public view. Only one
    // permits b after a, even though both have the same first symbols.
    let p = product(vec![action("a", &[(0, 1)]), action("b", &[(0, 2), (1, 2)])]);
    let mut q = p.clone();
    q.domains[0].actions[1].edges.pop();
    let a = graph(&p);
    let b = graph(&q);
    let expected = vec![frame(&[], 0), frame(&["v.a"], 0), frame(&["v.b"], 0)];
    assert_eq!(
        compare_observed(&a, &b, &owners(), 3),
        Observation::Different(OnlyIn::Old, expected.clone())
    );
    assert_eq!(
        compare_observed(&b, &a, &owners(), 3),
        Observation::Different(OnlyIn::Model, expected)
    );
    assert_eq!(
        compare_observed(&a, &b, &owners(), 1),
        Observation::PairLimit
    );
    assert_eq!(
        compare_observed(&a, &a, &owners(), 3),
        Observation::Equivalent
    );
    let partial = p.graph_report(Limits { depth: 0, ..LIMITS }).unwrap();
    assert_eq!(
        compare_observed(&partial, &b, &owners(), 3),
        Observation::ProductLimit
    );
    assert_eq!(
        compare_observed(&b, &partial, &owners(), 3),
        Observation::ProductLimit
    );
}

#[test]
fn compare_all_three_state_acyclic_languages_to_full_history_enumeration() {
    // Q2-Q3. Each of the two actions independently admits any subset of
    // 0->1, 0->2, 1->2. Product::check enumerates histories, not graph edges.
    let cases: Vec<_> = (0..64)
        .map(|bits| {
            let edges = |offset: usize| {
                [(0, 1), (0, 2), (1, 2)]
                    .into_iter()
                    .enumerate()
                    .filter_map(|(i, edge)| (bits & (1 << (i + offset)) != 0).then_some(edge))
                    .collect::<Vec<_>>()
            };
            let p = product(vec![action("a", &edges(0)), action("b", &edges(3))]);
            let histories = p.check(LIMITS).unwrap();
            assert!(histories.safe());
            let words: BTreeSet<Vec<Frame>> = histories
                .prefixes
                .iter()
                .map(|path| {
                    path.iter()
                        .map(|s| Frame {
                            actions: s.actions.clone(),
                            state: s.observations.clone(),
                            refused: false,
                        })
                        .collect()
                })
                .collect();
            (graph(&p), words)
        })
        .collect();
    for (a, left) in &cases {
        for (b, right) in &cases {
            let shortest = left.symmetric_difference(right).map(Vec::len).min();
            match compare_observed(a, b, &owners(), 64) {
                Observation::Equivalent => assert_eq!(left, right),
                Observation::Different(side, word) => {
                    assert_eq!(shortest, Some(word.len()));
                    assert_eq!(left.contains(&word), side == OnlyIn::Old);
                    assert_eq!(right.contains(&word), side == OnlyIn::Model);
                }
                other => panic!("unexpected cutoff {other:?}"),
            }
        }
    }
}
