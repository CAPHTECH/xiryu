use super::*;
use refinement_spec::Refinement;
use Value::Int;

const LIMITS: Limits = Limits {
    depth: 12,
    tuples: 256,
};

fn action(name: &str, edges: &[(usize, usize)]) -> Action {
    Action {
        name: name.into(),
        edges: edges.to_vec(),
        ..Default::default()
    }
}

fn chain() -> Product {
    Product {
        domains: vec![Domain {
            name: "x".into(),
            states: 4,
            initial: vec![0],
            public: [("n".into(), (0..4).map(Int).collect())].into(),
            actions: vec![
                action("begin", &[(0, 1)]),
                action("middle", &[(1, 2)]),
                action("end", &[(2, 3)]),
            ],
        }],
        rules: vec![Rule {
            name: "bad".into(),
            kind: Kind::Safety,
            forbidden: vec![("x.n".into(), Int(3))],
        }],
        ..Default::default()
    }
}

fn compare(p: &Product) -> Refinement {
    // Q1-Q3: the existing concrete graph is independent of the partition.
    let full = p.graph_report(LIMITS).unwrap();
    assert_eq!(full.status, Status::Complete);
    let out = refine(p, LIMITS).unwrap().unwrap();
    assert_eq!(out.round_states.len(), out.splits.len() + 1);
    assert!(out.splits.len() <= p.domains.iter().map(|d| d.states - 1).sum::<usize>());
    assert_eq!(out.violations.is_empty(), full.safe(), "{p:?}");
    for rule in &p.rules {
        let fails = |t: &Trace| {
            t.last()
                .unwrap()
                .violations
                .iter()
                .any(|(_, name)| name == &rule.name)
        };
        let oracle = full.prefixes.iter().find(|t| fails(t));
        let witness = out.violations.get(&rule.name);
        assert_eq!(witness.map(Vec::len), oracle.map(Vec::len), "{p:?}");
        if let Some(t) = witness {
            assert!(fails(t));
            p.replay(t).unwrap();
        }
    }
    out
}

#[test]
fn shorter_spurious_paths_do_not_hide_a_real_violation() {
    // Q3: first end is enabled only at 2, then middle only at 1.
    let mut p = chain();
    let r = compare(&p);
    assert_eq!(r.round_states, [2, 3, 4]);
    assert_eq!(r.splits.len(), 2);
    assert_eq!(r.violations["bad"].len(), 4);
    p.domains[0].actions[1].edges.clear();
    assert!(compare(&p).violations.is_empty());
}

#[test]
fn required_action_also_needs_a_concrete_path() {
    let mut p = chain();
    p.domains[0].actions[2].edges.clear();
    p.domains[0].actions[1].required = true;
    // Q2: the abstract self loop is initially impossible. It needs begin first.
    let r = compare(&p);
    assert_eq!(r.splits[0].target, "require:x.middle");
    assert_eq!(r.splits[0].owner, "x");
    assert_eq!(r.splits[0].actions, vec![vec!["x.middle".to_string()]]);
    assert_eq!(r.splits[0].step, 1);
    p.domains[0].actions[0].edges.clear();
    assert!(refine(&p, LIMITS).unwrap().is_none());
    assert!(matches!(
        p.graph_report(LIMITS).unwrap().status,
        Status::Blocked(_)
    ));
}

#[test]
fn preserve_nondeterministic_successors_and_all_initial_choices() {
    // Q2: only the second successor can finish in two steps.
    let mut p = chain();
    p.domains[0].actions[0].edges.push((0, 2));
    let r = compare(&p);
    assert_eq!(r.violations["bad"][1].state, [2]);
    p.domains[0].initial = vec![0, 1, 2, 3];
    p.rules.push(Rule {
        name: "also".into(),
        kind: Kind::Safety,
        forbidden: vec![],
    });
    assert_eq!(compare(&p).violations["bad"].len(), 1);
    p.initial.push(("x.n".into(), Int(1)));
    assert_eq!(compare(&p).violations["bad"][0].state, [1]);
}

#[test]
fn labelled_sync_and_guards_match_full_across_small_relations() {
    // Q1-Q3: at most 8 states and 4 actions per state. Vary the whole
    // Boolean transition relation, a prestate guard and synchronous execution.
    for bits in 0..16 {
        for guard in [None, Some(0), Some(1)] {
            for sync in [false, true] {
                let mut p = chain();
                let edges: Vec<_> = (0..4)
                    .filter(|k| bits & (1 << k) != 0)
                    .map(|k| (k / 2, k % 2))
                    .collect();
                p.domains.push(Domain {
                    name: "y".into(),
                    states: 2,
                    initial: vec![0],
                    public: [("v".into(), vec![Int(0), Int(1)])].into(),
                    actions: vec![action("flip", &edges)],
                });
                if let Some(g) = guard {
                    p.domains[0].actions[2].guard.push(("y.v".into(), Int(g)));
                }
                if sync {
                    p.sync.push(vec!["x.end".into(), "y.flip".into()]);
                }
                let r = compare(&p);
                if sync {
                    if let Some(t) = r.violations.get("bad") {
                        assert_eq!(t.last().unwrap().actions, ["x.end", "y.flip"]);
                    }
                }
            }
        }
    }
}

