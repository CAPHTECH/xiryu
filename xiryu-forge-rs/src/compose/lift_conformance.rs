use super::lift_spec::Lift;
use super::observation_spec::Frame;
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

fn source(mut hidden: Vec<Action>) -> (Report, BTreeSet<Vec<String>>) {
    hidden.push(action("fire", &[(1, 1)]));
    let product = Product {
        domains: vec![
            Domain {
                name: "v".into(),
                states: 2,
                initial: vec![0],
                public: BTreeMap::from([("n".into(), vec![Value::Int(0), Value::Int(1)])]),
                actions: vec![action("tick", &[(0, 1), (1, 1)]), action("idle", &[(0, 0)])],
            },
            Domain {
                name: "h".into(),
                states: 3,
                initial: vec![0],
                actions: hidden,
                ..Default::default()
            },
        ],
        sync: vec![joint()],
        ..Default::default()
    };
    let report = product
        .graph_report(Limits {
            depth: 8,
            tuples: 256,
        })
        .unwrap();
    assert!(report.safe()); // Q1 precondition
    (
        report,
        product.operation_groups().unwrap().into_iter().collect(),
    )
}

fn frame(actions: &[&str], n: i64, refused: bool) -> Frame {
    Frame {
        actions: actions.iter().map(|s| s.to_string()).collect(),
        state: BTreeMap::from([("v.n".into(), Value::Int(n))]),
        refused,
    }
}

#[test]
fn shortest_path_uses_only_common_full_groups() {
    let (report, mut common) = source(vec![
        action("begin", &[(0, 2)]),
        action("finish", &[(2, 1)]),
        action("retry", &[(2, 0)]),
        action("shortcut", &[(0, 1)]),
    ]);
    let owners = BTreeSet::from(["v".into()]);
    let frames = [frame(&[], 0, false), frame(&["v.tick"], 1, false)];
    // Q1-Q2. Only h=1 can fire. Removing the shortcut forces 0 -> 2 -> 1,
    // despite the graph report recording a shorter prefix to the tick edge.
    let shortcut = vec!["h.shortcut".into()];
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 4),
        Lift::Path(vec![shortcut.clone(), joint()])
    );
    common.remove(&shortcut);
    let finish = vec!["h.finish".into()];
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 4),
        Lift::Path(vec![vec!["h.begin".into()], finish.clone(), joint()])
    );
    // Q3. Three private tuples before tick, then one completed pair.
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 3),
        Lift::Limit
    );
    common.remove(&finish);
    // Q1, Q3. Exhaust the 0 <-> 2 cycle at exactly two pairs.
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 2),
        Lift::NoPath
    );
}

#[test]
fn tied_paths_follow_group_order() {
    let (report, common) = source(vec![action("z", &[(0, 1)]), action("a", &[(0, 1)])]);
    let owners = BTreeSet::from(["v".into()]);
    let frames = [frame(&[], 0, false), frame(&["v.tick"], 1, false)];
    // Q1. Both prefixes reach h=1 in one step. Both report and key order put a first.
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 3),
        Lift::Path(vec![vec!["h.a".into()], joint()])
    );
}

#[test]
fn visible_refusal_then_silent_move_then_applied_sync() {
    let (report, common) = source(vec![action("arm", &[(0, 1)])]);
    let owners = BTreeSet::from(["v".into()]);
    let frames = [
        frame(&[], 0, false),
        frame(&["v.tick"], 0, true),
        frame(&["v.tick"], 1, false),
        frame(&["v.tick"], 1, false),
    ];
    // Q2. Arming before the refusal makes it impossible. The last joint
    // attempt is enabled and preserves both private states.
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 8),
        Lift::Path(vec![joint(), vec!["h.arm".into()], joint(), joint()])
    );
}

#[test]
fn refusal_and_applied_self_loop_each_advance_progress() {
    let (report, common) = source(vec![action("spin", &[(0, 0)])]);
    let owners = BTreeSet::from(["v".into()]);
    let frames = [
        frame(&[], 0, false),
        frame(&["v.idle"], 0, false),
        frame(&["v.tick"], 0, true),
    ];
    // Q2-Q3. One reachable private tuple, three positions. Repeating
    // hidden spin costs nothing. A disabled joint attempt is still atomic.
    assert_eq!(
        lift_witness(&report, &owners, &frames[..1], &common, 1),
        Lift::Path(vec![])
    );
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 2),
        Lift::Limit
    );
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 3),
        Lift::Path(vec![vec!["v.idle".into()], joint()])
    );
}

#[test]
fn match_reset_and_every_visible_outcome_exactly() {
    let (report, mut common) = source(vec![]);
    let owners = BTreeSet::from(["v".into()]);
    let reset = frame(&[], 0, false);
    // Q1-Q2. h=0 forever. Idle applies, tick refuses, neither changes n.
    for frames in [
        vec![frame(&[], 1, false)],
        vec![reset.clone(), frame(&["v.idle"], 1, false)],
        vec![reset.clone(), frame(&["v.idle"], 0, true)],
        vec![reset.clone(), frame(&["v.tick"], 0, false)],
        vec![reset.clone(), frame(&["v.tick"], 1, true)],
        vec![reset.clone(), frame(&["v.absent"], 0, true)],
    ] {
        assert_eq!(
            lift_witness(&report, &owners, &frames, &common, 8),
            Lift::NoPath
        );
    }
    // Q1-Q2. Removing the group also removes its refusal.
    common.remove(&joint());
    let frames = [reset, frame(&["v.tick"], 0, true)];
    assert_eq!(
        lift_witness(&report, &owners, &frames, &common, 8),
        Lift::NoPath
    );
}
