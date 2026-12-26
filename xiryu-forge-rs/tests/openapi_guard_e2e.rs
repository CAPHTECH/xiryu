//! End-to-end BoDD conformance suite for Issue #403: OpenAPI / API Gateway
//! `domain extract openapi` / `auto`, built-in `guard openapi` pack (4 checks +
//! waivers), fail-closed exit 2 rejections, and v1→v2 auth relaxation via `diff`.

use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

use xiryu_forge_rs::json::{parse_json, Json};

static TMP_SEQ: AtomicUsize = AtomicUsize::new(0);

struct TempDir(PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Self {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("{prefix}-{}-{seq}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn write(&self, name: &str, body: &str) -> PathBuf {
        let p = self.0.join(name);
        std::fs::write(&p, body).expect("write temp file");
        p
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn run_xiryu(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_xiryu"))
        .args(args)
        .output()
        .expect("run xiryu")
}

const SAFE_YAML: &str = r#"
openapi: "3.0.3"
servers:
  - url: https://api.example.com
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
"#;

const SAFE_JSON: &str = r#"{
  "openapi": "3.1.0",
  "servers": [{ "url": "https://api.example.com" }],
  "components": {
    "securitySchemes": {
      "bearerAuth": { "type": "http", "scheme": "bearer" }
    }
  },
  "security": [{ "bearerAuth": [] }],
  "paths": {
    "/orders": {
      "get": { "responses": { "200": { "description": "ok" } } }
    }
  }
}"#;

const UNSAFE_YAML: &str = r#"
openapi: "3.0.3"
servers:
  - url: http://api.example.com
components:
  securitySchemes:
    qKey:
      type: apiKey
      in: query
      name: api_key
    bearerAuth:
      type: http
      scheme: bearer
paths:
  /admin/users:
    get:
      responses:
        "200":
          description: ok
  /items:
    get:
      security:
        - {}
        - bearerAuth: []
      responses:
        "200":
          description: ok
"#;

/// Oracle: `[Q1]`/`[Q2]` `domain extract openapi` and `auto` work for both YAML and JSON,
/// and extracted facts verify cleanly under `check --domain config_policy`.
#[test]
fn domain_extract_openapi_yaml_and_json_plus_auto_detect() {
    let dir = TempDir::new("xiryu-openapi-ext");
    let yaml_path = dir.write("openapi.yaml", SAFE_YAML);
    let json_path = dir.write("openapi.json", SAFE_JSON);
    let out_yaml = dir.0.join("facts_yaml.dsl");
    let out_json = dir.0.join("facts_json.dsl");

    for (fmt, input, out_dsl) in [
        ("openapi", &yaml_path, &out_yaml),
        ("auto", &json_path, &out_json),
    ] {
        let r = run_xiryu(&[
            "domain",
            "extract",
            fmt,
            input.to_str().expect("utf8"),
            "-o",
            out_dsl.to_str().expect("utf8"),
        ]);
        assert_eq!(
            r.status.code(),
            Some(0),
            "fmt={fmt} stderr={}",
            String::from_utf8_lossy(&r.stderr)
        );
        let policy = dir.write(
            &format!("policy_{fmt}.dsl"),
            &format!(
                "mode bmc\nsteps 0\ninclude {}\nforbid_flag has_unauthenticated_endpoint\nrequire_auth ep_get_orders_auth\n",
                out_dsl.file_name().expect("file").to_str().expect("utf8")
            ),
        );
        let c = run_xiryu(&["check", "--domain", "config_policy", policy.to_str().expect("utf8")]);
        assert_eq!(
            c.status.code(),
            Some(0),
            "check stderr={}\nstdout={}",
            String::from_utf8_lossy(&c.stderr),
            String::from_utf8_lossy(&c.stdout)
        );
        assert!(String::from_utf8_lossy(&c.stdout).contains("[xiryu] Result: VERIFIED"));
    }
}

/// Oracle: `[Q4]` `guard --json openapi` returns PASS (exit 0) on safe spec and FAIL (exit 1)
/// with all 4 check IDs on unsafe spec.
#[test]
fn guard_openapi_safe_passes_and_unsafe_fails_all_four_checks() {
    let dir = TempDir::new("xiryu-openapi-guard");
    let safe_p = dir.write("openapi_safe.yaml", SAFE_YAML);
    let unsafe_p = dir.write("openapi_unsafe.yaml", UNSAFE_YAML);

    let r_safe = run_xiryu(&["guard", "--json", "openapi", safe_p.to_str().expect("utf8")]);
    assert_eq!(
        r_safe.status.code(),
        Some(0),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r_safe.stderr),
        String::from_utf8_lossy(&r_safe.stdout)
    );
    let doc_safe = parse_json(&String::from_utf8(r_safe.stdout).expect("utf8")).expect("json");
    assert_eq!(doc_safe.get("result").and_then(Json::as_str), Some("PASS"));

    let r_bad = run_xiryu(&["guard", "--json", "openapi", unsafe_p.to_str().expect("utf8")]);
    assert_eq!(
        r_bad.status.code(),
        Some(1),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r_bad.stderr),
        String::from_utf8_lossy(&r_bad.stdout)
    );
    let out_str = String::from_utf8(r_bad.stdout).expect("utf8");
    for cid in [
        "openapi.require-auth",
        "openapi.no-unauth-admin",
        "openapi.no-http-server",
        "openapi.no-query-apikey",
    ] {
        assert!(out_str.contains(cid), "missing check id {cid} in:\n{out_str}");
    }
}

