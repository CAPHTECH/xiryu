//! Volatile BoDD Phase B Hole stub for [`PathBSequenceLowerer`] (Issue #422).
//!
//! Phase A: zero implementation logic. Do NOT implement until Phase B.

use xiryu_decl_ir::sequence_spec::SequenceDef;
use xiryu_decl_ir::{DeclError, DeclarativeSpec};

use crate::sequence_spec::PathBSequenceLowerer;
use crate::{SemExpr, SemObject, SemTransition, SemVar};

pub struct DefaultPathBSequenceLowerer;

impl PathBSequenceLowerer for DefaultPathBSequenceLowerer {
    fn lower_sequence_pc_var(&self, _seq: &SequenceDef) -> Result<SemVar, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathBSequenceLowerer::lower_sequence_pc_var (#422)")
    }

    fn lower_sequence_init(&self, _seq: &SequenceDef) -> Result<SemExpr, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathBSequenceLowerer::lower_sequence_init (#422)")
    }

    fn lower_sequence_transitions(
        &self,
        _spec: &DeclarativeSpec,
        _seq: &SequenceDef,
        _all_sequences: &[SequenceDef],
    ) -> Result<Vec<SemTransition>, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathBSequenceLowerer::lower_sequence_transitions (#422)")
    }

    fn build_semantics_with_sequences(
        &self,
        _spec: &DeclarativeSpec,
        _sequences: &[SequenceDef],
    ) -> Result<SemObject, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of PathBSequenceLowerer::build_semantics_with_sequences (#422)")
    }
}