#[test]
fn no_positive_answer_from_cutoff_or_invalid_product() {
    // Q4: end can fire in one abstract step, but the next round needs two.
    let mut p = chain();
    for limits in [
        Limits { depth: 0, ..LIMITS },
        Limits { depth: 1, ..LIMITS },
        Limits {
            tuples: 1,
            ..LIMITS
        },
        Limits {
            tuples: 3,
            ..LIMITS
        },
    ] {
        assert!(refine(&p, limits).unwrap().is_none());
    }
    p.domains[0].initial.clear();
    assert!(refine(&p, LIMITS).unwrap().is_none());
    p.domains[0].actions[1].edges.push((1, 4));
    assert_eq!(
        refine(&p, LIMITS).unwrap_err(),
        p.graph_report(LIMITS).unwrap_err()
    );
    let mut p = chain();
    p.rules.clear();
    assert!(refine(&p, LIMITS).unwrap().is_none());
}

#[test]
fn cached_partitions_are_local_and_do_not_cache_the_verdict() {
    // Q7-Q8: each chain has a distinct rule and needs its own splits.
    let mut p = chain();
    let mut y = p.domains[0].clone();
    y.name = "y".into();
    p.domains.push(y);
    p.rules.push(Rule {
        name: "other".into(),
        kind: Kind::Safety,
        forbidden: vec![("y.n".into(), Int(3))],
    });
    let first = cached_refine(&p, LIMITS, None).unwrap().unwrap();
    assert!(first.reused.is_empty());
    assert_eq!(first.report.violations.len(), 2);
    let warm = cached_refine(&p, LIMITS, Some(&first.cache))
        .unwrap()
        .unwrap();
    assert_eq!(warm.reused, ["x", "y"]);
    assert_eq!(warm.report.round_states, [16]);
    assert!(warm.report.splits.is_empty());
    assert_eq!(warm.report.violations, first.report.violations);

    // Changing just x's edges invalidates x even at identical state count.
    p.domains[0].actions[1].edges.clear();
    let changed = cached_refine(&p, LIMITS, Some(&first.cache))
        .unwrap()
        .unwrap();
    assert_eq!(changed.reused, ["y"]);
    assert_eq!(changed.report.violations.len(), 1);
    p.replay(&changed.report.violations["other"]).unwrap();
    assert!(p.graph_report(LIMITS).unwrap().prefixes.iter().all(|t| t
        .last()
        .unwrap()
        .violations
        .iter()
        .all(|(_, name)| name != "bad")));

    // A changed synchronization uses the new product despite both local hits.
    p.sync.push(vec!["x.end".into(), "y.end".into()]);
    let joint = cached_refine(&p, LIMITS, Some(&changed.cache))
        .unwrap()
        .unwrap();
    assert_eq!(joint.reused, ["x", "y"]);
    assert!(joint.report.violations.is_empty());
    assert!(p.graph_report(LIMITS).unwrap().safe());
}

#[test]
fn every_four_state_block_vector_is_only_a_hint() {
    // Q7: enumerate even invalid block labels with a genuine key. The
    // concrete oracle fixes the shortest path independently of the cache.
    use crate::json::Json;
    let p = chain();
    let first = cached_refine(&p, LIMITS, None).unwrap().unwrap();
    let cache = first.cache;
    let entry = cache.get("entries").unwrap().get("x").unwrap();
    let full = p.graph_report(LIMITS).unwrap();
    let expected = full
        .prefixes
        .iter()
        .find(|t| !t.last().unwrap().violations.is_empty())
        .unwrap();
    for bits in 0..256 {
        let ids: Vec<i64> = (0..4).map(|i| (bits >> (2 * i)) & 3).collect();
        let distinct: BTreeSet<_> = ids.iter().copied().collect();
        let strict = distinct.len() > 2
            && distinct.iter().copied().eq(0..distinct.len() as i64)
            && !ids[..3].contains(&ids[3]);
        let hint = Json::Object(vec![
            ("schema".into(), cache.get("schema").unwrap().clone()),
            (
                "entries".into(),
                Json::Object(vec![(
                    "x".into(),
                    Json::Object(vec![
                        ("key".into(), entry.get("key").unwrap().clone()),
                        (
                            "blocks".into(),
                            Json::Array(ids.iter().copied().map(Json::Int).collect()),
                        ),
                    ]),
                )]),
            ),
        ]);
        let out = cached_refine(&p, LIMITS, Some(&hint)).unwrap().unwrap();
        assert_eq!(!out.reused.is_empty(), strict, "{ids:?}");
        assert_eq!(&out.report.violations["bad"], expected);
        p.replay(&out.report.violations["bad"]).unwrap();
    }
}

#[test]
fn cached_partition_does_not_bypass_validation_or_obligations() {
    // Q7-Q8: starts, required actions and limits apply even after a hit.
    let mut p = chain();
    let cache = cached_refine(&p, LIMITS, None).unwrap().unwrap().cache;
    let tiny = Limits {
        tuples: 1,
        ..LIMITS
    };
    assert!(cached_refine(&p, tiny, Some(&cache)).unwrap().is_none());
    p.initial = vec![("x.n".into(), Int(1))];
    assert!(cached_refine(&p, LIMITS, Some(&cache)).unwrap().is_none());
    p.initial.clear();
    p.domains[0].actions[2].required = true;
    p.domains[0].actions[1].edges.clear();
    assert!(cached_refine(&p, LIMITS, Some(&cache)).unwrap().is_none());
    p.domains[0].actions[0].edges.push((0, 4));
    assert_eq!(
        cached_refine(&p, LIMITS, Some(&cache)).unwrap_err(),
        p.graph_report(LIMITS).unwrap_err()
    );
}
