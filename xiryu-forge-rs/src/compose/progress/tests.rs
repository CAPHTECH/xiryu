use super::*;
use Value::Int;
use Verdict::*;

const LIMITS: Limits = Limits {
    depth: 3,
    tuples: 128,
};
fn machine(edges: &[(&str, &[(usize, usize)])]) -> Product {
    Product {
        domains: vec![Domain {
            name: "m".into(),
            states: 3,
            initial: vec![0],
            public: [("phase".into(), vec![Int(0), Int(1), Int(2)])].into(),
            actions: edges
                .iter()
                .map(|(name, edges)| Action {
                    name: name.to_string(),
                    edges: edges.to_vec(),
                    ..Default::default()
                })
                .collect(),
        }],
        ..Default::default()
    }
}
fn phase(n: i64) -> Pattern {
    vec![("m.phase".into(), Int(n))]
}
fn req() -> Response {
    Response {
        trigger: phase(0),
        goal: phase(2),
        normal: phase(2),
        fairness: vec![],
    }
}
fn strong(action: &str) -> Fairness {
    Fairness {
        action: format!("m.{action}"),
        strength: Strength::Strong,
        scope: Scope::Joint,
    }
}

#[test]
fn finite_runs_count_and_terminality_is_not_the_goal() {
    let p = machine(&[("step", &[(0, 1), (0, 2)])]);
    let r = p.progress(&req(), LIMITS).unwrap();
    assert_eq!(r.verdict, Violated);
    assert_eq!(r.stops.len(), 2);
    assert_eq!(r.stops.iter().filter(|s| s.normal_terminal).count(), 1);
    assert_eq!(r.goal_reachable, Some(true));
    let w = r.witness.unwrap();
    assert_eq!(w.loop_start, None);
    assert_eq!(w.trace.last().unwrap().observations["m.phase"], Int(1));
    assert!(!w.readiness.last().unwrap()["m.step"].waiting.is_empty());
    let mut q = req();
    q.normal = phase(1);
    assert_eq!(p.progress(&q, LIMITS).unwrap().verdict, Violated);
    q.goal = phase(0);
    assert_eq!(p.progress(&q, LIMITS).unwrap().verdict, Satisfied);
}

#[test]
fn no_vacuous_success_or_bounded_proof() {
    let mut p = machine(&[("step", &[(0, 1), (1, 2)])]);
    for limits in [
        Limits { depth: 1, ..LIMITS },
        Limits {
            tuples: 2,
            ..LIMITS
        },
    ] {
        let r = p.progress(&req(), limits).unwrap();
        assert_eq!(r.verdict, Incomplete);
        assert!(r.stops.is_empty() && r.witness.is_none());
        assert_eq!(r.goal_reachable, None);
        assert_eq!(r.triggers, None);
    }
    let mut q = req();
    q.trigger = phase(3);
    let r = p.progress(&q, LIMITS).unwrap();
    assert_eq!(r.verdict, UnreachableTrigger);
    assert_eq!(r.triggers, Some(0));
    q.trigger = vec![("m.hidden".into(), Int(0))];
    assert!(p.progress(&q, LIMITS).unwrap_err().contains("trigger[0]"));
    let mut q = req();
    q.fairness.push(strong("missing"));
    assert!(p.progress(&q, LIMITS).unwrap_err().contains("m.missing"));
    p.domains[0].initial.clear();
    assert_eq!(p.progress(&req(), LIMITS).unwrap().verdict, NoInitial);
}

#[test]
fn reactivation_after_an_earlier_goal_is_checked() {
    let p = machine(&[("step", &[(0, 2), (2, 1), (1, 1)])]);
    let mut q = req();
    q.trigger.clear();
    let r = p.progress(&q, LIMITS).unwrap();
    assert_eq!(r.verdict, Violated);
    let w = r.witness.unwrap();
    assert_eq!(w.trigger_at, 2);
    assert_eq!(w.loop_start, Some(2));
    p.replay(&w.trace).unwrap();
}

