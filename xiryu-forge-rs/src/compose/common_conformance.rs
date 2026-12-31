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

use super::common_spec::{Coverage, Probe, SuiteLimits};

fn suite(old: &Product, model: &Product, refusals: bool, limits: SuiteLimits) -> Coverage {
    let graph = |p: &Product| {
        let r = p
            .graph_report(Limits {
                depth: 8,
                tuples: 256,
            })
            .unwrap();
        assert!(r.safe()); // #516 Q1
        r
    };
    super::common_impl::common_suite(
        &graph(old),
        &graph(model),
        &BTreeSet::from(["v".into()]),
        &old.operation_groups().unwrap(),
        &model.operation_groups().unwrap(),
        refusals,
        limits,
    )
}

#[test]
fn suite_merges_opposite_outcomes_and_stops_at_each_first_difference() {
    let old = product(
        vec![
            action("a", &[(0, 1)]),
            action("b", &[]),
            action("later", &[(1, 1)]),
        ],
        vec![],
    );
    let model = product(
        vec![
            action("a", &[]),
            action("b", &[(0, 1)]),
            action("later", &[]),
        ],
        vec![],
    );
    let caps = SuiteLimits {
        max_nodes: 1,
        max_cases: 2,
        max_depth: 1,
    };
    let history = |op: &str, refused: bool| {
        vec![
            frame(&[], 0, false),
            frame(&[op], i64::from(!refused), refused),
        ]
    };
    // Q2. Each direction contributes one application. "later" is already
    // beyond a distinguishing prefix and cannot generate a third case.
    let probe_a = || Probe {
        actions: vec![vec!["v.a".into()]],
        differences: vec![(OnlyIn::Old, history("v.a", false))],
    };
    let probe_b = || Probe {
        actions: vec![vec!["v.b".into()]],
        differences: vec![(OnlyIn::Model, history("v.b", false))],
    };
    assert_eq!(
        suite(&old, &model, false, caps),
        Coverage::Complete(vec![probe_a(), probe_b()])
    );
    // Q2-Q3. Four differences fit two cases. Both refusals are visible.
    let (mut a, mut b) = (probe_a(), probe_b());
    a.differences.push((OnlyIn::Model, history("v.a", true)));
    b.differences.insert(0, (OnlyIn::Old, history("v.b", true)));
    assert_eq!(
        suite(&old, &model, true, caps),
        Coverage::Complete(vec![a, b])
    );
    assert_eq!(
        suite(
            &old,
            &model,
            true,
            SuiteLimits {
                max_cases: 1,
                ..caps
            }
        ),
        Coverage::PlanLimit
    );
}

#[test]
fn suite_keeps_distinct_pre_states_but_collapses_hidden_histories() {
    let mut old = product(
        vec![
            action("start", &[(0, 1)]),
            action("tick", &[(0, 0), (1, 0)]),
        ],
        vec![
            action("begin", &[(0, 1), (1, 2)]),
            action("fire", &[(1, 1), (2, 2)]),
        ],
    );
    old.sync.push(joint());
    let mut model = old.clone();
    model.domains[1].actions[1].edges.clear();
    let caps = SuiteLimits {
        max_nodes: 6,
        max_cases: 2,
        max_depth: 3,
    };
    // Q2. One and two hidden begins both enable the sync. Only the
    // shorter prefix survives for each pre-state. Both posts are zero.
    let reset = frame(&[], 0, false);
    let tick = frame(&["v.tick"], 0, false);
    let begin = vec!["h.begin".to_owned()];
    let start = vec!["v.start".to_owned()];
    let a = Probe {
        actions: vec![begin.clone(), joint()],
        differences: vec![(OnlyIn::Old, vec![reset.clone(), tick.clone()])],
    };
    let b = Probe {
        actions: vec![begin, start, joint()],
        differences: vec![(
            OnlyIn::Old,
            vec![reset, frame(&["v.start"], 1, false), tick],
        )],
    };
    assert_eq!(
        suite(&old, &model, false, caps),
        Coverage::Complete(vec![a, b])
    );
    // Q3. A shortest input exceeds two requests, even though each
    // witness has at most two visible steps.
    assert_eq!(
        suite(
            &old,
            &model,
            false,
            SuiteLimits {
                max_depth: 2,
                ..caps
            }
        ),
        Coverage::PlanLimit
    );
}

#[test]
fn suite_distinguishes_post_values_and_discards_partial_results() {
    let mut old = product(
        vec![action("fire", &[(0, 0), (1, 2)]), action("move", &[(0, 1)])],
        vec![],
    );
    old.domains[0].states = 3;
    old.domains[0].public.insert(
        "n".into(),
        vec![Value::Int(0), Value::Int(0), Value::Int(1)],
    );
    let mut model = old.clone();
    model.domains[0].actions[0].edges.clear();
    let caps = SuiteLimits {
        max_nodes: 2,
        max_cases: 2,
        max_depth: 2,
    };
    // Q2. Same observed pre-state and group, different observed posts.
    // The first fire applies a self-loop and the second writes a one.
    let initial = frame(&[], 0, false);
    let fire = vec!["v.fire".to_owned()];
    let a = Probe {
        actions: vec![fire.clone()],
        differences: vec![(
            OnlyIn::Old,
            vec![initial.clone(), frame(&["v.fire"], 0, false)],
        )],
    };
    let b = Probe {
        actions: vec![vec!["v.move".into()], fire],
        differences: vec![(
            OnlyIn::Old,
            vec![
                initial,
                frame(&["v.move"], 0, false),
                frame(&["v.fire"], 1, false),
            ],
        )],
    };
    assert_eq!(
        suite(&old, &model, false, caps),
        Coverage::Complete(vec![a, b])
    );
    // Q1-Q3. M20 can finish at the first fire. M21 must also visit
    // the matched pair after move, even with the first case in hand.
    assert!(matches!(search(&old, &model, false, 1), Common::Found(..)));
    assert_eq!(
        suite(
            &old,
            &model,
            false,
            SuiteLimits {
                max_nodes: 1,
                ..caps
            }
        ),
        Coverage::Limit
    );
}

#[test]
fn suite_reset_is_one_case_and_exhaustion_can_be_empty() {
    let old = product(vec![action("tick", &[(0, 0)])], vec![]);
    let mut model = old.clone();
    model.domains[0].initial = vec![1];
    // Q2-Q3. Both reset observations distinguish before any matched
    // pair or action. The merged empty input consumes one case.
    let caps = SuiteLimits {
        max_nodes: 0,
        max_cases: 1,
        max_depth: 0,
    };
    let reset = Probe {
        actions: vec![],
        differences: vec![
            (OnlyIn::Old, vec![frame(&[], 0, false)]),
            (OnlyIn::Model, vec![frame(&[], 1, false)]),
        ],
    };
    assert_eq!(
        suite(&old, &model, true, caps),
        Coverage::Complete(vec![reset])
    );
    assert_eq!(
        suite(
            &old,
            &model,
            true,
            SuiteLimits {
                max_cases: 0,
                ..caps
            }
        ),
        Coverage::PlanLimit
    );
    // Q1-Q3. Even a visible cycle fits one pair in each direction.
    assert_eq!(
        suite(
            &old,
            &old,
            true,
            SuiteLimits {
                max_nodes: 1,
                max_cases: 0,
                ..caps
            }
        ),
        Coverage::Complete(vec![])
    );
}
