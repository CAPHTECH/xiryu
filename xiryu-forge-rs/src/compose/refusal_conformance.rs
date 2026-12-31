use super::observation_spec::*;
use super::*;

const LIMITS: Limits = Limits {
    depth: 8,
    tuples: 256,
};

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
            public: BTreeMap::from([("n".into(), vec![Value::Int(7); 3])]),
            actions,
        }],
        ..Default::default()
    }
}

fn frame(actions: &[&str], refused: bool) -> Frame {
    Frame {
        actions: actions.iter().map(|s| s.to_string()).collect(),
        state: BTreeMap::from([("v.n".into(), Value::Int(7))]),
        refused,
    }
}

fn compare(old: &Product, model: &Product, owners: &[&str], pairs: usize) -> Observation {
    compare_attempts(
        &old.graph_report(LIMITS).unwrap(),
        &model.graph_report(LIMITS).unwrap(),
        &owners.iter().map(|s| s.to_string()).collect(),
        pairs,
        &old.operation_groups().unwrap(),
        &model.operation_groups().unwrap(),
    )
}

#[test]
fn missing_refused_and_applied_self_loop_are_distinct() {
    // Q5. Even identical reachable graphs can differ in declarations.
    let absent = product(vec![]);
    for (edges, refused) in [(vec![], true), (vec![(0, 0)], false)] {
        let declared = product(vec![action("tick", &edges)]);
        assert_eq!(
            compare(&declared, &absent, &["v"], 1),
            Observation::Different(
                OnlyIn::Old,
                vec![frame(&[], false), frame(&["v.tick"], refused)]
            )
        );
    }
}

#[test]
fn disabled_hidden_partner_refuses_the_whole_joint_step() {
    // Q1, Q2, Q5. A required member stays blocked. Its visible partners
    // appear in declared order, with no solo attempts or hidden labels.
    let mut absent = product(vec![]);
    for owner in ["h", "w"] {
        absent.domains.push(Domain {
            name: owner.into(),
            states: 1,
            initial: vec![0],
            ..Default::default()
        });
    }
    let mut joint = absent.clone();
    joint.domains[0].actions.push(action("a", &[(0, 0)]));
    joint.domains[1].actions.push(Action {
        required: true,
        ..action("b", &[])
    });
    joint.domains[2].actions.push(action("c", &[(0, 0)]));
    joint
        .sync
        .push(vec!["w.c".into(), "h.b".into(), "v.a".into()]);
    assert!(matches!(
        joint.graph_report(LIMITS).unwrap().status,
        Status::Blocked(_)
    ));
    assert_eq!(
        compare(&absent, &joint, &["v", "w"], 1),
        Observation::Different(
            OnlyIn::Model,
            vec![frame(&[], false), frame(&["w.c", "v.a"], true)]
        )
    );
}

#[test]
fn refusal_filters_private_starts_then_hidden_moves_resume() {
    // Q5-Q6. Both allow any number of ticks or any number of refusals.
    // Refusal selects h=0. Only the model can then silently arm and tick.
    let mut old = product(vec![action("tick", &[(0, 0)])]);
    old.domains.push(Domain {
        name: "h".into(),
        states: 2,
        initial: vec![0, 1],
        actions: vec![action("fire", &[(1, 1)])],
        ..Default::default()
    });
    old.sync.push(vec!["v.tick".into(), "h.fire".into()]);
    let mut model = old.clone();
    model.domains[1].actions.push(action("arm", &[(0, 1)]));
    let word = vec![
        frame(&[], false),
        frame(&["v.tick"], true),
        frame(&["v.tick"], false),
    ];
    assert_eq!(
        compare(&old, &model, &["v"], 3),
        Observation::Different(OnlyIn::Model, word)
    );
    // Q3, Q6. The initial pair and the two distinct outcomes need three pairs.
    assert_eq!(compare(&old, &model, &["v"], 2), Observation::PairLimit);
    // Q5. An always-refused hidden arm contributes no observation.
    model.domains[1].actions[1].edges.clear();
    assert_eq!(compare(&old, &model, &["v"], 3), Observation::Equivalent);
}

#[test]
fn one_nondeterministic_target_can_refuse() {
    // Q5-Q6. State 1 permits every applied continuation. Only state 2
    // permits refusing b after a, despite the identical public values.
    let old = product(vec![action("a", &[(0, 1), (0, 2)]), action("b", &[(1, 1)])]);
    let mut model = old.clone();
    model.domains[0].actions[0].edges.pop();
    assert_eq!(
        compare(&old, &model, &["v"], 4),
        Observation::Different(
            OnlyIn::Old,
            vec![
                frame(&[], false),
                frame(&["v.a"], false),
                frame(&["v.b"], true)
            ]
        )
    );

    // Q2, Q6. At depth zero the missing edges cannot justify refusals.
    let partial = old.graph_report(Limits { depth: 0, ..LIMITS }).unwrap();
    let full = model.graph_report(LIMITS).unwrap();
    let groups = old.operation_groups().unwrap();
    for (a, b) in [(&partial, &full), (&full, &partial)] {
        assert_eq!(
            compare_attempts(a, b, &BTreeSet::from(["v".into()]), 4, &groups, &groups),
            Observation::ProductLimit
        );
    }
}
