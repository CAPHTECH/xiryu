//! Volatile BoDD Phase B implementation hole for [`PathASymWriteLowerer`].

use xiryu_decl_ir::{DeclarativeSpec, SymWriteTarget};

use crate::sym_write_spec::PathASymWriteLowerer;

pub struct DefaultPathASymWriteLowerer;

impl PathASymWriteLowerer for DefaultPathASymWriteLowerer {
    fn lower_action_sym_frames(
        &self,
        _spec: &DeclarativeSpec,
        _targets: &[SymWriteTarget],
    ) -> Vec<String> {
        todo!("BoDD Phase B: implement PathASymWriteLowerer::lower_action_sym_frames")
    }
}
