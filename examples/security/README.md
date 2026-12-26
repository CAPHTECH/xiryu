# Security Protocol Examples (`examples/security/`)

Runnable zero-Python security verification examples using the built-in `security_protocol` declarative DSFL template (`xiryu-forge/declarative_templates/security_protocol.toml`, Issue #400).

## Quick Verification

```sh
x=xiryu-forge-rs/target/release/xiryu

# 1. Built-in template acceptance gate (9/9 examples with 1-step DRAT TV)
"$x" domain check security_protocol

# 2. Paired safe (exit 0, VERIFIED) / unsafe (exit 1, VIOLATION) checks
"$x" check --domain security_protocol examples/security/fail_open_safe.dsl
"$x" check --domain security_protocol examples/security/fail_open_unsafe.dsl

"$x" check --domain security_protocol examples/security/ttl_replay_safe.dsl
"$x" check --domain security_protocol examples/security/ttl_replay_unsafe.dsl

"$x" check --domain security_protocol examples/security/revocation_safe.dsl
"$x" check --domain security_protocol examples/security/revocation_unsafe.dsl

"$x" check --domain security_protocol examples/security/info_flow_safe.dsl
"$x" check --domain security_protocol examples/security/info_flow_unsafe.dsl

# 3. Positive capability: Fail-Closed still allows legitimate verified access (exit 0, SATISFIED)
"$x" capability --domain security_protocol \
  --capability "legit_access: verify_ok -> grant_checked" \
  examples/security/fail_open_safe.dsl

# 4. Observational uniqueness check on safety-satisfying runs (exit 0, NO_DIVERGENCE within depth <= 1)
"$x" ambiguity --domain security_protocol \
  --input-actions dep_outage,dep_recover \
  --internal-actions verify_ok,grant_checked,revoke_access \
  --observe access_granted \
  examples/security/fail_open_safe.dsl

# 5. Structural audit (1-step DRAT TV, coverage, determinism, SCCs)
"$x" structure --domain security_protocol examples/security/fail_open_safe.dsl
```

## Example Matrix

| Scenario | Safe (`exit 0`) | Unsafe (`exit 1`) | Key Pattern |
| :--- | :--- | :--- | :--- |
| **Fail-Open / Outage** | `fail_open_safe.dsl` (`induction`, `VERIFIED`) | `fail_open_unsafe.dsl` (`bmc`, `VIOLATION`) | `forbid_fail_open` + `boundary_bypassed` under AuthZ/IdP outage |
| **TTL Replay** | `ttl_replay_safe.dsl` (`bmc` 7 steps, `VERIFIED`) | `ttl_replay_unsafe.dsl` (`bmc` 7 steps, `VIOLATION`) | `bag net` dup/drop + abstract `token_age` (`cache_ttl < token_ttl`) |
| **Post-Compromise Revocation** | `revocation_safe.dsl` (`ltl_complete`, `VERIFIED`) | `revocation_unsafe.dsl` (`ltl_complete`, `VIOLATION`) | Symbolic writes (`#399`) + `weak_fair` + `revocation_converges` |
| **Explicit Info-Flow Label** | `info_flow_safe.dsl` (`induction`, `VERIFIED`) | `info_flow_unsafe.dsl` (`bmc`, `VIOLATION`) | `map req_label` + session swap + `forbid_secret_leak` |

## Standard Attacker / Environment Patterns

- **Lossy/reordering/duplicating network**: model in-flight messages/tokens with `bag net cap N of (...)` and attacker actions `duplicate net <m>` and `drop net <m>`.
- **Cross-session parameter swap**: expose an attacker-controlled index variable (`enum cur`) feeding symbolic reads/writes (`req_label[cur]`, `active_sess[u]`).
- **Dependency outage / timeout**: model `dep_healthy` transitioning false at any point (`dep_outage`) and check `forbid_fail_open` alongside `capability` so Fail-Closed fixes do not deadlock legitimate traffic.
- **Abstract clock & TTL inversion**: use bounded `int token_age`, `token_ttl`, `cache_ttl` with a `tick` action to catch `cache_ttl < token_ttl` replay windows without real wall-clock state explosion.
- **Post-compromise revocation**: combine `map revoked`/`active_sess` symbolic writes with `weak_fair` propagation and `revocation_converges <revoked> -> <denied>` in `mode ltl_complete`.

## Threat Enumeration Checklist & Guarantee Limits

1. **Unmodeled attack surfaces are invisible**: a `VERIFIED` verdict covers only the actions, variables, and attackers written in the model. Always enumerate network, dependency, clock, session-swap, and revocation paths explicitly.
2. **`assume`/`rule` can hide real vulnerabilities**: unchecked assumptions prune states and transitions inside both BMC and k-Induction. Keep security requirements in `forbid_*` / `revocation_converges`, and audit assumptions with `xiryu meta`.
3. **Explicit vs. implicit information flow**:
   - **Explicit flow** (data carrying a confidentiality label routed to a lower-clearance sink) is a 1-trace safety property checked directly by `info_flow_*.dsl`.
   - **Implicit flow** (timing side channels, error-message oracles, user-enumeration differences across two secret inputs) is a **2-trace hyperproperty**. Standard 1-trace `xiryu check` does **not** catch it. Bounded observable-output divergence can be explored with `xiryu ambiguity` (over safety-satisfying runs with identical external inputs) or manual 2-copy self-composition; real-time timing remains unmodeled.
4. **Explicitly out of scope (`unmodeled`)**: cryptographic primitive soundness, memory safety bugs, SQLi/XSS string taint vulnerabilities, and natural-language prompt injection. Pair xiryu protocol/logic verification with SAST, DAST, fuzzing, and cryptographic review.
