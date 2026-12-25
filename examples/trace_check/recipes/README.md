# Real-Runtime `trace-map` Recipes (`xiryu-trace-map/v1`)

Minimal, copy-ready `xiryu-trace-map/v1` mappings and fixtures for four widely used structured log formats.
No custom agent SDK or `xiryu-stdio/v1` driver is required.

| Format | Map file | Spec & domain | Fixture & outcome | Exit |
| :--- | :--- | :--- | :--- | :---: |
| OpenTelemetry OTLP JSON (`ExportTraceServiceRequest`) | `otel_otlp_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `otel_otlp_conforms.json` → `CONFORMS` (4/5 actions; `reject` unobserved) | 0 |
| OpenTelemetry OTLP JSON + `--require-action reject` | `otel_otlp_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `otel_otlp_conforms.json` → `INVALID_TRACE` (`MISSING_REQUIRED_ACTION`) | 5 |
| OpenTelemetry OTLP JSON (audit skipped) | `otel_otlp_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `otel_otlp_invalid_bypass.json` → `INVALID_TRACE` (`GUARD_FALSE`) | 5 |
| TypeScript `pino` JSONL | `pino_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `pino_conforms.jsonl` → `CONFORMS` (4/5 actions; `reject` unobserved) | 0 |
| TypeScript `pino` JSONL (renamed `event` → `event_name`, strict) | `pino_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `pino_drifted.jsonl` → `INVALID_TRACE` (`UNMAPPED_FIELD`) | 5 |
| TypeScript `pino` JSONL (renamed `event` → `event_name`, `unmapped_fields = "allow"`) | `pino_allow_extra_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `pino_drifted.jsonl` → `INVALID_TRACE` (`NO_MATCHED_EVENTS`) | 5 |
| Go `log/slog` JSONL (`slog.Group("order", ...)`) | `slog_order_map.toml` | `examples/declarative/order_unsafe.dsl` (`examples/declarative/order_flow.toml`) | `slog_order_violation.jsonl` → `PROPERTY_VIOLATED` (`F1`) | 1 |
| Python `structlog` JSONL (`partition_by` + `require_actions`) | `structlog_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `structlog_cases.jsonl` → `CONFORMS` (2/2 partitions, 5/5 actions) | 0 |
| Python `structlog` JSONL (missing required `audit`, `pay`) | `structlog_map.toml` | `examples/trace_refine/approval.dsl` (`state_machine`) | `structlog_missing_audit.jsonl` → `INVALID_TRACE` (`MISSING_REQUIRED_ACTION`) | 5 |

## Run from repository root

```sh
x=xiryu-forge-rs/target/release/xiryu
r=examples/trace_check/recipes

# OpenTelemetry OTLP JSON (nested `records`, order-independent `any(...)`, fail-closed `case`)
"$x" trace check --domain state_machine --map "$r/otel_otlp_map.toml" --json examples/trace_refine/approval.dsl "$r/otel_otlp_conforms.json"
"$x" trace check --domain state_machine --map "$r/otel_otlp_map.toml" --require-action reject --json examples/trace_refine/approval.dsl "$r/otel_otlp_conforms.json"
"$x" trace check --domain state_machine --map "$r/otel_otlp_map.toml" --json examples/trace_refine/approval.dsl "$r/otel_otlp_invalid_bypass.json"

# TypeScript `pino` JSONL (strict rejection vs `NO_MATCHED_EVENTS` drift check)
"$x" trace check --domain state_machine --map "$r/pino_map.toml" --jsonl --json examples/trace_refine/approval.dsl "$r/pino_conforms.jsonl"
"$x" trace check --domain state_machine --map "$r/pino_map.toml" --jsonl --json examples/trace_refine/approval.dsl "$r/pino_drifted.jsonl"
"$x" trace check --domain state_machine --map "$r/pino_allow_extra_map.toml" --jsonl --json examples/trace_refine/approval.dsl "$r/pino_drifted.jsonl"

# Go `log/slog` JSONL (nested group object; valid step that violates a safety property)
"$x" trace check --domain examples/declarative/order_flow.toml --map "$r/slog_order_map.toml" --jsonl --json examples/declarative/order_unsafe.dsl "$r/slog_order_violation.jsonl"

# Python `structlog` JSONL (`partition_by` + map-level `require_actions`)
"$x" trace check --domain state_machine --map "$r/structlog_map.toml" --jsonl --json examples/trace_refine/approval.dsl "$r/structlog_cases.jsonl"
"$x" trace check --domain state_machine --map "$r/structlog_map.toml" --jsonl --json examples/trace_refine/approval.dsl "$r/structlog_missing_audit.jsonl"
```

## Notes on scope and drift

- Always start with `unmapped_fields = "reject"` and an explicit `ignore` list for transport metadata (`level`, `time`, `pid`, `hostname`, `spanId`, etc.). Even with `unmapped_fields = "allow"`, a renamed `action` field fails closed with `NO_MATCHED_EVENTS` (exit 5) when 0 transition records match a declared action.
- For OpenTelemetry OTLP JSON, `case { ... }` without an `else` branch ensures missing or duplicated attributes fail with `MAP_NOT_TOTAL` (exit 5) instead of silently defaulting.
- `CONFORMS` covers only the recorded steps; unobserved actions/states, `ignore`d fields, and unlogged execution paths remain `unmodeled` unless gated with `require_actions` / `--require-action`.
- If a trace omits spec variables (`hidden`) or needs stutter `rank`, use `xiryu trace refine` with `obs.toml` instead.
- Do not write a DSFL model when a plain calculation, stateless transform, or 1:1 rewrite already has an existing implementation oracle — use differential testing instead (see [`docs/dsfl-adoption.ja.md`](../../../docs/dsfl-adoption.ja.md)).
