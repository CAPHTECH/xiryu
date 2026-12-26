# OpenAPI 3.x / API Gateway Security Verification (`examples/api/openapi_security/`)

Demonstrates `xiryu domain extract openapi` (and `auto` format detection) plus the built-in
data-only `xiryu guard openapi` pack (Issue #403).

## Files

| File | Purpose |
| :--- | :--- |
| `openapi_safe.yaml` | OpenAPI 3.0.3 spec with HTTPS server (plus loopback `http://localhost`), Bearer/OAuth2 auth on all routes incl. `/admin/audit` (`PASS`, exit `0`) |
| `openapi_unsafe.yaml` | Triggers all 4 checks: non-loopback `http://`, query `apiKey`, unauthenticated `/admin/users`, `{}` anonymous OR branch on `/items`, plus `x-amazon-apigateway-auth: { type: NONE }` and `callbacks` on `/public-hook` (`FAIL`, exit `1`) |
| `openapi_public_health.yaml` | Authenticated `/orders` plus intentional public `/health` (`security: []`) |
| `waivers.toml` | `xiryu-guard-waivers/v1` waiving `openapi.require-auth` for `openapi_public_health.yaml` (`PASS`, exit `0` with `--waivers`) |
| `openapi_v1.yaml` / `openapi_v2_relaxed.yaml` | v1→v2 auth relaxation (2 OAuth2 scopes → `security: []`) for `xiryu diff` (`REMOVED`, exit `1`) |
| `policy_v1.dsl` / `policy_v2.dsl` | Minimal `config_policy` wrapper models including extracted `v1_facts.dsl` / `v2_facts.dsl` |

## Commands (run from repository root)

```sh
XIRYU_BIN=./xiryu-forge-rs/target/release/xiryu

# 1. Safe spec: PASS (exit 0)
"$XIRYU_BIN" guard openapi examples/api/openapi_security/openapi_safe.yaml

# 2. Unsafe spec: FAIL (exit 1) — reports all 4 check IDs
"$XIRYU_BIN" guard openapi examples/api/openapi_security/openapi_unsafe.yaml

# 3. Intentional public /health waived via xiryu-guard-waivers/v1: PASS (exit 0)
"$XIRYU_BIN" guard openapi \
  --waivers examples/api/openapi_security/waivers.toml \
  examples/api/openapi_security/openapi_public_health.yaml

# 4. Extract facts (YAML/JSON, explicit `openapi` or `auto`) and check with `config_policy`
tmp=$(mktemp -d)
"$XIRYU_BIN" domain extract openapi examples/api/openapi_security/openapi_safe.yaml -o "$tmp/safe_facts.dsl"
cat > "$tmp/safe_policy.dsl" <<'EOF'
mode bmc
steps 0
include safe_facts.dsl
forbid_flag has_unauthenticated_endpoint
forbid_flag has_unauthenticated_admin_endpoint
forbid_flag has_insecure_http_server
forbid_flag has_query_apikey_scheme
require_auth ep_get_orders_auth
require_auth ep_get_admin_audit_auth
EOF
"$XIRYU_BIN" check --domain config_policy "$tmp/safe_policy.dsl"   # VERIFIED (exit 0)

# 5. Detect v1 -> v2 auth relaxation with `xiryu diff`
"$XIRYU_BIN" domain extract openapi examples/api/openapi_security/openapi_v1.yaml -o "$tmp/v1_facts.dsl"
"$XIRYU_BIN" domain extract openapi examples/api/openapi_security/openapi_v2_relaxed.yaml -o "$tmp/v2_facts.dsl"
cp examples/api/openapi_security/policy_v1.dsl examples/api/openapi_security/policy_v2.dsl "$tmp/"
"$XIRYU_BIN" diff --domain config_policy --json "$tmp/policy_v1.dsl" "$tmp/policy_v2.dsl"   # exit 1
rm -rf "$tmp"
```

## Scope / unmodeled

- Extracts **static OpenAPI 3.0 / 3.1 declarations** (`openapi`, `servers`, `components.securitySchemes`,
  root/operation `security`, `paths.<path>.<method>`, `callbacks`, `tags`, `x-internal`, `x-visibility`,
  `x-amazon-apigateway-auth`) and resolves **local `#/...` `$ref` pointers only** (external URL/file `$ref`,
  Swagger 2.0, unknown security schemes, and sanitized identifier collisions fail closed with exit `2`).
- Does **not** verify runtime auth middleware, JWT signature/audience/expiry validation, OAuth2 scope
  enforcement in handlers, API Gateway plugin code, external `$ref` files, or traffic/TLS termination outside
  the declared `servers[].url`.
- `ep_<id>_min_scopes` uses `0..max(min_scopes, 8)` so `xiryu diff` across OpenAPI versions with different
  scope counts keeps matching `int` state domains.
