//! Volatile BoDD Phase B implementation hole for [`AwsIamExtractor`].

use super::aws_iam_spec::{AwsIamExtractError, AwsIamExtractor, AwsIamModel, IamEvalInputs};
use super::yaml::Val;

pub struct DefaultAwsIamExtractor;

impl AwsIamExtractor for DefaultAwsIamExtractor {
    fn evaluate_effective_allow(&self, _inputs: &IamEvalInputs) -> bool {
        todo!("BoDD Phase B: implement AwsIamExtractor::evaluate_effective_allow")
    }

    fn extract_model(&self, _doc: &Val) -> Result<AwsIamModel, AwsIamExtractError> {
        todo!("BoDD Phase B: implement AwsIamExtractor::extract_model")
    }

    fn render_dsl(&self, _model: &AwsIamModel, _source_label: &str) -> String {
        todo!("BoDD Phase B: implement AwsIamExtractor::render_dsl")
    }
}
