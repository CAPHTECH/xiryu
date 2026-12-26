//! Volatile BoDD Phase B implementation hole for [`PathBSymWriteLowerer`].

use xiryu_decl_ir::{DeclError, DeclarativeSpec, SymWriteTarget};

use crate::sym_write_spec::PathBSymWriteLowerer;
use crate::SemExpr;

pub struct DefaultPathBSymWriteLowerer;

impl PathBSymWriteLowerer for DefaultPathBSymWriteLowerer {
    fn lower_action_sym_frames(
        &self,
        _spec: &DeclarativeSpec,
        _targets: &[SymWriteTarget],
    ) -> Result<Vec<SemExpr>, DeclError> {
        todo!("BoDD Phase B: implement PathBSymWriteLowerer::lower_action_sym_frames")
    }
}
