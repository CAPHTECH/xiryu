use super::{incremental_spec::Incremental, Limits, Product};
use crate::json::Json;

pub(crate) fn incremental(
    _model: &Product,
    _limits: Limits,
    _previous: Option<&Json>,
) -> Result<Option<Incremental>, String> {
    todo!("ASSUMPTION_NEEDED: [Q1-Q4] reuse replayable Enabled witnesses")
}
