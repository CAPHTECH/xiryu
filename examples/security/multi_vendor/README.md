# Multi-Vendor API Integration Security Pack (`examples/security/multi_vendor/`)

Five paired unsafe/safe scenarios demonstrating `check`, `ambiguity`, `capability`, `compose`,
`diff --allow`, and `judgment --baseline` across asynchronous multi-vendor APIs (Issue #402).

## Scenarios

| # | Scenario | Commands & Expected Verdict / Exit Code |
| :---: | :--- | :--- |
| 1 | **Webhook order/dup/TTL inversion** (`webhook_{unsafe,safe}.dsl`, `webhook_capabilities.txt`, `webhook_ambiguity.dsl`) | `check`: unsafe `1` / safe `0`; `capability`: `SATISFIED` `0`; `ambiguity`: `DIVERGENT` `1` |
| 2 | **OAuth 2.0 / OIDC multi-IdP Mix-up** (`oauth_mixup_{unsafe,safe}.dsl`) | `check`: unsafe `1` / safe `0` |
| 3 | **IdP × Payment × App Fail-Open & post-refund revocation** (`cb_{idp,pay,app}.dsl`, `cross_boundary_{unsafe,safe}.toml`, `cb_app_judgments.json`) | `compose`: unsafe `1` / safe `0`; `judgment`: `SATISFIED` `0` |
| 4 | **Zombie data / PII resurrection** (`zombie_pii_{unsafe,safe}.dsl`) | `check`: unsafe `1` / safe `0` |
| 5 | **API drift (`diff --allow` + `judgment --baseline`) & key-rotation order** (`drift_{v1,v2}.dsl`, `drift_allow.toml`, `drift_judgments_{v1,tampered}.json`, `key_rotation_{unsafe,safe}.dsl`) | `diff`: `1` / `diff --allow`: `ALLOWED` `0`; `judgment`: `0` / `--baseline` tampered: `1`; `check` rotation: unsafe `1` / safe `0` |

## Commands (run from repository root)

```sh
XIRYU_BIN=./xiryu-forge-rs/target/release/xiryu
D=examples/security/multi_vendor

# Scenario 1: Webhook out-of-order / TTL replay / capability / ambiguity
"$XIRYU_BIN" check --domain security_protocol "$D/webhook_unsafe.dsl"            # VIOLATION (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/webhook_safe.dsl"              # VERIFIED (exit 0)
"$XIRYU_BIN" capability --domain security_protocol \
  --req "$D/webhook_capabilities.txt" "$D/webhook_safe.dsl"                      # SATISFIED (exit 0)
"$XIRYU_BIN" ambiguity --domain security_protocol \
  --input-actions recv_paid_webhook --internal-actions dedup_drop,ship_order \
  --observe shipments "$D/webhook_ambiguity.dsl"                                 # DIVERGENT (exit 1)

# Scenario 2: OAuth 2.0 / OIDC multi-IdP Mix-up
"$XIRYU_BIN" check --domain security_protocol "$D/oauth_mixup_unsafe.dsl"        # VIOLATION (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/oauth_mixup_safe.dsl"          # VERIFIED (exit 0)

# Scenario 3: Cross-boundary IdP x Payment x App composition + judgment
"$XIRYU_BIN" compose "$D/cross_boundary_unsafe.toml"                             # VIOLATION (exit 1)
"$XIRYU_BIN" compose "$D/cross_boundary_safe.toml"                               # SAFE (exit 0)
"$XIRYU_BIN" judgment --domain security_protocol \
  --store "$D/cb_app_judgments.json" "$D/cb_app.dsl"                             # SATISFIED (exit 0)

# Scenario 4: Zombie data / PII resurrection after account deletion
"$XIRYU_BIN" check --domain security_protocol "$D/zombie_pii_unsafe.dsl"         # VIOLATION (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/zombie_pii_safe.dsl"           # VERIFIED (exit 0)

# Scenario 5: Vendor API drift (`diff --allow`), judgment baseline tampering, key rotation order
"$XIRYU_BIN" diff --domain security_protocol "$D/drift_v1.dsl" "$D/drift_v2.dsl"                  # REMOVED (exit 1)
"$XIRYU_BIN" diff --domain security_protocol --allow "$D/drift_allow.toml" \
  "$D/drift_v1.dsl" "$D/drift_v2.dsl"                                                             # ALLOWED (exit 0)
"$XIRYU_BIN" judgment --domain security_protocol \
  --store "$D/drift_judgments_v1.json" "$D/drift_v1.dsl"                                          # SATISFIED (exit 0)
"$XIRYU_BIN" judgment --domain security_protocol \
  --store "$D/drift_judgments_tampered.json" --baseline "$D/drift_judgments_v1.json" \
  "$D/drift_v1.dsl"                                                                               # TAMPERED (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/key_rotation_unsafe.dsl"                        # VIOLATION (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/key_rotation_safe.dsl"                          # VERIFIED (exit 0)
```

## Scope / unmodeled

- Pure finite-state models; zero external HTTP calls or vendor SDK dependencies.
- Cryptographic algorithms, TLS termination, and JWT/signature parser implementation bugs are
  unmodeled.
- `compose` checks explicit bounded product search (no liveness or DRAT product certificate);
  `ambiguity` searches safety-satisfying runs within the declared horizon and observations.
