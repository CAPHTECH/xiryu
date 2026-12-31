use super::lift_spec::Lift;
use super::observation_spec::Frame;
use super::{BTreeSet, Report};

pub(crate) fn lift_witness(
    _report: &Report,
    _owners: &BTreeSet<String>,
    _frames: &[Frame],
    _common: &BTreeSet<Vec<String>>,
    _max_nodes: usize,
) -> Lift {
    todo!("ASSUMPTION_NEEDED: [Q1] lift the witness per lift_spec")
}
