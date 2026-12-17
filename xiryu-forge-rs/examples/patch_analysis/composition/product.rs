//! Compare the reusable product with #176 and a separate network reference.
mod contracts;
mod progress;
use super::{reference, Scenario, Scenario::*, AUTH, PATCH, PATCH_OPS};
use std::time::Instant;
use xiryu_forge_rs::compose::{
    Domain, Kind, Limits, Product, Report, Rule, Status,
    Value::{Bool, Int},
};

fn local(name: &str, body: &str) -> Result<Domain, String> {
    let mut d = Domain::from_xry(name, &format!("mode bmc\nsteps 4\n{body}\nforbid false\n"))?;
    for action in &mut d.actions {
        action.required = true;
    }
    Ok(d)
}

fn fixture(case: Scenario, backup: Option<bool>) -> Result<Product, String> {
    let mut patch = local("patch", &format!("{PATCH}\n{PATCH_OPS}"))?;
    patch.public.insert(
        "started".into(),
        vec![Bool(false), Bool(true), Bool(false), Bool(true)],
    );
    patch.public.insert(
        "finished".into(),
        vec![Bool(false), Bool(false), Bool(true), Bool(true)],
    );
    patch.public.insert(
        "new".into(),
        vec![Bool(true), Bool(false), Bool(true), Bool(true)],
    );
    let mut auth = local(
        "auth",
        &format!("{AUTH}\naction auth_retire: not retired => next.retired"),
    )?;
    auth.public
        .insert("old".into(), vec![Bool(true), Bool(false)]);
    auth.public
        .insert("retired".into(), vec![Bool(false), Bool(true)]);
    match case {
        AuthOnly => patch.actions.clear(),
        PatchOnly => auth.actions.clear(),
        Ordered => auth.actions[0]
            .guard
            .push(("patch.finished".into(), Bool(true))),
        Concurrent => (),
    }
    let mut model = Product {
        domains: vec![patch, auth],
        ..Default::default()
    };
    model.rules.push(Rule {
        name: "old during update".into(),
        kind: Kind::Assumption("patch".into()),
        forbidden: vec![
            ("patch.started".into(), Bool(true)),
            ("patch.finished".into(), Bool(false)),
            ("auth.old".into(), Bool(false)),
        ],
    });
    model.rules.push(Rule {
        name: "new after finish".into(),
        kind: Kind::Guarantee("patch".into()),
        forbidden: vec![
            ("patch.finished".into(), Bool(true)),
            ("patch.new".into(), Bool(false)),
        ],
    });
    model.rules.push(Rule {
        name: "new after retirement".into(),
        kind: Kind::Assumption("auth".into()),
        forbidden: vec![
            ("auth.retired".into(), Bool(true)),
            ("patch.new".into(), Bool(false)),
        ],
    });
    model.rules.push(Rule {
        name: "common method".into(),
        kind: Kind::Safety,
        forbidden: vec![
            ("patch.new".into(), Bool(false)),
            ("auth.old".into(), Bool(false)),
        ],
    });
    if let Some(backup) = backup {
        let mut network = local(
            "net",
            "var switching
var restored
init not switching and not restored
action cut: not switching => next.switching
action restore: switching and not restored => next.restored",
        )?;
        network.public.insert(
            "routes".into(),
            vec![Int(1), Int(i64::from(backup)), Int(1), Int(1)],
        );
        model.domains.push(network);
        model
            .sync
            .push(vec!["auth.auth_retire".into(), "net.cut".into()]);
        model.rules.push(Rule {
            name: "route available".into(),
            kind: Kind::Safety,
            forbidden: vec![("net.routes".into(), Int(0))],
        });
    }
    Ok(model)
}

