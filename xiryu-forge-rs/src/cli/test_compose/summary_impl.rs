use super::summary_spec::CaseStatus;

pub(in crate::cli) fn consistent(
    _declared: &str,
    _continued: bool,
    _cases: &[CaseStatus<'_>],
) -> bool {
    todo!("ASSUMPTION_NEEDED: [Q3] check ordered strict probe statuses")
}

pub(in crate::cli) fn combine(_left: &str, _right: &str) -> &'static str {
    todo!("ASSUMPTION_NEEDED: [Q4] pair validated statuses")
}