#[test]
fn strong_fairness_can_leave_a_smaller_fair_cycle() {
    let p = machine(&[
        ("toggle", &[(0, 1), (1, 0)]),
        ("stay", &[(1, 1)]),
        ("finish", &[(0, 2)]),
    ]);
    let mut q = req();
    q.fairness.push(strong("finish"));
    let r = p.progress(&q, LIMITS).unwrap();
    assert_eq!(r.verdict, Violated);
    let w = r.witness.unwrap();
    assert_eq!(w.trace.last().unwrap().actions, ["m.stay"]);
    assert!(!w.audit[0].enabled_sometimes && !w.audit[0].taken && w.audit[0].fair);
    q.fairness.push(strong("toggle"));
    assert_eq!(p.progress(&q, LIMITS).unwrap().verdict, Satisfied);
}

#[test]
fn an_accepting_walk_may_need_several_parallel_actions() {
    let p = machine(&[("a", &[(0, 0)]), ("b", &[(0, 0)])]);
    let mut q = req();
    q.fairness = vec![strong("a"), strong("b")];
    let r = p.progress(&q, LIMITS).unwrap();
    let w = r.witness.unwrap();
    p.replay(&w.trace).unwrap();
    assert_eq!(w.loop_start, Some(0));
    assert!(w
        .audit
        .iter()
        .all(|x| x.enabled_always && x.taken && x.fair));
    assert_eq!(w.trace.len(), 3);
}

#[test]
fn fair_executions_elsewhere_do_not_establish_a_response() {
    let mut p = machine(&[("wait", &[(0, 0)]), ("finish", &[(0, 2)])]);
    p.domains.push(Domain {
        name: "partner".into(),
        states: 1,
        initial: vec![0],
        actions: vec![Action {
            name: "ready".into(),
            ..Default::default()
        }],
        ..Default::default()
    });
    p.sync.push(vec!["m.finish".into(), "partner.ready".into()]);
    let mut q = req();
    q.fairness = vec![strong("finish")];
    let r = p.progress(&q, LIMITS).unwrap();
    assert_eq!(r.verdict, Violated);
    assert!(r.gaps.contains_key("m.finish"));
    q.fairness[0].scope = Scope::Local;
    assert_eq!(p.progress(&q, LIMITS).unwrap().verdict, NoFairExecution);
    p.domains[0].initial.push(2);
    assert_eq!(p.progress(&q, LIMITS).unwrap().verdict, NoFairTrigger);
}

#[test]
fn progress_expands_each_state_once_but_keeps_every_action() {
    let p = machine(&[("a", &[(0, 0)]), ("b", &[(0, 0)])]);
    let mut q = req();
    q.fairness = vec![strong("a"), strong("b")];
    let limits = Limits {
        depth: 12,
        tuples: 3,
    };
    // The history API still charges for every distinct prefix.
    assert_eq!(p.check(limits).unwrap().status, Status::TupleLimit);
    let r = p.progress(&q, limits).unwrap();
    assert_eq!(r.verdict, Violated);
    let w = r.witness.unwrap();
    assert_eq!(w.audit.len(), 2);
    assert!(w.audit.iter().all(|a| a.taken));
    p.replay(&w.trace).unwrap();
    assert_eq!(
        p.progress(
            &q,
            Limits {
                tuples: 2,
                ..limits
            }
        )
        .unwrap()
        .verdict,
        Incomplete
    );
}

#[test]
fn merged_suffix_keeps_the_triggering_history() {
    // The shortest path to state 2 skips the trigger in state 1.
    let p = machine(&[
        ("skip", &[(0, 2)]),
        ("start", &[(0, 1)]),
        ("join", &[(1, 2)]),
        ("retry", &[(2, 2)]),
    ]);
    let q = Response {
        trigger: phase(1),
        goal: phase(0),
        ..req()
    };
    let r = p
        .progress(
            &q,
            Limits {
                depth: 2,
                tuples: 5,
            },
        )
        .unwrap();
    assert_eq!(r.verdict, Violated);
    let w = r.witness.unwrap();
    assert_eq!((w.trigger_at, w.loop_start), (1, Some(2)));
    assert_eq!(w.trace[1].actions, ["m.start"]);
    assert_eq!(w.trace[2].actions, ["m.join"]);
    assert_eq!(w.trace[3].actions, ["m.retry"]);
    p.replay(&w.trace).unwrap();
}