/// Oracle: `[Q4]` intentional public `/health` endpoint can be waived via `xiryu-guard-waivers/v1`.
#[test]
fn guard_openapi_waiver_allows_intentional_public_health_endpoint() {
    let dir = TempDir::new("xiryu-openapi-waiver");
    let spec = dir.write(
        "openapi.yaml",
        r#"
openapi: "3.0.3"
servers:
  - url: https://api.example.com
paths:
  /health:
    get:
      security: []
      responses:
        "200":
          description: ok
"#,
    );
    let waivers = dir.write(
        "waivers.toml",
        &format!(
            r#"
schema = "xiryu-guard-waivers/v1"

[[waiver]]
target = "{}"
check = "openapi.require-auth"
reason = "Public liveness probe (test)"
expires = 2099-12-31
"#,
            spec.to_str().expect("utf8")
        ),
    );
    let r = run_xiryu(&[
        "guard",
        "--json",
        "openapi",
        "--waivers",
        waivers.to_str().expect("utf8"),
        spec.to_str().expect("utf8"),
    ]);
    assert_eq!(
        r.status.code(),
        Some(0),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r.stderr),
        String::from_utf8_lossy(&r.stdout)
    );
}

/// Oracle: `[Q1]` Swagger 2.0, external `$ref`, and unknown security scheme fail closed with exit 2.
#[test]
fn openapi_fail_closed_exit_2_on_swagger2_external_ref_and_unknown_scheme() {
    let dir = TempDir::new("xiryu-openapi-err");
    let cases = [
        ("swagger2.yaml", "swagger: \"2.0\"\npaths: {}\n"),
        (
            "ext_ref.yaml",
            "openapi: \"3.0.3\"\npaths:\n  /a:\n    $ref: \"https://example.com/ext.yaml#/a\"\n",
        ),
        (
            "unknown_scheme.yaml",
            "openapi: \"3.0.3\"\npaths:\n  /a:\n    get:\n      security:\n        - nope: []\n      responses:\n        \"200\":\n          description: ok\n",
        ),
    ];
    for (name, body) in cases {
        let p = dir.write(name, body);
        let r_ext = run_xiryu(&["domain", "extract", "openapi", p.to_str().expect("utf8")]);
        assert_eq!(r_ext.status.code(), Some(2), "extract {name}");
        assert!(!r_ext.stderr.is_empty(), "extract {name}");

        let r_guard = run_xiryu(&["guard", "openapi", p.to_str().expect("utf8")]);
        assert_eq!(r_guard.status.code(), Some(2), "guard {name}");
    }
}

/// Oracle: `[Q5]` v1→v2 auth relaxation extracted via `domain extract openapi` is detected by `xiryu diff`.
#[test]
fn openapi_v1_to_v2_auth_relaxation_detected_by_diff() {
    let dir = TempDir::new("xiryu-openapi-diff");
    let v1 = dir.write(
        "openapi_v1.yaml",
        r#"
openapi: "3.0.3"
components:
  securitySchemes:
    oauth:
      type: oauth2
paths:
  /orders:
    get:
      security:
        - oauth: ["orders:read", "tenant:check"]
      responses:
        "200":
          description: ok
"#,
    );
    let v2 = dir.write(
        "openapi_v2.yaml",
        r#"
openapi: "3.0.3"
components:
  securitySchemes:
    oauth:
      type: oauth2
paths:
  /orders:
    get:
      security: []
      responses:
        "200":
          description: ok
"#,
    );
    let f1 = dir.0.join("v1_facts.dsl");
    let f2 = dir.0.join("v2_facts.dsl");
    for (src, dst) in [(&v1, &f1), (&v2, &f2)] {
        let r = run_xiryu(&[
            "domain",
            "extract",
            "openapi",
            src.to_str().expect("utf8"),
            "-o",
            dst.to_str().expect("utf8"),
        ]);
        assert_eq!(r.status.code(), Some(0), "{}", String::from_utf8_lossy(&r.stderr));
    }
    let m1 = dir.write(
        "m1.dsl",
        "mode bmc\nsteps 1\ninclude v1_facts.dsl\nvar served_unauth\ninit not served_unauth\naction call_orders: not ep_get_orders_auth and not served_unauth => next.served_unauth\nforbid false\n",
    );
    let m2 = dir.write(
        "m2.dsl",
        "mode bmc\nsteps 1\ninclude v2_facts.dsl\nvar served_unauth\ninit not served_unauth\naction call_orders: not ep_get_orders_auth and not served_unauth => next.served_unauth\nforbid false\n",
    );
    let obs = dir.write("obs.toml", "schema = \"xiryu-diff-obs/v1\"\nobserve = [\"served_unauth\"]\n");
    let d = run_xiryu(&[
        "diff",
        "--domain",
        "config_policy",
        "--obs",
        obs.to_str().expect("utf8"),
        "--json",
        m1.to_str().expect("utf8"),
        m2.to_str().expect("utf8"),
    ]);
    assert_eq!(
        d.status.code(),
        Some(1),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&d.stderr),
        String::from_utf8_lossy(&d.stdout)
    );
}
