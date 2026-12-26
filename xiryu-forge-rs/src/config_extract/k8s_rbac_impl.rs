//! Volatile BoDD Phase B implementation hole for [`K8sRbacExtractor`].

use super::k8s_rbac_spec::{
    K8sRbacExtractError, K8sRbacExtractOptions, K8sRbacExtractor, K8sRbacModel,
};
use super::yaml::Val;

pub struct DefaultK8sRbacExtractor;

impl K8sRbacExtractor for DefaultK8sRbacExtractor {
    fn extract_model(
        &self,
        _docs: &[Val],
        _opts: &K8sRbacExtractOptions,
    ) -> Result<K8sRbacModel, K8sRbacExtractError> {
        todo!("BoDD Phase B: implement K8sRbacExtractor::extract_model")
    }

    fn render_dsl(&self, _model: &K8sRbacModel, _source_label: &str) -> String {
        todo!("BoDD Phase B: implement K8sRbacExtractor::render_dsl")
    }
}
