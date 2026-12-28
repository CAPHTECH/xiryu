# Security Modeling with `security_protocol`

Use the built-in zero-Python declarative template **`security_protocol`** (`xiryu-forge/declarative_templates/security_protocol.toml`, `extends = "protocol"`, `maps = true`, `pools = true`, `queues = true`, `bags = true`) to model trust boundaries, attacker/environment actions, dependency outages, TTL replay windows, post-compromise revocation, and explicit confidentiality labels.

Runnable paired safe/unsafe examples live under `examples/security/` (`fail_open_{safe,unsafe}.dsl`, `ttl_replay_{safe,unsafe}.dsl`, `revocation_{safe,unsafe}.dsl`, `info_flow_{safe,unsafe}.dsl`).

## How to Run

```sh
x=xiryu-forge-rs/target/release/xiryu

# Validate the built-in template acceptance gate (9/9 examples, 1-step DRAT TV)
"$x" domain check security_protocol

# Verify safe (exit 0, VERIFIED) and unsafe (exit 1, VIOLATION) models
"$x" check --domain security_protocol examples/security/fail_open_safe.dsl
"$x" check --domain security_protocol examples/security/fail_open_unsafe.dsl

# Confirm a Fail-Closed fix did not break legitimate access (exit 0, SATISFIED)
"$x" capability --domain security_protocol \
  --capability "legit_access: verify_ok -> grant_checked" \
  examples/security/fail_open_safe.dsl

# Check bounded observational uniqueness over safety-satisfying runs (exit 0, NO_DIVERGENCE)
"$x" ambiguity --domain security_protocol \
  --input-actions dep_outage,dep_recover \
  --internal-actions verify_ok,grant_checked,revoke_access \
  --observe access_granted \
  examples/security/fail_open_safe.dsl

# Run DRAT-certified structural audit
"$x" structure --domain security_protocol examples/security/fail_open_safe.dsl
```

## Reusable Macros

- **`[exprs.*]`**: `boundary_bypassed(granted, verified)`, `stale_cache_accept(token_age, cache_ttl)`
- **`[properties.*]`**: `forbid_fail_open <access_granted> <dep_healthy> [when ...]`, `forbid_boundary_bypass <cond> [when ...]`, `forbid_secret_leak <leaked_cond> [when ...]`, `forbid_replay_accept <replay_cond> [when ...]`, `revocation_converges <revoked> -> <denied>`

## Standard Attacker / Environment Patterns

- **Replay / reorder / drop**: `bag net cap N of (...)` with attacker actions `duplicate net <tok>` and `drop net <tok>`.
- **Parameter / session swap**: attacker-controlled index variable (`enum cur`) feeding symbolic reads/writes (`req_label[cur]`, `active_sess[u]`).
- **Fail-Open on dependency outage/timeout**: `dep_healthy` transitions false at any step; require `forbid_fail_open` AND confirm positive access with `capability`.
- **TTL inversion**: bounded `int token_age`, `token_ttl`, `cache_ttl` with `tick` to expose `cache_ttl < token_ttl` replay windows.
- **Post-compromise revocation**: symbolic writes (`set revoked[u]`, `clear active_sess[u]`) with `weak_fair` propagation and `revocation_converges` in `mode ltl_complete`.

## Threat Enumeration Checklist

- [ ] Network attacker modeled (duplicate, reorder, drop via `bag`)?
- [ ] Cross-session / cross-tenant index or parameter swap modeled?
- [ ] Dependency timeout / outage modeled (Fail-Open checked + legitimate path verified with `capability`)?
- [ ] Abstract clock / TTL eviction order modeled (`cache_ttl >= token_ttl`)?
- [ ] Post-compromise revocation propagation and re-issuance blocking modeled (with honest fairness assumptions)?
- [ ] Assumptions (`assume` / `rule` / `weak_fair`) audited with `xiryu meta` so they do not mask real violations?

## What Output Establishes & What Remains Unchecked

- **Establishes**: Path A (`.xry`) and Path B (`SemExpr`) agreed under kernel-certified 1-step DRAT TV (`Assurance: declarative+tv+explore`), and the stated `forbid_*` / `revocation_converges` properties hold (or are violated with a replayed counterexample) **within the modeled actions, bounds, and assumptions**.
- **Unmodeled attack surfaces are invisible**: any attack path omitted from the `.dsl` model will never produce a counterexample (avoid false sense of security).
- **Explicit vs. implicit information flow**:
  - Explicit label leaks (`secret` data routed to a `public` egress) are 1-trace safety properties checked directly by `xiryu check`.
  - **Implicit flows** (timing side channels, error-message oracles, user enumeration across two secret values) are **2-trace hyperproperties** and are **NOT** detected by standard 1-trace `check`. `xiryu ambiguity` can inspect bounded observable-output divergence among safety-satisfying runs with identical external inputs, but real-time timing and unmodeled side channels remain unchecked.
