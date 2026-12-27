//! Volatile BoDD Phase B Hole stub for [`SequencePlanner`] (Issue #422).
//!
//! Phase A: zero implementation logic. Do NOT implement until Phase B.

use crate::ast::{BoolExpr, DeclError};
use crate::sequence_spec::{
    SequenceDef, SequencePcRef, SequencePcRefSite, SequencePlan, SequencePlanner,
    SequenceValidationInput,
};

pub struct DefaultSequencePlanner;

impl SequencePlanner for DefaultSequencePlanner {
    fn validate_and_plan(
        &self,
        _input: &SequenceValidationInput,
    ) -> Result<SequencePlan, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of SequencePlanner::validate_and_plan (#422)")
    }

    fn collect_and_validate_pc_refs(
        &self,
        _sequences: &[SequenceDef],
        _site: SequencePcRefSite,
        _expr: &BoolExpr,
    ) -> Result<Vec<SequencePcRef>, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of SequencePlanner::collect_and_validate_pc_refs (#422)")
    }
}
