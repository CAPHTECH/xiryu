use super::*;
use crate::json::{parse_json, Json};
use incremental_spec::Incremental;

const LIMITS: Limits = Limits {
    depth: 6,
    tuples: 128,
};

fn model() -> Product {
    let domains = ["a", "b", "c", "idle"]
        .into_iter()
        .map(|name| Domain {
            name: name.into(),
            states: 2,
            initial: vec![0],
            public: [("on".into(), vec![Value::Bool(false), Value::Bool(true)])].into(),
            actions: vec![Action {
                name: "start".into(),
                edges: vec![(0, 1)],
                required: name != "idle",
                ..Default::default()
            }],
        })
        .collect();
    Product {
        domains,
        ..Default::default()
    }
}

fn run(p: &Product, old: Option<&Json>) -> Incremental {
    // Q1: compare successful results with the complete graph and cold auto.
    assert!(p.graph_report(LIMITS).unwrap().safe());
    let cold = reduce(p, LIMITS).unwrap().unwrap();
    let result = incremental(p, LIMITS, old).unwrap().unwrap();
    assert_eq!(result.reduction.strategy, cold.strategy);
    assert_eq!(result.reduction.required_actions, cold.required_actions);
    result
}

#[test]
fn a_hit_requires_matching_inputs_and_limits() {
    let mut p = model();
    let first = run(&p, None);
    assert_eq!(first.checked, ["a", "b", "c"]);
    assert_eq!(first.reduction.checked_states, 6);
    let disk = parse_json(&first.cache.to_json_string()).unwrap();
    let hit = run(&p, Some(&disk));
    assert_eq!(hit.reused, ["a", "b", "c"]);
    assert_eq!(hit.reduction.checked_states, 0);
    for limits in [
        Limits { depth: 5, ..LIMITS },
        Limits {
            tuples: 127,
            ..LIMITS
        },
    ] {
        let r = incremental(&p, limits, Some(&disk)).unwrap().unwrap();
        assert_eq!(r.checked, ["a", "b", "c"]);
    }
    // Q2: change transitions but keep the original successful path valid.
    p.domains[1].actions[0].edges.push((1, 0));
    let local = run(&p, Some(&disk));
    assert_eq!(local.reused, ["a", "c"]);
    assert_eq!(local.checked, ["b"]);
    assert_eq!(local.reduction.checked_states, 2);
}

#[test]
fn dependencies_and_global_preconditions_are_rechecked() {
    let mut p = model();
    p.domains[0].actions[0]
        .guard
        .push(("b.on".into(), Value::Bool(true)));
    let before = run(&p, None);
    p.sync.push(vec!["b.start".into(), "c.start".into()]);
    let sync = run(&p, Some(&before.cache));
    assert_eq!(sync.checked, ["a", "b", "c"]);
    assert_eq!(run(&p, Some(&sync.cache)).reused, ["a", "b", "c"]);
    // Q2: c changes a through b's synchronization even with identical witnesses.
    p.domains[2].actions[0].edges.push((1, 0));
    assert_eq!(run(&p, Some(&sync.cache)).checked, ["a", "b", "c"]);
    // Q1: an omitted owner cannot make an impossible initial product safe.
    p.initial.push(("idle.on".into(), Value::Bool(true)));
    assert!(incremental(&p, LIMITS, Some(&sync.cache))
        .unwrap()
        .is_none());
    p.initial.clear();
    p.domains[2].actions[0].edges.clear();
    assert!(!p.graph_report(LIMITS).unwrap().safe());
    assert!(incremental(&p, LIMITS, Some(&sync.cache))
        .unwrap()
        .is_none());
}

fn field<'a>(j: &'a mut Json, name: &str) -> &'a mut Json {
    let Json::Object(fields) = j else {
        panic!("expected object")
    };
    &mut fields.iter_mut().find(|(key, _)| key == name).unwrap().1
}

#[test]
fn a_matching_key_alone_never_proves_a_required_action() {
    let mut p = model();
    p.domains[0].actions.push(Action {
        name: "stop".into(),
        edges: vec![(1, 0)],
        required: true,
        ..Default::default()
    });
    let first = run(&p, None);
    assert_eq!(run(&p, Some(&first.cache)).reused, ["a", "b", "c"]);
    // Q3: keep the genuine fingerprint but replace the evidence. The first
    // action alone misses stop. The other paths violate state bounds or edges.
    for invalid in [
        r#"[[[[],[0]],[["a.start"],[1]]]]"#,
        r#"[[[[],[0]],[["a.start"],[9]],[["a.stop"],[0]]]]"#,
        r#"[[[[],[0]],[["a.start"],[0]],[["a.stop"],[0]]]]"#,
        r#"[[[[],[1]],[["a.stop"],[0]],[["a.start"],[1]]]]"#,
        "null",
    ] {
        let mut cache = first.cache.clone();
        *field(field(field(&mut cache, "entries"), "a"), "paths") = parse_json(invalid).unwrap();
        let retried = run(&p, Some(&cache));
        assert_eq!(retried.checked, ["a"], "{invalid}");
        assert_eq!(retried.reused, ["b", "c"]);
    }
    let mut cache = first.cache;
    *field(&mut cache, "schema") = Json::Str("old".into());
    assert_eq!(run(&p, Some(&cache)).checked, ["a", "b", "c"]);
}
