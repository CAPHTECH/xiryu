# Polyglot Multi-Runtime Contract Demo

Verifies structured logs from **two different runtimes** — a TypeScript BFF (`pino` JSONL) and a Go API (`log/slog` JSONL) — against the **same** declarative `workflow` DSFL (`checkout_v1.dsl`), then diffs `checkout_v1.dsl` against a tightened `checkout_v2.dsl` to surface `code_refs` across both runtimes.

## Files

- `checkout_v1.dsl`: shared contract (max 2 auth retries) with `#: src:` references to `services/bff/src/checkout.ts` and `services/api/payment/handler.go`.
- `checkout_v2.dsl`: tightened contract (max 1 auth retry).
- `bff_pino_map.toml` / `bff_pino.jsonl`: TypeScript `pino` log projection and happy-path trace (0 retries).
- `api_slog_map.toml` / `api_slog.jsonl`: Go `log/slog` log projection and trace exercising 2 retries.

## Run from repository root

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/trace_check/polyglot

# 1. Verify both contract versions independently -> VERIFIED (exit 0)
"$x" check --domain workflow "$p/checkout_v1.dsl"
"$x" check --domain workflow "$p/checkout_v2.dsl"

# 2. Check TypeScript BFF (`pino`) and Go API (`log/slog`) logs against v1 -> CONFORMS (exit 0)
"$x" trace check --domain workflow --map "$p/bff_pino_map.toml" --jsonl --json "$p/checkout_v1.dsl" "$p/bff_pino.jsonl"
"$x" trace check --domain workflow --map "$p/api_slog_map.toml" --jsonl --json "$p/checkout_v1.dsl" "$p/api_slog.jsonl"

# 3. Diff v1 vs v2 -> REMOVED (exit 1) with affected_actions, affected_properties, and code_refs for both runtimes
"$x" diff --domain workflow --json "$p/checkout_v1.dsl" "$p/checkout_v2.dsl"

# 4. Re-check the Go API log (2 retries) against v2 -> INVALID_TRACE / GUARD_FALSE (exit 5)
"$x" trace check --domain workflow --map "$p/api_slog_map.toml" --jsonl --json "$p/checkout_v2.dsl" "$p/api_slog.jsonl"
```

Expected results:

- Step 1: `VERIFIED` (exit 0) for both `checkout_v1.dsl` (`13` states) and `checkout_v2.dsl` (`9` states), `INFINITE-STEP VERIFIED (k-Induction)` with 1-step DRAT TV (`8` obligations).
- Step 2: `CONFORMS` (exit 0) for both runtimes (`bff_pino.jsonl` observes 4/5 actions, flagging `retry_auth` as unobserved; `api_slog.jsonl` observes 5/5 actions).
- Step 3: `REMOVED` (exit 1) at step 3 with `affected_actions: ["retry_auth"]`, `affected_vars: ["auth_retries", "state"]`, `affected_properties: ["retry_limit"]`, and `code_refs` listing both `services/api/payment/handler.go` and `services/bff/src/checkout.ts`.
- Step 4: `INVALID_TRACE` (`GUARD_FALSE`, exit 5) at step 4 (`action \`retry_auth\` guard is false at step 3`).

## Non-goals and scope

- **No custom agent SDK required:** existing structured logs (`pino`, `log/slog`, OTLP JSON, `structlog`, etc.) are projected declaratively with `xiryu-trace-map/v1`; no `xiryu-stdio/v1` harness is needed.
- **When not to use DSFL:** if a 1:1 rewrite lets the old implementation serve as the oracle, prefer differential testing over writing a DSFL model (matching [`docs/dsfl-adoption.ja.md`](../../../docs/dsfl-adoption.ja.md)). Skip DSFL modeling for plain calculations or stateless transforms.
- **Author-declared `code_refs`:** `#: src:` entries reported by `xiryu diff --json` are author-declared hints showing which files/runtimes to inspect, not proof that the code matches the spec.
- **What stays `unmodeled`:** unlogged execution paths, `ignore`d metadata fields, unobserved actions/states, and post-change continuations remain unverified. Use `require_actions` / `--require-action` to fail closed when critical actions are absent from a log batch.