fn compare(
    model: &Product,
    name: &str,
    limits: Limits,
    mut expected: Vec<Vec<Row>>,
) -> Result<Report, String> {
    let start = Instant::now();
    let report = model.check(limits)?;
    let elapsed = start.elapsed();
    if report.status != Status::Complete {
        return Err(format!("{name}: {:?}", report.status));
    }
    let mut actual = vec![];
    for trace in &report.prefixes {
        model.replay(trace)?;
        let mut rows = vec![];
        for step in trace {
            rows.push((
                step.actions.clone(),
                step.observations.clone(),
                step.violations.clone(),
            ));
        }
        actual.push(rows);
    }
    actual.sort();
    expected.sort();
    if actual != expected {
        let index = actual
            .iter()
            .zip(&expected)
            .take_while(|(a, b)| a == b)
            .count();
        return Err(format!(
            "{name}: reference mismatch at sorted prefix {index}: got {:?}, expected {:?}",
            actual.get(index),
            expected.get(index)
        ));
    }
    println!(
        "{name}: {} states, {} prefixes, depth {}, tuple limit {}, check {elapsed:?}",
        report.states,
        actual.len(),
        limits.depth,
        limits.tuples
    );
    Ok(report)
}

type Row = (
    Vec<String>,
    std::collections::BTreeMap<String, xiryu_forge_rs::compose::Value>,
    Vec<(Kind, String)>,
);

fn two(case: Scenario) -> Result<Report, String> {
    let mut expected = vec![];
    for path in reference(case) {
        let mut rows = vec![];
        for e in path {
            let actions = match e.operation.as_str() {
                "init" => vec![],
                "auth_retire" => vec!["auth.auth_retire".into()],
                op => vec![format!("patch.{op}")],
            };
            let values = [
                ("patch.started".into(), Bool(e.state & 1 != 0)),
                ("patch.finished".into(), Bool(e.state & 2 != 0)),
                ("patch.new".into(), Bool(e.client_new)),
                ("auth.old".into(), Bool(e.auth_old)),
                ("auth.retired".into(), Bool(e.state & 4 != 0)),
            ]
            .into();
            let violations = if e.violation {
                vec![
                    (Kind::Assumption("patch".into()), "old during update".into()),
                    (
                        Kind::Assumption("auth".into()),
                        "new after retirement".into(),
                    ),
                    (Kind::Safety, "common method".into()),
                ]
            } else {
                vec![]
            };
            rows.push((actions, values, violations));
        }
        expected.push(rows);
    }
    compare(
        &fixture(case, None)?,
        &format!("Product {case:?}"),
        Limits {
            depth: 3,
            tuples: 64,
        },
        expected,
    )
}

// Flat reference: one legal order, with retirement and cutover atomic.
// At cutover both endpoints offer new, even when the only route disappears.
fn three(model: &Product, backup: bool, depth: usize) -> Result<Report, String> {
    let mut expected = vec![];
    let mut path = vec![];
    for (ops, started, finished, new, old, routes) in [
        (vec![], false, false, true, true, 1),
        (vec!["patch.patch_start"], true, false, false, true, 1),
        (vec!["patch.patch_finish"], true, true, true, true, 1),
        (
            vec!["auth.auth_retire", "net.cut"],
            true,
            true,
            true,
            false,
            if backup { 1 } else { 0 },
        ),
        (vec!["net.restore"], true, true, true, false, 1),
    ] {
        let values = [
            ("patch.started".into(), Bool(started)),
            ("patch.finished".into(), Bool(finished)),
            ("patch.new".into(), Bool(new)),
            ("auth.old".into(), Bool(old)),
            ("auth.retired".into(), Bool(!old)),
            ("net.routes".into(), Int(routes)),
        ]
        .into();
        let violations = if routes == 0 {
            vec![(Kind::Safety, "route available".into())]
        } else {
            vec![]
        };
        path.push((
            ops.into_iter().map(String::from).collect(),
            values,
            violations,
        ));
        expected.push(path.clone());
    }
    compare(
        model,
        &format!("Product backup={backup}"),
        Limits { depth, tuples: 64 },
        expected,
    )
}

