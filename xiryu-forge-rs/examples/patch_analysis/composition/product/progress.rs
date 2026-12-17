//! Fairness of the client update, authentication retirement and route recovery.
use super::*;
use xiryu_forge_rs::compose::{
    progress::{Fairness, Progress, Response, Scope, Strength, Verdict},
    Action,
};
use Scope::{Joint, Local};
use Strength::{Strong, Weak};

const LIMITS: Limits = Limits {
    depth: 6,
    tuples: 128,
};

fn request(trigger: &str, goal: &str, action: &str, fair: Option<(Strength, Scope)>) -> Response {
    Response {
        trigger: vec![(trigger.into(), Bool(true))],
        goal: vec![(goal.into(), Bool(true))],
        normal: vec![("auth.retired".into(), Bool(true))],
        fairness: fair
            .into_iter()
            .map(|(strength, scope)| Fairness {
                action: action.into(),
                strength,
                scope,
            })
            .collect(),
    }
}

fn update(fair: Option<(Strength, Scope)>) -> Response {
    request(
        "patch.started",
        "patch.finished",
        "patch.patch_finish",
        fair,
    )
}

fn waiting() -> Result<Product, String> {
    let mut model = fixture(Ordered, None)?;
    // Retirement needs finished in the prestate. Finish now needs retirement.
    model
        .sync
        .push(vec!["patch.patch_finish".into(), "auth.auth_retire".into()]);
    Ok(model)
}

#[derive(Clone, Copy, Debug)]
enum Partner {
    Always,
    Intermittent,
    Never,
}

fn retry(partner: Partner) -> Result<Product, String> {
    let mut model = fixture(Ordered, None)?;
    let edges = match partner {
        Partner::Always => vec![(0, 0), (1, 1)],
        Partner::Intermittent => vec![(0, 0)],
        Partner::Never => vec![],
    };
    model.domains.push(Domain {
        name: "gate".into(),
        states: 2,
        initial: vec![0],
        public: [("phase".into(), vec![Int(0), Int(1)])].into(),
        actions: vec![
            Action {
                name: "retry".into(),
                edges: vec![(0, 1), (1, 0)],
                guard: vec![
                    ("patch.started".into(), Bool(true)),
                    ("patch.finished".into(), Bool(false)),
                ],
                required: false,
            },
            Action {
                name: "permit".into(),
                edges,
                ..Default::default()
            },
        ],
    });
    model
        .sync
        .push(vec!["patch.patch_finish".into(), "gate.permit".into()]);
    Ok(model)
}

fn recovery(repaired: bool) -> Result<Product, String> {
    let mut model = fixture(Ordered, Some(false))?;
    let net = &mut model.domains[2];
    if !repaired {
        net.actions
            .iter_mut()
            .find(|a| a.name == "restore")
            .unwrap()
            .edges
            .clear();
    }
    net.actions.push(Action {
        name: "retry".into(),
        edges: vec![(1, 1)],
        ..Default::default()
    });
    Ok(model)
}

fn route(fair: Option<(Strength, Scope)>) -> Response {
    Response {
        trigger: vec![("net.routes".into(), Int(0))],
        goal: vec![("net.routes".into(), Int(1))],
        normal: vec![
            ("auth.retired".into(), Bool(true)),
            ("net.routes".into(), Int(1)),
        ],
        fairness: fair
            .into_iter()
            .map(|(strength, scope)| Fairness {
                action: "net.restore".into(),
                strength,
                scope,
            })
            .collect(),
    }
}

fn show(
    label: &str,
    model: &Product,
    req: &Response,
    expected: Verdict,
) -> Result<Progress, String> {
    let r = model.progress(req, LIMITS)?;
    println!("{label}: {:?}, coverage {:?}, goal path {:?}, terminals {}, deadlocks {}, local readiness gaps {:?}",
        r.verdict,r.status,r.goal_reachable,r.stops.len(),r.stops.iter().filter(|s|!s.normal_terminal).count(),r.gaps.keys());
    if let Some(w) = &r.witness {
        println!(
            "  trigger at {}, loop entry {:?}, fairness {:?}",
            w.trigger_at, w.loop_start, w.audit
        );
        for (i, (step, ready)) in w.trace.iter().zip(&w.readiness).enumerate() {
            let enabled: Vec<_> = ready
                .iter()
                .filter(|(_, r)| r.joint)
                .map(|(a, _)| a)
                .collect();
            let local_only: Vec<_> = ready
                .iter()
                .filter(|(_, r)| r.local && !r.joint)
                .map(|(a, _)| a)
                .collect();
            println!(
                "  {i} {:?} {:?} enabled={enabled:?} local-only={local_only:?}",
                step.actions, step.observations
            );
        }
    }
    for stop in r.stops.iter().filter(|s| !s.normal_terminal) {
        println!(
            "  deadlock after {:?}: {:?}",
            stop.trace.iter().map(|s| &s.actions).collect::<Vec<_>>(),
            stop.readiness
        );
    }
    if r.verdict != expected {
        return Err(format!(
            "{label}: expected {expected:?}, got {:?}",
            r.verdict
        ));
    }
    Ok(r)
}