- **Out of scope (`unmodeled`)**: cryptographic algorithm/implementation security, memory safety, SQLi/XSS string taint vulnerabilities, and natural-language prompt injection. Pair xiryu with SAST, DAST, fuzzing, and cryptographic review.

## Code-Level Logical Security (`examples/security/code_logic/`)

Connect models to executable code, concurrency races, audit logs, and source-execution attestation (Issue #398):

- **Write from requirements & threat models BEFORE reading implementation code**: never let an AI transcribe existing code into a DSFL (risking encoding bugs as specs or inventing guards the code lacks).
- **Keep independent code review** even after conformance and contract checks pass.
- **Tool boundaries**: leave taint flows (SQLi/XSS), sinks, and secrets to **SAST** (CodeQL/Semgrep); crashers/parsers to **Fuzzing/DAST**; memory safety/ownership to **language type systems**. Use **xiryu** for multi-step BOLA/IDOR authorization logic, parallel TOCTOU races (`NON_LINEARIZABLE`), audit-log bypasses (`trace check --map --require-action`), mock-trap attestation (`trace attest --lcov --src-root`, exit `4` `UNATTESTED_SOURCE_EXECUTION`; native Rust since Issue #457 Step 2), and PR contract/drift gates (`contract check` + optional loose `codegraphen` bridge over `code_refs` in `xiryu-evidence/v1`).
- **Unmodeled**: thread interleavings and execution paths not driven by the conformance driver, unlogged bypasses outside WORM audit sinks, branch coverage inside an attested function (`BRDA`), SAST/taint/memory safety, and cryptographic implementation bugs.

## Multi-Vendor API Security (`examples/security/multi_vendor/`)

Five paired unsafe/safe scenarios across asynchronous vendor boundaries (Issue #402):

1. **Webhook order / duplicate / TTL inversion** (`webhook_{unsafe,safe}.dsl`, `webhook_capabilities.txt`, `webhook_ambiguity.dsl`): combine `check`, `capability`, and `ambiguity` (`DIVERGENT` exit `1` flags unspecified dedup vs. double-ship).
2. **OAuth 2.0 / OIDC multi-IdP Mix-up** (`oauth_mixup_{unsafe,safe}.dsl`): bind `callback_iss == expected_idp` to `state` before issuing a session.
3. **Cross-boundary IdP × Payment × App Fail-Open & post-refund revocation** (`cb_{idp,pay,app}.dsl`, `cross_boundary_{unsafe,safe}.toml`, `cb_app_judgments.json`): `compose` with `external` classification plus `judgment`.
4. **Zombie data / PII resurrection** (`zombie_pii_{unsafe,safe}.dsl`): `bag` delayed SaaS sync retries guarded by a `tombstoned` flag.
5. **API drift & key-rotation order** (`drift_{v1,v2}.dsl`, `drift_allow.toml`, `drift_judgments_{v1,tampered}.json`, `key_rotation_{unsafe,safe}.dsl`): `diff --allow` (`ALLOWED`, exit `0`), `judgment --baseline` (`TAMPERED`, exit `1`), and expand-switch-retire rotation ordering.

- **Unmodeled**: live SaaS HTTP traffic, vendor SDKs, cryptographic algorithms, TLS termination, and JWT/signature parser bugs. `compose` uses bounded explicit product search (no liveness or DRAT product certificate).

## Organization Governance & Proof-Bundle Audit (`examples/security/governance/`)

For Break-glass 2-person approval, CI/CD release governance, `CODEOWNERS`/Branch Protection against policy tampering, and solver-free `--proof-bundle` / `--recheck-bundle` third-party audit packets, see [contract-gate.md](contract-gate.md#governance-policy-tampering-defense--proof-bundle-audit-examplessecuritygovernance) and `examples/security/governance/README.md` (Issue #405).

## Empirical Evaluation & Blind Spots (`research/security-eval/`)

See `research/security-eval/README.md` (Issue #406) for the reproducible 18-case security evaluation (`9/9` defects detected, `2/2` fail-closed refusals, `0/4` benign false alarms, `3/3` documented blind spots passing `exit 0` — implicit timing/error side channels, SQLi/XSS taint outside `obs.toml`, and unlogged bypasses absent from JSONL — total 0.82 s). Always route taint/secrets to SAST, single-resource IaC/CVE scans to Checkov/Trivy, and crashers to fuzzing/DAST.
