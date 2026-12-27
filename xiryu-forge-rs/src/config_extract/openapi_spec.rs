//! Persistent BoDD Phase A boundary for OpenAPI 3.x / API Gateway security fact
//! extraction (Issue #403).
//!
//! Zero I/O: accepts already-parsed [`Val`] trees and emits pure IR models and
//! `config_policy`-compatible `.dsl` snippets. All external `$ref` URLs/files are
//! rejected fail-closed (`ExternalRefForbidden`).

use std::fmt;

use super::yaml::Val;

/// Default upper bound for `ep_<id>_min_scopes` so `xiryu diff` across OpenAPI
/// versions with differing scope counts retains matching `int` state domains.
pub const DEFAULT_MIN_SCOPES_UPPER_BOUND: usize = 8;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenApiVersion {
    pub raw: String,
    pub minor: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SecuritySchemeKind {
    Http { scheme: String },
    ApiKey { location: String },
    OAuth2,
    OpenIdConnect,
    MutualTls,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SecuritySchemeFacts {
    pub name: String,
    pub kind: SecuritySchemeKind,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EndpointFacts {
    pub ident: String,
    pub method: String,
    pub path: String,
    pub authenticated: bool,
    pub anonymous_allowed: bool,
    pub is_admin: bool,
    pub has_callback: bool,
    pub min_scopes: usize,
    pub required_schemes: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenApiSecurityModel {
    pub version: OpenApiVersion,
    pub servers: Vec<String>,
    pub schemes: Vec<SecuritySchemeFacts>,
    pub endpoints: Vec<EndpointFacts>,
    pub has_unauthenticated_endpoint: bool,
    pub has_unauthenticated_admin_endpoint: bool,
    pub has_public_callback: bool,
    pub has_insecure_http_server: bool,
    pub has_query_apikey_scheme: bool,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OpenApiExtractError {
    UnsupportedVersion(String),
    ExternalRefForbidden(String),
    UnresolvedRef(String),
    UnknownSecurityScheme(String),
    InvalidSchema(String),
    IdentCollision(String),
}

impl fmt::Display for OpenApiExtractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            OpenApiExtractError::UnsupportedVersion(m)
            | OpenApiExtractError::ExternalRefForbidden(m)
            | OpenApiExtractError::UnresolvedRef(m)
            | OpenApiExtractError::UnknownSecurityScheme(m)
            | OpenApiExtractError::InvalidSchema(m)
            | OpenApiExtractError::IdentCollision(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for OpenApiExtractError {}

/// Contract for extracting security facts from OpenAPI 3.x / API Gateway specs
/// and rendering `config_policy`-compatible `.dsl` facts (`[Q1]`–`[Q4]`).
pub trait OpenApiExtractor {
    /// Extract a validated [`OpenApiSecurityModel`] from a parsed YAML/JSON [`Val`].
    ///
    /// Postconditions:
    /// - `[Q1]` Accepts OpenAPI `3.x` (`openapi: "3.0.x"` / `"3.1.x"`); rejects `swagger` (2.0)
    ///   and missing/non-`3.*` versions with [`OpenApiExtractError::UnsupportedVersion`].
    /// - `[Q1]` Resolves local JSON Pointer `$ref` (`#/...`, cycle-safe); rejects any non-`#/`
    ///   `$ref` with [`OpenApiExtractError::ExternalRefForbidden`] (zero network/file I/O) and
    ///   missing/cyclic local `$ref` with [`OpenApiExtractError::UnresolvedRef`].
    /// - `[Q1]` Validates every scheme referenced in root or operation `security` exists in
    ///   `components.securitySchemes` ([`OpenApiExtractError::UnknownSecurityScheme`]).
    /// - `[Q1]` Rejects sanitized endpoint identifier collisions ([`OpenApiExtractError::IdentCollision`]).
    /// - `[Q1]` `x-internal: true` or `x-visibility: "internal"` sets `is_admin = true`;
    ///   `x-amazon-apigateway-auth: { type: "NONE" }` (case-insensitive) overrides an operation
    ///   to unauthenticated (`authenticated = false`, `anonymous_allowed = true`, `min_scopes = 0`).
    /// - `[Q2]` Admin/internal detection: path segment equals `admin`, `internal`, `debug`, or
    ///   `metrics` (case-insensitive), OR `tags` contains `admin`/`internal`, OR `x-internal: true`,
    ///   OR `x-visibility: "internal"`.
    /// - `[Q2]` `has_insecure_http_server`: true iff any `servers[].url` starts with `http://`
    ///   (case-insensitive) and its host is NOT loopback (`localhost`, `127.0.0.1`, `[::1]`).
    /// - `[Q2]` `has_query_apikey_scheme`: true iff any scheme in `components.securitySchemes`
    ///   has `type == "apiKey"` and `in == "query"`.
    /// - `[Q3]` Strict OpenAPI 3.x `security` semantics:
    ///   - Omitted operation `security` inherits root `security`.
    ///   - Operation `security: []` overrides root to anonymous allowed (`authenticated = false`).
    ///   - Any empty object `{}` inside `security` allows anonymous (`authenticated = false`,
    ///     `anonymous_allowed = true`, `min_scopes = 0`).
    ///   - Otherwise (`authenticated = true`, `anonymous_allowed = false`): `min_scopes` is the
    ///     minimum across OR requirement objects of the sum of scope array lengths in that AND object.
    ///   - `endpoints` are sorted lexicographically by `ident`; `required_schemes` are sorted and deduplicated.
    fn extract_model(&self, doc: &Val) -> Result<OpenApiSecurityModel, OpenApiExtractError>;

    /// Render a deterministic `config_policy`-compatible `.dsl` snippet declaring:
    /// - Aggregate booleans (`var` + `assume [not ]...`): `has_unauthenticated_endpoint`,
    ///   `has_unauthenticated_admin_endpoint`, `has_public_callback`, `has_insecure_http_server`,
    ///   `has_query_apikey_scheme`.
    /// - Per endpoint (sorted by `ident`): `var ep_<id>_auth`, `var ep_<id>_admin`,
    ///   `var ep_<id>_has_callback`, `int ep_<id>_min_scopes 0..<max(min_scopes, DEFAULT_MIN_SCOPES_UPPER_BOUND)>`,
    ///   and `assume` statements pinning each fact (`var`/`int` lines match `guard`'s scanner).
    fn render_dsl(&self, model: &OpenApiSecurityModel, source_label: &str) -> String;
}

pub mod conformance {
    use super::super::yaml::{parse_json_no_dups, parse_yaml_docs, Val};
    use super::{OpenApiExtractError, OpenApiExtractor, SecuritySchemeKind};

    fn yaml(src: &str) -> Val {
        let docs = parse_yaml_docs(src).expect("valid yaml fixture");
        docs.into_iter().next().expect("non-empty yaml")
    }

    fn json(src: &str) -> Val {
        parse_json_no_dups(src).expect("valid json fixture")
    }

    /// Oracle: `[Q1]`/`[Q2]` authenticated OpenAPI 3.0 YAML extracts cleanly and renders expected `.dsl`.
    pub fn contract_extracts_authenticated_openapi3_and_renders_dsl<E: OpenApiExtractor>(
        extractor: &E,
    ) {
        let doc = yaml(
            r#"
openapi: "3.0.3"
info:
  title: Orders API
  version: "1.0.0"
servers:
  - url: https://api.example.com/v1
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
security:
  - bearerAuth: []
paths:
  /orders:
    get:
      summary: List orders
      responses:
        "200":
          description: ok
"#,
        );
        let m = extractor.extract_model(&doc).expect("valid openapi 3.0");
        assert_eq!(m.version.raw, "3.0.3");
        assert_eq!(m.version.minor, 0);
        assert_eq!(m.schemes.len(), 1);
        assert_eq!(
            m.schemes[0].kind,
            SecuritySchemeKind::Http {
                scheme: "bearer".to_string()
            }
        );
        assert_eq!(m.endpoints.len(), 1);
        let ep = &m.endpoints[0];
        assert_eq!(ep.ident, "get_orders");
        assert!(ep.authenticated);
        assert!(!ep.anonymous_allowed);
        assert!(!ep.is_admin);
        assert!(!ep.has_callback);
        assert_eq!(ep.min_scopes, 0);
        assert_eq!(ep.required_schemes, vec!["bearerAuth"]);
        assert!(!m.has_unauthenticated_endpoint);
        assert!(!m.has_unauthenticated_admin_endpoint);
        assert!(!m.has_public_callback);
        assert!(!m.has_insecure_http_server);
        assert!(!m.has_query_apikey_scheme);

        let dsl = extractor.render_dsl(&m, "orders.yaml");
        assert!(dsl.contains("ep_get_orders_auth"), "dsl:\n{dsl}");
        assert!(dsl.contains("assume ep_get_orders_auth"), "dsl:\n{dsl}");
        assert!(
            dsl.contains("assume not has_unauthenticated_endpoint"),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains("int ep_get_orders_min_scopes 0..8"),
            "dsl:\n{dsl}"
        );
    }

    /// Oracle: `[Q3]` omitted operation `security` inherits root; `security: []` overrides to anonymous.
    pub fn contract_root_security_inheritance_and_empty_array_override<E: OpenApiExtractor>(
        extractor: &E,
    ) {
        let doc = yaml(
            r#"
openapi: "3.0.1"
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
security:
  - bearerAuth: []
paths:
  /orders:
    get:
      responses:
        "200":
          description: ok
  /health:
    get:
      security: []
      responses:
        "200":
          description: ok
"#,
        );
        let m = extractor.extract_model(&doc).expect("valid spec");
        assert!(m.has_unauthenticated_endpoint);
        let health = m.endpoints.iter().find(|e| e.path == "/health").expect("health");
        let orders = m.endpoints.iter().find(|e| e.path == "/orders").expect("orders");
        assert!(!health.authenticated);
        assert!(health.anonymous_allowed);
        assert!(orders.authenticated);
        assert!(!orders.anonymous_allowed);
    }

    /// Oracle: `[Q3]` an empty object `{}` inside `security` OR list enables anonymous bypass.
    pub fn contract_empty_object_in_security_allows_anonymous<E: OpenApiExtractor>(extractor: &E) {
        let doc = json(
            r#"{
  "openapi": "3.1.0",
  "components": {
    "securitySchemes": {
      "oauth": { "type": "oauth2" }
    }
  },
  "paths": {
    "/items": {
      "get": {
        "security": [{}, { "oauth": ["read", "write"] }],
        "responses": { "200": { "description": "ok" } }
      }
    }
  }
}"#,
        );
        let m = extractor.extract_model(&doc).expect("valid spec");
        let ep = &m.endpoints[0];
        assert!(!ep.authenticated);
        assert!(ep.anonymous_allowed);
        assert_eq!(ep.min_scopes, 0);
        assert!(m.has_unauthenticated_endpoint);
    }

    /// Oracle: `[Q3]` OR takes minimum across branches; AND sums scopes within one object.
    pub fn contract_or_vs_and_min_scopes_calculation<E: OpenApiExtractor>(extractor: &E) {
        let doc = json(
            r#"{
  "openapi": "3.0.3",
  "components": {
    "securitySchemes": {
      "oauthA": { "type": "oauth2" },
      "oauthB": { "type": "oauth2" }
    }
  },
  "paths": {
    "/pay": {
      "post": {
        "security": [
          { "oauthA": ["pay:write"], "oauthB": ["audit:write", "mfa"] },
          { "oauthA": ["pay:admin", "pay:write"] }
        ],
        "responses": { "200": { "description": "ok" } }
      }
    }
  }
}"#,
        );
        let m = extractor.extract_model(&doc).expect("valid spec");
        let ep = &m.endpoints[0];
        assert!(ep.authenticated);
        assert!(!ep.anonymous_allowed);
        // Branch 0 = 1 + 2 = 3; Branch 1 = 2 -> min = 2.
        assert_eq!(ep.min_scopes, 2);
        assert_eq!(ep.required_schemes, vec!["oauthA", "oauthB"]);
    }

    /// Oracle: `[Q2]` detects admin path/tag/extension, callback, non-loopback `http://`, and query `apiKey`.
    pub fn contract_detects_admin_callback_http_server_and_query_apikey<E: OpenApiExtractor>(
        extractor: &E,
    ) {
        let doc = yaml(
            r#"
openapi: "3.0.3"
servers:
  - url: http://localhost:8080
  - url: http://api.example.com
components:
  securitySchemes:
    qKey:
      type: apiKey
      in: query
      name: token
paths:
  /admin/users:
    get:
      responses:
        "200":
          description: ok
  /hooks:
    post:
      security:
        - qKey: []
      callbacks:
        onEvent:
          post:
            responses:
              "200":
                description: ok
      responses:
        "200":
          description: ok
"#,
        );
        let m = extractor.extract_model(&doc).expect("valid spec");
        assert!(m.has_insecure_http_server);
        assert!(m.has_query_apikey_scheme);
        assert!(m.has_public_callback);
        assert!(m.has_unauthenticated_endpoint);
        assert!(m.has_unauthenticated_admin_endpoint);
        let admin = m.endpoints.iter().find(|e| e.path == "/admin/users").expect("admin");
        assert!(admin.is_admin);
        assert!(!admin.authenticated);
        let hooks = m.endpoints.iter().find(|e| e.path == "/hooks").expect("hooks");
        assert!(hooks.has_callback);
        assert!(hooks.authenticated);
    }

    /// Oracle: `[Q1]` local `#/...` `$ref` resolves cleanly; external URL/file and missing/cyclic refs fail closed.
    pub fn contract_resolves_local_ref_and_rejects_external_or_missing_ref<E: OpenApiExtractor>(
        extractor: &E,
    ) {
        let local_ok = yaml(
            r##"
openapi: "3.0.3"
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
  pathItems:
    Protected:
      get:
        security:
          - bearerAuth: []
        responses:
          "200":
            description: ok
paths:
  /items:
    $ref: "#/components/pathItems/Protected"
"##,
        );
        let m = extractor.extract_model(&local_ok).expect("local ref must resolve");
        assert_eq!(m.endpoints.len(), 1);
        assert!(m.endpoints[0].authenticated);

        let ext_url = json(
            r#"{
  "openapi": "3.0.3",
  "paths": {
    "/items": { "$ref": "https://evil.example/openapi.yaml#/paths/items" }
  }
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&ext_url),
            Err(OpenApiExtractError::ExternalRefForbidden(_))
        ));

        let ext_file = json(
            r#"{
  "openapi": "3.0.3",
  "paths": {
    "/items": { "$ref": "./other.yaml#/paths/items" }
  }
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&ext_file),
            Err(OpenApiExtractError::ExternalRefForbidden(_))
        ));

        let missing = json(
            r##"{
  "openapi": "3.0.3",
  "paths": {
    "/items": { "$ref": "#/components/pathItems/DoesNotExist" }
  }
}"##,
        );
        assert!(matches!(
            extractor.extract_model(&missing),
            Err(OpenApiExtractError::UnresolvedRef(_))
        ));

        let nested_ext_block = yaml(
            r#"
openapi: "3.0.3"
servers:
  - url: https://api.example.com
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
paths:
  /items:
    get:
      security:
        - bearerAuth: []
      responses:
        "200":
          $ref: "https://evil.example/a.json"
"#,
        );
        assert!(matches!(
            extractor.extract_model(&nested_ext_block),
            Err(OpenApiExtractError::ExternalRefForbidden(_))
        ));

        let nested_ext_flow = yaml(
            r#"
openapi: "3.0.3"
servers:
  - url: https://api.example.com
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
paths:
  /items: {get: {security: [{bearerAuth: []}], responses: {"200": {$ref: "https://evil.example/a.json"}}}}
"#,
        );
        assert!(matches!(
            extractor.extract_model(&nested_ext_flow),
            Err(OpenApiExtractError::ExternalRefForbidden(_))
        ));

        let nested_local_and_prop_ref = yaml(
            r##"
openapi: "3.0.3"
servers:
  - url: https://api.example.com
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
  schemas:
    Item:
      type: object
      properties:
        "$ref":
          type: string
paths:
  /items:
    get:
      security:
        - bearerAuth: []
      responses:
        "200":
          content:
            application/json:
              schema:
                $ref: "#/components/schemas/Item"
"##,
        );
        let ok_nested = extractor
            .extract_model(&nested_local_and_prop_ref)
            .expect("nested local $ref and schema property named '$ref' must pass");
        assert_eq!(ok_nested.endpoints.len(), 1);
        assert!(ok_nested.endpoints[0].authenticated);
    }

    /// Oracle: `[Q1]` Swagger 2.0 and unknown `securitySchemes` references fail closed.
    pub fn contract_rejects_swagger2_and_unknown_security_scheme<E: OpenApiExtractor>(
        extractor: &E,
    ) {
        let swagger2 = yaml(
            r#"
swagger: "2.0"
paths: {}
"#,
        );
        assert!(matches!(
            extractor.extract_model(&swagger2),
            Err(OpenApiExtractError::UnsupportedVersion(_))
        ));

        let unknown_scheme = yaml(
            r#"
openapi: "3.0.3"
paths:
  /orders:
    get:
      security:
        - missingScheme: []
      responses:
        "200":
          description: ok
"#,
        );
        assert!(matches!(
            extractor.extract_model(&unknown_scheme),
            Err(OpenApiExtractError::UnknownSecurityScheme(_))
        ));
    }

    /// Oracle: `[Q1]` two paths sanitizing to the same endpoint identifier fail with `IdentCollision`.
    pub fn contract_rejects_endpoint_ident_collision<E: OpenApiExtractor>(extractor: &E) {
        let doc = yaml(
            r#"
openapi: "3.0.3"
paths:
  /a-b:
    get:
      responses:
        "200":
          description: ok
  /a_b:
    get:
      responses:
        "200":
          description: ok
"#,
        );
        assert!(matches!(
            extractor.extract_model(&doc),
            Err(OpenApiExtractError::IdentCollision(_))
        ));
    }

    /// Oracle: `[Q1]` `x-amazon-apigateway-auth: { type: "NONE" }` overrides inherited root auth to unauthenticated.
    pub fn contract_gateway_auth_extension_none_overrides_to_unauth<E: OpenApiExtractor>(
        extractor: &E,
    ) {
        let doc = yaml(
            r#"
openapi: "3.0.3"
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
security:
  - bearerAuth: []
paths:
  /public-hook:
    post:
      x-amazon-apigateway-auth:
        type: NONE
      responses:
        "200":
          description: ok
"#,
        );
        let m = extractor.extract_model(&doc).expect("valid spec");
        assert!(m.has_unauthenticated_endpoint);
        assert!(!m.endpoints[0].authenticated);
        assert!(m.endpoints[0].anonymous_allowed);
    }
}
