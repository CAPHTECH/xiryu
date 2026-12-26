//! Volatile BoDD Phase B implementation hole for [`SymWritePlanner`].

use crate::ast::{DeclError, SymLookup};
use crate::sym_write_spec::{
    CompiledSymClause, SymWriteClauseKind, SymWritePlan, SymWritePlanner,
    SymWriteValidationInput,
};

pub struct DefaultSymWritePlanner;

impl SymWritePlanner for DefaultSymWritePlanner {
    fn validate_and_plan(&self, _input: &SymWriteValidationInput) -> Result<SymWritePlan, DeclError> {
        todo!("BoDD Phase B: implement SymWritePlanner::validate_and_plan")
    }

    fn compile_structured_clause(
        &self,
        _kind: SymWriteClauseKind,
        _lookup: SymLookup,
        _bounds: Option<(i64, i64)>,
    ) -> Result<CompiledSymClause, DeclError> {
        todo!("BoDD Phase B: implement SymWritePlanner::compile_structured_clause")
    }
}
