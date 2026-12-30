use super::strategy_spec::{Reduction, Strategy};
use super::*;

pub(crate) fn reduce(model: &Product, limits: Limits) -> Result<Option<Reduction>, String> {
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

    // Without rules, obligations yields one closed Enabled projection per required owner.
    let mut strategy = Strategy::Local;
    let mut checked_states = 0;
    for (_, projection) in obligations(model) {
        if projection.domains.len() == model.domains.len() {
            return Ok(None);
        }
        if projection.domains.len() > 1 {
            strategy = Strategy::Contracts;
        }
        let report = projection.graph_report(limits)?;
        if !report.safe() {
            return Ok(None);
        }
        checked_states += report.states;
    }
    Ok(Some(Reduction {
        strategy,
        checked_states,
        required_actions,
    }))
}