pub(super) fn run() -> Result<(), String> {
    use Verdict::*;
    show("Circular wait", &waiting()?, &update(None), Violated)?;
    show(
        "Ordered barrier",
        &fixture(Ordered, None)?,
        &update(None),
        Satisfied,
    )?;
    let always = retry(Partner::Always)?;
    let sometimes = retry(Partner::Intermittent)?;
    show("Retry, no fairness", &always, &update(None), Violated)?;
    show(
        "Retry, weak",
        &always,
        &update(Some((Weak, Joint))),
        Satisfied,
    )?;
    show(
        "Intermittent, weak",
        &sometimes,
        &update(Some((Weak, Joint))),
        Violated,
    )?;
    show(
        "Intermittent, strong",
        &sometimes,
        &update(Some((Strong, Joint))),
        Satisfied,
    )?;
    show(
        "Intermittent, local hypothesis",
        &sometimes,
        &update(Some((Weak, Local))),
        Satisfied,
    )?;
    let never = retry(Partner::Never)?;
    show(
        "Partner unavailable, joint",
        &never,
        &update(Some((Strong, Joint))),
        Violated,
    )?;
    show(
        "Partner unavailable, local hypothesis",
        &never,
        &update(Some((Weak, Local))),
        NoFairExecution,
    )?;
    show(
        "Unrecoverable route",
        &recovery(false)?,
        &route(Some((Strong, Joint))),
        Violated,
    )?;
    let fixed = recovery(true)?;
    show("Restore possible", &fixed, &route(None), Violated)?;
    show(
        "Restore fair",
        &fixed,
        &route(Some((Weak, Joint))),
        Satisfied,
    )?;
    show(
        "No outage",
        &fixture(Ordered, Some(true))?,
        &route(None),
        UnreachableTrigger,
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn compare_examples() {
        run().unwrap();
    }

    #[test]
    fn terminal_and_recovery_diagnostics() {
        let blocked = waiting().unwrap().progress(&update(None), LIMITS).unwrap();
        assert_eq!(blocked.stops.len(), 1);
        let stop = &blocked.stops[0];
        assert!(!stop.normal_terminal);
        assert_eq!(stop.trace.last().unwrap().actions, ["patch.patch_start"]);
        let finish = &stop.readiness["patch.patch_finish"];
        assert!(finish.local && !finish.joint);
        assert!(finish.waiting.iter().any(|w| w.contains("patch.finished")));
        let ordered = fixture(Ordered, None)
            .unwrap()
            .progress(&update(None), LIMITS)
            .unwrap();
        assert_eq!(ordered.stops.len(), 1);
        assert!(ordered.stops[0].normal_terminal);

        for repaired in [false, true] {
            let p = recovery(repaired).unwrap();
            let r = p.progress(&route(None), LIMITS).unwrap();
            assert_eq!(r.goal_reachable, Some(repaired));
            assert_eq!(r.verdict, Verdict::Violated);
            let fair = p.progress(&route(Some((Weak, Joint))), LIMITS).unwrap();
            assert_eq!(
                fair.verdict,
                if repaired {
                    Verdict::Satisfied
                } else {
                    Verdict::Violated
                }
            );
        }
        let p = retry(Partner::Intermittent).unwrap();
        let r = p.progress(&update(Some((Weak, Local))), LIMITS).unwrap();
        assert!(r.gaps.contains_key("patch.patch_finish"));
    }

    // Flat graph independent of the three local tables. States are
    // (started, finished, retired, gate phase). Every edge is observable.
    #[test]
    fn flat_retry_graph_and_fairness() {
        for partner in [Partner::Always, Partner::Intermittent, Partner::Never] {
            let p = retry(partner).unwrap();
            let report = p.check(LIMITS).unwrap();
            let mut edges = std::collections::BTreeSet::new();
            let code = |s: &xiryu_forge_rs::compose::Step| {
                let bit = |k: &str| usize::from(s.observations[k] == Bool(true));
                bit("patch.started")
                    + 2 * bit("patch.finished")
                    + 4 * bit("auth.retired")
                    + 8 * usize::from(s.observations["gate.phase"] == Int(1))
            };
            for path in &report.prefixes {
                assert_eq!(code(&path[0]), 0);
                for w in path.windows(2) {
                    edges.insert((code(&w[0]), w[1].actions.join("+"), code(&w[1])));
                }
            }
            let mut expected = std::collections::BTreeSet::from([
                (0, "patch.patch_start".to_string(), 1),
                (1, "gate.retry".into(), 9),
                (9, "gate.retry".into(), 1),
            ]);
            let enabled = match partner {
                Partner::Always => [true, true],
                Partner::Intermittent => [true, false],
                Partner::Never => [false, false],
            };
            for (i, &ok) in enabled.iter().enumerate() {
                if ok {
                    expected.insert((
                        1 + 8 * i,
                        "patch.patch_finish+gate.permit".into(),
                        3 + 8 * i,
                    ));
                    expected.insert((3 + 8 * i, "auth.auth_retire".into(), 7 + 8 * i));
                }
            }
            assert_eq!(edges, expected);
            // The only unfinished infinite execution alternates 1 and 9.
            for fair in [None, Some(Weak), Some(Strong)] {
                let excluded = match fair {
                    None => false,
                    Some(Weak) => enabled.iter().all(|b| *b),
                    Some(Strong) => enabled.iter().any(|b| *b),
                };
                let r = p
                    .progress(&update(fair.map(|s| (s, Joint))), LIMITS)
                    .unwrap();
                assert_eq!(
                    r.verdict,
                    if excluded {
                        Verdict::Satisfied
                    } else {
                        Verdict::Violated
                    }
                );
                assert_eq!(r.goal_reachable, Some(enabled[0]));
                if let Some(w) = r.witness {
                    p.replay(&w.trace).unwrap();
                    let entry = w.loop_start.unwrap();
                    assert_eq!(code(&w.trace[entry]), code(w.trace.last().unwrap()));
                    assert!(w.trace[entry + 1..]
                        .iter()
                        .all(|s| s.actions == ["gate.retry"]));
                }
            }
        }
    }
}
