//! Volatile BoDD Phase B implementation hole for [`OpenApiExtractor`].

use super::openapi_spec::{OpenApiExtractError, OpenApiExtractor, OpenApiSecurityModel};
use super::yaml::Val;

pub struct DefaultOpenApiExtractor;

impl OpenApiExtractor for DefaultOpenApiExtractor {
    fn extract_model(&self, _doc: &Val) -> Result<OpenApiSecurityModel, OpenApiExtractError> {
        todo!("BoDD Phase B: implement OpenApiExtractor::extract_model")
    }

    fn render_dsl(&self, _model: &OpenApiSecurityModel, _source_label: &str) -> String {
        todo!("BoDD Phase B: implement OpenApiExtractor::render_dsl")
    }
}
