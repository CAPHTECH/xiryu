# Multi-Vendor API Composition (`examples/composition/multi_vendor/`)

Demonstrates `xiryu compose` over declarative components with container variables (`map`, `struct`), nondeterministic external API responses (`ok` / `timeout` / `err`), and optional `external` action classification (Issue #401).

- `idp.dsl`: IdP revocation state (`map revoked : alice | bob -> bool = false`)
- `pay.dsl`: External payment API (`enum resp = idle | ok | timeout | err`, nondeterministic `charge_api`)
- `app.dsl`: Application authorization (`struct cfg { fail_closed: bool = true }`, `grant` / `deny`)
- `safe.toml`: Guards `app.grant` on `idp.revoked[alice] = false`, `pay.resp = "ok"`, and `app.cfg.fail_closed = true`
- `unsafe.toml`: Omits the `pay.resp = "ok"` guard (Fail-Open on `timeout`)

## Run

```sh
x=xiryu-forge-rs/target/release/xiryu
d=examples/composition/multi_vendor

"$x" compose --json --graph "$d/safe.toml"         # SAFE, exit 0
"$x" compose --json "$d/unsafe.toml"               # VIOLATION, exit 1 (fail_open_timeout)
"$x" compose --json "$d/safe.toml" "$d/unsafe.toml" # CHANGED, exit 1 (delta.impact.external_actions + first_divergence)
"$x" compose --json --depth 1 "$d/safe.toml"       # INCOMPLETE, exit 3
```

## Scope & Limits

- Explicit product exploration (`[xiryu] Scope: explicit product exploration`): **no DRAT kernel proof** covers the product graph (each declarative component still passes 1-step DRAT TV on import).
- Finite local import budgets (`4096` states, `100_000` state/action pairs, `4096` bad valuations, `256` nondeterministic branches/step) exit `2` on overflow; product limits (`--depth` / `--max-tuples`) exit `3` (`INCOMPLETE`).
- `queue` / `bag` internals (`is_container_internal`), `raw_trans`, fairness, and temporal/liveness properties are rejected (`ERROR`, exit `2`); no liveness property transfers to the product.
- When `external` is omitted from a manifest, `xiryu-compose/v1` emits no `external_actions` or `external` keys (full backward compatibility).
