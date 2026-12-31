use super::*;
use crate::json::{parse_json, Json};
use impact_impl::validates;

const LIMITS: Limits = Limits {
    depth: 8,
    tuples: 256,
};

fn domain(name: &str) -> Domain {
    Domain {
        name: name.into(),
        states: 3,
        initial: vec![0],
        public: [(
            "n".into(),
            vec![Value::Int(0), Value::Int(1), Value::Int(2)],
        )]
        .into(),
        actions: vec![Action {
            name: "step".into(),
            edges: vec![(0, 1), (1, 0), (2, 2)],
            ..Default::default()
        }],
    }
}

fn model() -> Product {
    Product {
        domains: vec![domain("a"), domain("idle")],
        rules: vec![Rule {
            name: "bad".into(),
            kind: Kind::Safety,
            forbidden: vec![("a.n".into(), Value::Int(2))],
        }],
        ..Default::default()
    }
}

#[test]
fn changes_follow_transitive_guards_and_whole_sync_groups() {
    // Q1-Q2. a reads b, b reads c, c synchronizes with d. idle is independent.
    let mut p = model();
    p.domains.extend([domain("b"), domain("c"), domain("d")]);
    p.domains[0].actions[0]
        .guard
        .push(("b.n".into(), Value::Int(1)));
    p.domains[2].actions[0]
        .guard
        .push(("c.n".into(), Value::Int(1)));
    p.sync.push(vec!["c.step".into(), "d.step".into()]);
    p.domains[0].actions[0].required = true;
    p.domains[1].actions[0].required = true;
    let first = impact(&p, LIMITS, None).unwrap().unwrap();
    assert!(first.reused.is_empty());
    assert_eq!(first.checked.len(), 2);
    assert_eq!(first.checked[0].owners, ["a", "b", "c", "d"]);
    assert_eq!(first.checked[0].rules, ["bad"]);
    assert_eq!(first.checked[0].required, ["a.step"]);
    assert_eq!(first.checked[1].owners, ["idle"]);
    let next = |p: &Product| impact(p, LIMITS, Some(&first.cache)).unwrap().unwrap();
    assert_eq!(next(&p).reused, first.checked);
    p.domains[4].actions[0].edges.push((1, 2));
    let changed = next(&p);
    assert_eq!(changed.checked.len(), 1);
    assert_eq!(changed.checked[0].owners, ["a", "b", "c", "d"]);
    assert_eq!(changed.reused, first.checked[1..]);
    p.sync.clear();
    assert_eq!(next(&p).checked[0].owners, ["a", "b", "c"]);
    p.domains[3].actions[0].edges.clear();
    assert!(impact(&p, LIMITS, Some(&first.cache)).unwrap().is_none());
    assert!(matches!(
        p.graph_report(LIMITS).unwrap().status,
        Status::Blocked(_)
    ));
}

#[test]
fn cache_hits_require_complete_valid_evidence_and_matching_limits() {
    // Q2. Genuine key with missing rows must miss. Keep repeated edges
    // in the budget even when a smaller bound still allows a complete run.
    let p = model();
    let first = impact(&p, LIMITS, None).unwrap().unwrap();
    let smaller = Limits {
        depth: 2,
        tuples: 3,
    };
    let fresh = impact(&p, smaller, Some(&first.cache)).unwrap().unwrap();
    assert_eq!(fresh.checked, first.checked);
    let mut cache = first.cache;
    let Json::Object(fields) = &mut cache else {
        panic!()
    };
    let Json::Object(entries) = &mut fields.iter_mut().find(|(k, _)| k == "entries").unwrap().1
    else {
        panic!()
    };
    assert_eq!(entries.len(), 1);
    entries[0].1 = parse_json("[[0,[0]]]").unwrap();
    assert_eq!(
        impact(&p, LIMITS, Some(&cache)).unwrap().unwrap().checked,
        first.checked
    );
}

