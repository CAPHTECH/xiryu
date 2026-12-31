use super::impact_spec::Impact;
use super::*;
use crate::json::Json;

pub(crate) fn impact(
    _model: &Product,
    _limits: Limits,
    _cache: Option<&Json>,
) -> Result<Option<Impact>, String> {
    todo!("ASSUMPTION_NEEDED: [Q1-Q3] check affected scopes")
}

pub(super) fn validates(_model: &Product, _limits: Limits, _rows: &Json) -> bool {
    todo!("ASSUMPTION_NEEDED: [Q3] validate graph evidence independently of key")
}
