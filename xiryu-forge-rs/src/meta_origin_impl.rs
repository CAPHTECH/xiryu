//! Volatile BoDD Phase B implementation stub for [`MetaOriginPolicy`] (Issue #421).
//!
//! STRICT Phase A: every method body is an empty Hole stub. Do not add logic here
//! until Phase B (`bodd-implementer`) runs in a fresh context against the frozen spec.

use crate::annotations::SpecAnnotations;
use crate::json::Json;
use crate::meta_origin_spec::{
    MetaFilterResult, MetaOriginError, MetaOriginPolicy, MetaRole, MetaTargetGroup,
    MetaTargetOrigin, MetaTargetRecord, SpecMetaOrigin,
};

pub struct DefaultMetaOriginPolicy;

#[allow(unused_variables)]
impl MetaOriginPolicy for DefaultMetaOriginPolicy {
    fn parse_block_origin(
        &self,
        file: Option<&str>,
        line: usize,
        src: &[String],
        ext: &[(String, String)],
    ) -> Result<Option<MetaTargetOrigin>, MetaOriginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn extract_spec_origin(
        &self,
        anns: &SpecAnnotations,
    ) -> Result<SpecMetaOrigin, MetaOriginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn effective_role(&self, origin: &SpecMetaOrigin, file: Option<&str>, line: usize) -> MetaRole {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn filter_targets(
        &self,
        targets: &[MetaTargetRecord],
        include_synthetic: bool,
    ) -> MetaFilterResult {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn group_targets(&self, targets: &[MetaTargetRecord]) -> Vec<MetaTargetGroup> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn format_src_locations(&self, src: &[String]) -> Option<String> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn apply_origin_to_assurance(&self, base_assurance: &str, origins: &[String]) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn apply_origin_to_unmodeled(&self, base_unmodeled: &str, origins: &[String]) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }

    fn attach_origin_evidence(&self, ev: &mut Json, origins: &[String]) {
        todo!("ASSUMPTION_NEEDED: Phase B implementation pending (#421)")
    }
}