#[test]
fn verify_graph_rows_independently_of_fingerprint() {
    // Q3. 0 -> 1 -> 0, plus an unreachable self-loop at 2.
    let mut p = model();
    p.domains.pop();
    p.rules[0].forbidden[0].1 = Value::Int(3);
    let rows = parse_json("[[0,[0]],[1,[1]]]").unwrap();
    let exact = Limits {
        depth: 2,
        tuples: 3,
    };
    assert!(validates(&p, exact, &rows));
    assert!(!validates(&p, Limits { depth: 1, ..exact }, &rows));
    assert!(!validates(&p, Limits { tuples: 2, ..exact }, &rows));
    for invalid in [
        "[]",
        "null",
        "[[0,[0]]]",
        "[[0,[0]],[1,[1]],[0,[2]]]",
        "[[0,[0]],[1,[1]],[2,[2]]]",
        "[[0,[0]],[1,[1]],[1,[1]]]",
        "[[0,[0]],[2,[1]]]",
        "[[1,[0]],[0,[1]]]",
        "[[0,[0]],[1,[-1]]]",
        "[[0,[0,0]],[1,[1]]]",
        "[[0,[0]],[1,[3]]]",
    ] {
        assert!(
            !validates(&p, LIMITS, &parse_json(invalid).unwrap()),
            "{invalid}"
        );
    }
    p.domains[0].initial.push(2);
    assert!(!validates(&p, LIMITS, &rows));
    p.initial.push(("a.n".into(), Value::Int(0)));
    assert!(!validates(&p, exact, &rows)); // rejected start still consumes one tuple
    assert!(validates(&p, LIMITS, &rows));
    p.domains[0].actions.push(Action {
        name: "lost".into(),
        edges: vec![(2, 0)],
        required: true,
        ..Default::default()
    });
    assert!(!validates(&p, LIMITS, &rows));
    p.domains[0].actions.pop();
    p.rules[0].forbidden[0].1 = Value::Int(1);
    assert!(!validates(&p, LIMITS, &rows));
}

#[test]
fn all_small_relations_preserve_the_concrete_result() {
    // Q1-Q3. All 512 binary relations, including nondeterminism. Carry
    // the previous cache through edits, then recheck every successful hit.
    let mut p = model();
    let mut last = None;
    for bits in 0..512 {
        p.domains[0].actions[0].edges = (0..9)
            .filter(|i| bits & (1 << i) != 0)
            .map(|i| (i / 3, i % 3))
            .collect();
        let full = p.graph_report(LIMITS).unwrap();
        let out = impact(&p, LIMITS, last.as_ref()).unwrap();
        assert_eq!(out.is_some(), full.safe(), "{bits}");
        if let Some(out) = out {
            assert_eq!(out.checked.len(), 1);
            let warm = impact(&p, LIMITS, Some(&out.cache)).unwrap().unwrap();
            assert_eq!(warm.reused, out.checked);
            assert!(warm.checked.is_empty());
            last = Some(out.cache);
        }
    }
}

#[test]
fn every_synchronized_target_and_shortest_distance_is_checked() {
    // Q3. Both partners can independently choose either destination, with
    // duplicate local edges. Initial plus 4 x 4 distinct targets costs 17.
    let mut p = model();
    for d in &mut p.domains {
        d.actions[0].edges = vec![(0, 0), (0, 0), (0, 1), (1, 0), (1, 1)];
        d.actions[0].required = true;
    }
    p.sync.push(vec!["a.step".into(), "idle.step".into()]);
    let rows = parse_json("[[0,[0,0]],[1,[0,1]],[1,[1,0]],[1,[1,1]]]").unwrap();
    assert!(validates(
        &p,
        Limits {
            tuples: 17,
            ..LIMITS
        },
        &rows
    ));
    assert!(!validates(
        &p,
        Limits {
            tuples: 16,
            ..LIMITS
        },
        &rows
    ));
    // (1,1) has a two-step path, but can also be reached directly.
    let longer = parse_json("[[0,[0,0]],[1,[0,1]],[1,[1,0]],[2,[1,1]]]").unwrap();
    assert!(!validates(&p, LIMITS, &longer));
    let missing = parse_json("[[0,[0,0]],[1,[0,1]],[1,[1,0]]]").unwrap();
    assert!(!validates(&p, LIMITS, &missing));
}