// Independent one-shot domains have 2^n states and all partial permutations.
fn scale(n: usize) -> Result<(), String> {
    let mut product = Product::default();
    for i in 0..n {
        product.domains.push(local(
            &format!("unit{i}"),
            "var done
init not done
action finish: not done => next.done",
        )?);
    }
    let limits = Limits {
        depth: n,
        tuples: 2048,
    };
    let start = Instant::now();
    let report = product.check(limits)?;
    let elapsed = start.elapsed();
    let prefixes = (1..=n).fold(1, |previous, k| 1 + k * previous);
    if !report.safe() || report.states != 1 << n || report.prefixes.len() != prefixes {
        return Err(format!(
            "{n} domains: unexpected reachability {:?}",
            report.status
        ));
    }
    println!(
        "{n} domains: {} states, {prefixes} prefixes, {limits:?}, check {elapsed:?}",
        report.states
    );
    Ok(())
}

pub(super) fn run() -> Result<(), String> {
    contracts::run()?;
    progress::run()?;
    for case in [PatchOnly, AuthOnly, Concurrent, Ordered] {
        two(case)?;
    }
    for backup in [false, true] {
        let report = three(&fixture(Ordered, Some(backup))?, backup, 4)?;
        for path in report
            .prefixes
            .iter()
            .filter(|p| !p.last().unwrap().violations.is_empty())
        {
            for step in path {
                println!(
                    "  {:?} {:?} {:?}",
                    step.actions, step.observations, step.violations
                );
            }
        }
    }
    for n in [2, 4, 6] {
        scale(n)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn all_prefixes_match_both_references() {
        for case in [PatchOnly, AuthOnly, Concurrent, Ordered] {
            assert_eq!(two(case).unwrap().safe(), case != Concurrent);
        }
        for backup in [true, false] {
            assert_eq!(
                three(&fixture(Ordered, Some(backup)).unwrap(), backup, 4)
                    .unwrap()
                    .safe(),
                backup
            );
        }
    }
    #[test]
    fn both_owners_report_their_own_broken_assumptions() {
        let report = two(Concurrent).unwrap();
        let mut failures = 0;
        for step in report.prefixes.iter().map(|path| path.last().unwrap()) {
            if step
                .violations
                .iter()
                .any(|(kind, _)| *kind == Kind::Safety)
            {
                failures += 1;
                for owner in ["patch", "auth"] {
                    assert!(
                        step.violations
                            .iter()
                            .any(|(kind, _)| *kind == Kind::Assumption(owner.into())),
                        "missing {owner} assumption"
                    );
                }
            }
        }
        assert_eq!(failures, 2);

        // If the service mistakenly keeps offering old, compatibility alone
        // no longer exposes the client's breach of the retirement contract.
        let mut model = fixture(Concurrent, None).unwrap();
        model.domains[1].public.get_mut("old").unwrap()[1] = Bool(true);
        let report = model
            .check(Limits {
                depth: 3,
                tuples: 64,
            })
            .unwrap();
        assert_eq!(report.status, Status::Complete);
        let auth_only = vec![(
            Kind::Assumption("auth".into()),
            "new after retirement".into(),
        )];
        assert_eq!(
            report
                .prefixes
                .iter()
                .filter(|p| p.last().unwrap().violations == auth_only)
                .count(),
            2
        );
    }

    #[test]
    fn missing_sync_and_wrong_public_binding_diverge() {
        let mut model = fixture(Ordered, Some(true)).unwrap();
        model.sync.clear();
        // The separated actions now require one additional step.
        assert!(three(&model, true, 4).unwrap_err().contains("DepthLimit"));
        assert!(three(&model, true, 5)
            .unwrap_err()
            .contains("reference mismatch"));
        // A second route changes the public observation without changing safety.
        let mut model = fixture(Ordered, Some(true)).unwrap();
        model.domains[2].public.get_mut("routes").unwrap()[1] = Int(2);
        assert!(model
            .check(Limits {
                depth: 4,
                tuples: 64
            })
            .unwrap()
            .safe());
        assert!(three(&model, true, 4)
            .unwrap_err()
            .contains("reference mismatch"));
    }
}
