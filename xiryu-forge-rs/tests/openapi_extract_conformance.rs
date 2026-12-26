//! Persistent BoDD conformance runner for `config_extract::openapi_spec::OpenApiExtractor`.

use xiryu_forge_rs::config_extract::openapi_impl::DefaultOpenApiExtractor;
use xiryu_forge_rs::config_extract::openapi_spec::conformance;

#[test]
fn extracts_authenticated_openapi3_and_renders_dsl() {
    conformance::contract_extracts_authenticated_openapi3_and_renders_dsl(&DefaultOpenApiExtractor);
}

#[test]
fn root_security_inheritance_and_empty_array_override() {
    conformance::contract_root_security_inheritance_and_empty_array_override(
        &DefaultOpenApiExtractor,
    );
}

#[test]
fn empty_object_in_security_allows_anonymous() {
    conformance::contract_empty_object_in_security_allows_anonymous(&DefaultOpenApiExtractor);
}

#[test]
fn or_vs_and_min_scopes_calculation() {
    conformance::contract_or_vs_and_min_scopes_calculation(&DefaultOpenApiExtractor);
}

#[test]
fn detects_admin_callback_http_server_and_query_apikey() {
    conformance::contract_detects_admin_callback_http_server_and_query_apikey(
        &DefaultOpenApiExtractor,
    );
}

#[test]
fn resolves_local_ref_and_rejects_external_or_missing_ref() {
    conformance::contract_resolves_local_ref_and_rejects_external_or_missing_ref(
        &DefaultOpenApiExtractor,
    );
}

#[test]
fn rejects_swagger2_and_unknown_security_scheme() {
    conformance::contract_rejects_swagger2_and_unknown_security_scheme(&DefaultOpenApiExtractor);
}

#[test]
fn rejects_endpoint_ident_collision() {
    conformance::contract_rejects_endpoint_ident_collision(&DefaultOpenApiExtractor);
}

#[test]
fn gateway_auth_extension_none_overrides_to_unauth() {
    conformance::contract_gateway_auth_extension_none_overrides_to_unauth(&DefaultOpenApiExtractor);
}
