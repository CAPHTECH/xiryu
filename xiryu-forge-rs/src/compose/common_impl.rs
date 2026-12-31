use super::common_spec::Common;
use super::{BTreeSet, Report};

pub(crate) fn shortest_common(
    _old: &Report,
    _model: &Report,
    _owners: &BTreeSet<String>,
    _old_groups: &[Vec<String>],
    _model_groups: &[Vec<String>],
    _refusals: bool,
    _max_nodes: usize,
) -> Common {
    todo!("ASSUMPTION_NEEDED: [Q2] shortest shared witness")
}
