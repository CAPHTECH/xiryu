use super::common_spec::Common;
use super::observation_spec::{Frame, OnlyIn};
use super::*;

fn action(name: &str, edges: &[(usize, usize)]) -> Action {
    Action {
        name: name.into(),
        edges: edges.to_vec(),
        ..Default::default()
    }
}

fn joint() -> Vec<String> {
    vec!["h.fire".into(), "v.tick".into()]
}

fn product(visible: Vec<Action>, hidden: Vec<Action>) -> Product {
    Product {
        domains: vec![
            Domain {
                name: "v".into(),
                states: 2,
                initial: vec![0],
                public: BTreeMap::from([("n".into(), vec![Value::Int(0), Value::Int(1)])]),
                actions: visible,
            },
            Domain {
                name: "h".into(),
                states: 3,
                initial: vec![0],
                actions: hidden,
                ..Default::default()
            },
        ],
        ..Default::default()
    }
}

fn frame(actions: &[&str], n: i64, refused: bool) -> Frame {
    Frame {
        actions: actions.iter().map(|s| s.to_string()).collect(),
        state: BTreeMap::from([("v.n".into(), Value::Int(n))]),
        refused,
    }
}

fn search(old: &Product, model: &Product, refusals: bool, limit: usize) -> Common {
    let graph = |p: &Product| {
        let r = p
            .graph_report(Limits {
                depth: 8,
                tuples: 256,
            })
            .unwrap();
        assert!(r.safe()); // Q1
        r
    };
    shortest_common(
        &graph(old),
        &graph(model),
        &BTreeSet::from(["v".into()]),
        &old.operation_groups().unwrap(),
        &model.operation_groups().unwrap(),
        refusals,
        limit,
    )
}

#[test]
fn skip_unshared_shortcut_and_count_only_matched_pairs() {
    let reserve = action("reserve", &[(0, 1)]);
    let old = product(vec![reserve.clone(), action("release", &[(1, 0)])], vec![]);
    let model = product(
        vec![reserve, action("release", &[]), action("extra", &[(0, 1)])],
        vec![],
    );
    // Q2. extra is a shorter visible difference but cannot be requested on old.
    // Q3. Only reset and the reserved pair cost space in each direction.
    assert_eq!(search(&old, &model, false, 1), Common::Limit);
    for (a, b, side) in [(&old, &model, OnlyIn::Old), (&model, &old, OnlyIn::Model)] {
        assert_eq!(
            search(a, b, false, 2),
            Common::Found(
                side,
                vec![
                    frame(&[], 0, false),
                    frame(&["v.reserve"], 1, false),
                    frame(&["v.release"], 0, false)
                ],
                vec![vec!["v.reserve".into()], vec!["v.release".into()]],
            )
        );
    }
}

#[test]
fn minimize_driven_length_across_directions_including_silent_steps() {
    let mut old = product(
        vec![
            action("tick", &[(0, 0)]),
            action("start", &[(0, 1)]),
            action("end", &[]),
        ],
        vec![
            action("begin", &[(0, 1)]),
            action("finish", &[(1, 2)]),
            action("fire", &[(2, 2)]),
        ],
    );
    old.sync.push(joint());
    let mut model = old.clone();
    model.domains[1].actions[2].edges.clear();
    // Q2. One visible tick requires two hidden operations and its entire sync.
    assert_eq!(
        search(&old, &model, false, 16),
        Common::Found(
            OnlyIn::Old,
            vec![frame(&[], 0, false), frame(&["v.tick"], 0, false)],
            vec![vec!["h.begin".into()], vec!["h.finish".into()], joint()],
        )
    );
    // Q2. Two visible operations beat the three requests for one visible tick.
    model.domains[0].actions[2].edges.push((1, 0));
    assert_eq!(
        search(&old, &model, false, 16),
        Common::Found(
            OnlyIn::Model,
            vec![
                frame(&[], 0, false),
                frame(&["v.start"], 1, false),
                frame(&["v.end"], 0, false)
            ],
            vec![vec!["v.start".into()], vec!["v.end".into()]],
        )
    );
}

#[test]
fn opposite_may_use_its_own_hidden_group_after_every_tick() {
    let visible = vec![action("tick", &[(0, 0)])];
    let mut old = product(visible.clone(), vec![action("fire", &[(0, 0)])]);
    let mut model = product(
        visible,
        vec![action("fire", &[(1, 0)]), action("unlock", &[(0, 1)])],
    );
    old.sync.push(joint());
    model.sync.push(joint());
    // Q2-Q3. Repeated tick is always explainable via unlock. Both closed
    // sets repeat. The model cannot directly drive its private unlock.
    assert_eq!(search(&old, &model, false, 1), Common::NoDifference);
    // Q2. Only model can refuse the initial tick. Old applies a self-loop.
    assert_eq!(
        search(&old, &model, true, 1),
        Common::Found(
            OnlyIn::Model,
            vec![frame(&[], 0, false), frame(&["v.tick"], 0, true)],
            vec![joint()],
        )
    );
    // Q2. Identical projected operation names do not make a sync and two
    // solo operations a shared request, even when their outcomes differ.
    model.sync.clear();
    model.domains[0].actions[0].edges.clear();
    assert_eq!(search(&old, &model, true, 1), Common::NoDifference);
}

#[test]
fn private_cycle_needs_two_pairs_even_when_the_view_never_changes() {
    let mut old = product(
        vec![action("tick", &[(0, 0)])],
        vec![action("fire", &[(0, 0)])],
    );
    old.sync.push(joint());
    let mut model = old.clone();
    model.domains[1].actions[0].edges = vec![(0, 1), (1, 0)];
    // Q3. Repeated visible self-loops alternate two distinct private pairs.
    assert_eq!(search(&old, &model, false, 1), Common::Limit);
    assert_eq!(search(&old, &model, false, 2), Common::NoDifference);
}

#[test]
fn reset_precedes_budget_and_has_no_requests() {
    let old = product(vec![action("tick", &[(0, 0)])], vec![]);
    let mut model = old.clone();
    model.domains[0].initial = vec![1];
    // Q2-Q3. Either reset distinguishes at cost zero. The tie must be stable.
    let found = search(&old, &model, false, 0);
    assert_eq!(found, search(&old, &model, false, 0));
    let Common::Found(side, frames, actions) = found else {
        panic!("expected reset")
    };
    assert!(actions.is_empty());
    assert_eq!(
        frames,
        vec![frame(&[], i64::from(side == OnlyIn::Model), false)]
    );
    assert_eq!(search(&old, &old, false, 0), Common::Limit);
}
