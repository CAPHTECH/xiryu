use super::*;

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
            edges: vec![(0, 1), (1, 2)],
            ..Default::default()
        }],
    }
}

fn model() -> Product {
    Product {
        domains: vec![domain("a")],
        ..Default::default()
    }
}

fn rule(n: i64) -> Rule {
    Rule {
        name: format!("at{n}"),
        forbidden: vec![("a.n".into(), Value::Int(n))],
        kind: Kind::Safety,
    }
}

fn same(got: &Report, expected: &Report) {
    assert_eq!(got.status, expected.status);
    assert_eq!(got.safe(), expected.safe());
    assert_eq!(got.states, expected.states);
    assert_eq!(got.prefixes, expected.prefixes);
}

fn check(old: &Product, new: &Product, reuse: bool) {
    let mut report = old.graph_report(LIMITS).unwrap();
    let storage = report.prefixes.as_ptr();
    assert_eq!(recheck(old, new, &mut report).unwrap(), reuse);
    if reuse {
        assert_eq!(report.prefixes.as_ptr(), storage);
        same(&report, &new.graph_report(LIMITS).unwrap());
        for path in &report.prefixes {
            new.replay(path).unwrap();
        }
    } else {
        same(&report, &old.graph_report(LIMITS).unwrap());
    }
}

#[test]
fn recheck_all_steps_and_blocked_obligations_both_ways() {
    // Q3. Every prefix includes state 0, which changes its violation label.
    let mut p = model();
    p.domains[0].actions.push(Action {
        name: "lost".into(),
        ..Default::default()
    });
    let mut q = p.clone();
    q.rules = vec![rule(0), rule(1), rule(2)];
    q.domains[0].actions[0].required = true;
    check(&p, &q, true);
    q.domains[0].actions[1].required = true;
    check(&p, &q, true);
    check(&q, &p, true);
    let mut r = q.clone();
    r.rules.clear();
    check(&q, &r, true);
    check(&r, &p, true);
}

#[test]
fn recheck_only_complete_valid_compatible_graphs() {
    // Q1. Unchanged graph shape alone does not override validation or limits.
    let p = model();
    for limits in [
        Limits {
            tuples: 2,
            ..LIMITS
        },
        Limits { depth: 1, ..LIMITS },
    ] {
        let mut report = p.graph_report(limits).unwrap();
        assert!(!recheck(&p, &p, &mut report).unwrap());
        same(&report, &p.graph_report(limits).unwrap());
    }
    let mut q = p.clone();
    q.initial = rule(0).forbidden;
    check(&p, &q, false);
    q.initial = rule(1).forbidden;
    let mut empty = q.graph_report(LIMITS).unwrap();
    assert!(!recheck(&q, &p, &mut empty).unwrap());
    let mut q = p.clone();
    q.domains[0].initial.push(1);
    check(&p, &q, false);
    let mut q = p.clone();
    q.domains[0].public.get_mut("n").unwrap().swap(1, 2);
    check(&p, &q, false);
    let mut q = p.clone();
    q.domains[0].actions[0].name = "other".into();
    check(&p, &q, false);
    let mut q = p.clone();
    q.rules = vec![rule(0), rule(0)];
    let mut report = p.graph_report(LIMITS).unwrap();
    assert_eq!(
        recheck(&p, &q, &mut report).unwrap_err(),
        q.graph_report(LIMITS).unwrap_err()
    );
    same(&report, &p.graph_report(LIMITS).unwrap());
}

#[test]
fn recheck_whole_groups_including_disabled_partners_and_terminal_states() {
    // Q2. A changed local edge cannot run alone when its partner is disabled.
    let mut p = model();
    p.domains.push(domain("b"));
    p.sync.push(vec!["a.step".into(), "b.step".into()]);
    let mut q = p.clone();
    q.domains[0].actions[0].edges.push((2, 0));
    q.domains[1].actions[0].required = true;
    check(&p, &q, true);
    q.domains[1].actions[0].edges.push((2, 1));
    check(&p, &q, false);
    let mut q = p.clone();
    q.domains[0].actions[0].guard = rule(2).forbidden;
    check(&p, &q, false);
    check(&q, &p, false);
    q.sync.clear();
    check(&p, &q, false);
}

#[test]
fn recheck_redundant_guards_and_nondeterministic_alternatives() {
    // Q2. The guard is false only where this action has no edge.
    let mut p = model();
    p.domains[0].actions[0].edges = vec![(0, 1), (0, 2)];
    let mut q = p.clone();
    q.domains[0].actions[0].guard = rule(0).forbidden;
    q.domains[0].actions[0].edges = vec![(0, 2), (0, 1), (0, 2)];
    check(&p, &q, true);
    q.domains[0].actions[0].edges = vec![(0, 1)];
    check(&p, &q, false);
    check(&q, &p, false);
}

#[test]
fn recheck_all_three_state_relations_against_fresh_graphs() {
    // Q2. With identical starts and action names the complete private
    // prefixes coincide iff all reachable successor sets coincide.
    // States 0 and 1 look alike. A change at just one must still be seen.
    let mut p = model();
    p.domains[0].public.get_mut("n").unwrap()[1] = Value::Int(0);
    p.domains[0].actions[0].edges = vec![(0, 1), (1, 0)];
    let original = p.graph_report(LIMITS).unwrap();
    let mut hits = 0;
    for bits in 0..512 {
        let mut q = p.clone();
        q.domains[0].actions[0].edges = (0..9)
            .filter(|i| bits & (1 << i) != 0)
            .map(|i| (i / 3, i % 3))
            .collect();
        let reuse = q.graph_report(LIMITS).unwrap().prefixes == original.prefixes;
        hits += usize::from(reuse);
        check(&p, &q, reuse);
    }
    assert_eq!(hits, 8); // Only the three edges from unreachable state 2 are free.
}
