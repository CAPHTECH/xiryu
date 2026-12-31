use super::*;

pub(crate) fn recheck(
    old: &Product,
    candidate: &Product,
    report: &mut Report,
) -> Result<bool, String> {
    let plan = candidate.plan()?;
    if !matches!(report.status, Status::Complete | Status::Blocked(_))
        || old.initial != candidate.initial
        || old.sync != candidate.sync
        || old.domains.len() != candidate.domains.len()
        || old.domains.iter().zip(&candidate.domains).any(|(a, b)| {
            a.name != b.name
                || a.states != b.states
                || a.initial != b.initial
                || a.public != b.public
        })
    {
        return Ok(false);
    }

    // Plan keys cover every qualified operation once, in exploration order.
    let previous = old.plan()?;
    if previous.keys().ne(plan.keys()) {
        return Ok(false);
    }
    let mut changed = Vec::new();
    let mut required = BTreeSet::new();
    for (before, (keys, after)) in previous.values().zip(&plan) {
        if before
            .iter()
            .zip(after)
            .any(|((_, a), (_, b))| a.guard != b.guard || a.edges != b.edges)
        {
            changed.push((before, after));
        }
        for (name, (_, action)) in keys.iter().zip(after) {
            if action.required {
                required.insert(name);
            }
        }
    }

    // Each edge has its own prefix, including revisits. Check each private
    // source once, but count the actions of every incoming edge.
    let mut seen = BTreeSet::new();
    for step in report.prefixes.iter().filter_map(|path| path.last()) {
        for name in &step.actions {
            required.remove(name);
        }
        if !changed.is_empty() && seen.insert(&step.state) {
            for &(before, after) in &changed {
                if successors(step, before).ne(successors(step, after)) {
                    return Ok(false);
                }
            }
        }
    }

    if old.rules != candidate.rules {
        for step in report.prefixes.iter_mut().flatten() {
            step.violations = candidate.violations(&step.observations);
        }
    }
    report.status = if required.is_empty() {
        Status::Complete
    } else {
        Status::Blocked(required.into_iter().cloned().collect())
    };
    report.safe = report.status == Status::Complete
        && report
            .prefixes
            .iter()
            .filter_map(|path| path.last())
            .all(|step| step.violations.is_empty());
    Ok(true)
}
