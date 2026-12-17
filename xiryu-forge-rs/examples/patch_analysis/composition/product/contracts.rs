//! Compare #183 with #182 using the same product and limits on both paths.
use super::*;
use xiryu_forge_rs::compose::contracts::{Assessment, Cache};

fn compare_contracts(
    cache: &mut Cache,
    label: &str,
    model: &Product,
    depth: usize,
    expected_safe: bool,
) -> Result<Assessment, String> {
    let limits = Limits { depth, tuples: 64 };
    let start = Instant::now();
    let baseline = model.check(limits)?;
    let baseline_time = start.elapsed();
    let start = Instant::now();
    let result = cache.check(model, limits)?;
    let contract_time = start.elapsed();
    if baseline.status != Status::Complete
        || baseline.safe() != expected_safe
        || result.safe() != baseline.safe()
    {
        return Err(format!(
            "{label}: full {:?}, safe={}, expected={expected_safe}, contracts={result:?}",
            baseline.status,
            baseline.safe()
        ));
    }
    for rule in &model.rules {
        let violation = baseline.prefixes.iter().any(|path| {
            path.last()
                .unwrap()
                .violations
                .iter()
                .any(|(_, name)| name == &rule.name)
        });
        let example = result.counterexample(&rule.name);
        if violation != example.is_some() {
            return Err(format!("{label}: inconsistent evidence for {}", rule.name));
        }
        if let Some(path) = example {
            model.replay(path)?;
            if !baseline.prefixes.contains(path) {
                return Err(format!("{label}: witness absent from baseline"));
            }
            if rule.kind == Kind::Safety {
                println!("{label} {} witness", rule.name);
                for step in path {
                    println!("  {:?} {:?}", step.actions, step.observations);
                }
            }
        }
    }
    println!("{label}: safe={expected_safe} full={} states {baseline_time:?}, contracts={} states {contract_time:?}, checked={} reused={} fallback={} {:?}",
        baseline.states,result.states,result.checked.len(),result.reused.len(),result.fallback.is_some(),result.failures);
    Ok(result)
}

// This is a claim to prove from the ordered guard, never a new restriction.
fn retirement_contract(model: &mut Product) {
    model.rules.push(Rule {
        name: "retirement requires completion".into(),
        kind: Kind::Guarantee("auth".into()),
        forbidden: vec![
            ("auth.retired".into(), Bool(true)),
            ("patch.finished".into(), Bool(false)),
        ],
    });
}

pub(super) fn run() -> Result<(), String> {
    for case in [PatchOnly, AuthOnly, Concurrent, Ordered] {
        let model = fixture(case, None)?;
        compare_contracts(
            &mut Cache::default(),
            &format!("AG {case:?}"),
            &model,
            3,
            case != Concurrent,
        )?;
    }
    compare_contracts(
        &mut Cache::default(),
        "AG cutover",
        &fixture(Ordered, Some(false))?,
        4,
        false,
    )?;
    let mut cache = Cache::default();
    let mut model = fixture(Ordered, Some(true))?;
    compare_contracts(&mut cache, "AG backup", &model, 4, true)?;
    retirement_contract(&mut model);
    let strong = compare_contracts(&mut cache, "AG strengthened", &model, 4, true)?;
    compare_contracts(
        &mut Cache::default(),
        "AG strengthened cold",
        &model,
        4,
        true,
    )?;
    let warm = compare_contracts(&mut cache, "AG unchanged", &model, 4, true)?;
    if strong.fallback.is_some() || warm.fallback.is_some() || !warm.checked.is_empty() {
        return Err("expected proof and reuse without fallback".into());
    }
    let mut outage = fixture(Ordered, Some(false))?;
    retirement_contract(&mut outage);
    compare_contracts(&mut cache, "AG lost route", &outage, 4, false)?;
    Ok(())
}

#[test]
fn agrees_on_every_fixture_and_reuses_only_established_results() {
    run().unwrap();
}
