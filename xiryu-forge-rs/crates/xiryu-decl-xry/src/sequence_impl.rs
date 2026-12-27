//! Volatile BoDD Phase B Hole stub for [`PathASequenceLowerer`] (Issue #422).
//!
//! Phase A: zero implementation logic. Do NOT implement until Phase B.

use xiryu_decl_ir::sequence_spec::SequenceDef;
use xiryu_decl_ir::{DeclError, DeclarativeSpec};

use crate::sequence_spec::PathASequenceLowerer;

pub struct DefaultPathASequenceLowerer;

impl PathASequenceLowerer for DefaultPathASequenceLowerer {
    fn lower_sequence_pc_decl(&self, _seq: &SequenceDef) -> Result<String, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathASequenceLowerer::lower_sequence_pc_decl (#422)")
    }

    fn lower_sequence_init(&self, _seq: &SequenceDef) -> Result<String, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathASequenceLowerer::lower_sequence_init (#422)")
    }

    fn lower_sequence_actions(
        &self,
        _spec: &DeclarativeSpec,
        _seq: &SequenceDef,
    ) -> Result<Vec<String>, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathASequenceLowerer::lower_sequence_actions (#422)")
    }

    fn emit_xry_with_sequences(
        &self,
        _spec: &DeclarativeSpec,
        _sequences: &[SequenceDef],
    ) -> Result<String, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathASequenceLowerer::emit_xry_with_sequences (#422)")
    }
}
