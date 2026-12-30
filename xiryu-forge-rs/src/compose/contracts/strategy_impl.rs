use super::strategy_spec::{Reduction, Strategy};
use super::*;

pub(crate) fn reduce(model: &Product, limits: Limits) -> Result<Option<Reduction>, String> {
    projections(model, |_, projection| {
        let report = projection.graph_report(limits)?;
        Ok(report.safe().then_some(report.states))
    })
}

/// A successful check contributes only the states it actually explored.
pub(super) fn projections(
    model: &Product,
    mut check: impl FnMut(String, &Product) -> Result<Option<usize>, String>,
) -> Result<Option<Reduction>, String> {
    model.plan()?;
    if !model.rules.is_empty() || initial(model).is_none() {
        return Ok(None);
    }
    let required_actions = model
        .domains
        .iter()
        .flat_map(|domain| &domain.actions)
        .filter(|action| action.required)
        .count();
    if required_actions == 0 {
        return Ok(None);
    }

    let mut strategy = Strategy::Local;
    let mut checked_states = 0;
    for (obligation, projection) in obligations(model) {
        let Obligation::Enabled(owner) = obligation else {
            return Ok(None);
        };
        if projection.domains.len() == model.domains.len() {
            return Ok(None);
        }
        if projection.domains.len() > 1 {
            strategy = Strategy::Contracts;
        }
        let Some(states) = check(owner, &projection)? else {
            return Ok(None);
        };
        checked_states += states;
    }
    Ok(Some(Reduction {
        strategy,
        checked_states,
        required_actions,
    }))
}
