# Check a log of full states (`xiryu trace check`)

## Choose the command

- `trace check`: the log has every variable of the spec at every step, in the names of the spec. No `obs.toml`.
- `trace check --map MAP.toml`: the log is structured JSON / JSONL from an existing service or test (different field/event names, optional `records` wrapper or `partition_by` multi-case log), with **every** spec variable mapped declaratively (`xiryu-trace-map/v1`). No `xiryu-stdio/v1` driver needed.
- `trace refine`: the log leaves variables out (`hidden`), needs `rank`, or has steps without an effect.
  See [trace refinement](trace-refine.md).
- `conformance`: xiryu drives a live target interactively over `xiryu-stdio/v1`.

SPEC is a `.xry` file. With `--domain NAME_OR_TOML` it is a declarative `.dsl` of a built-in domain or a `.toml` file,
and TRACE uses the names of that spec. A Python DSFL (`sql_migration`, `approval_flow`) exits 2.

## Run it

```sh
xiryu trace check --domain state_machine --jsonl examples/trace_refine/approval.dsl examples/trace_check/approval_paid.jsonl         # 0
xiryu trace check --domain examples/declarative/order_flow.toml --jsonl examples/declarative/order_unsafe.dsl examples/trace_check/order_not_reserved.jsonl   # 1
xiryu trace check --domain state_machine --jsonl examples/trace_refine/approval.dsl examples/trace_check/approval_not_audited.jsonl  # 5
xiryu check --domain workflow SPEC.dsl > cex.txt; xiryu trace check --domain workflow --from-cex FIXED.dsl cex.txt
```

One JSON line per step with `--jsonl`, or one document `{"steps": [...], "loop_start": N}`:

```json
{"state": {"state": "draft", "sod_ok": false, "audited": false}}
{"action": "submit", "state": {"state": "submitted", "sod_ok": false, "audited": false}}
```

## Names with `--domain`

- Variables and values: as declared. Pool fields are `nodes[0].up`, map cells `cnt[alice]`, a queue has `outbox.len`
  and `outbox[0]`. A counterexample prints some of them as `nodes__0__up`. Both work, and so do the names of the emitted `.xry`.
- Actions: the full label that `check` prints, such as `create_doc by tenant_a` or `boot__0`. A shortened name exits 2
  and the error lists the full ones. Leave `action` out if the log does not know it. The check then looks for one that fits.
- One variable under two names, a missing variable and an unknown name exit 2.

## Read the result

| Exit | Result | Meaning |
| :---: | :--- | :--- |
| 0 | `CONFORMS` | The log is a run of the spec and breaks no property |
| 1 | `PROPERTY_VIOLATED` | The log is a run of the spec and breaks a property |
| 5 | `INVALID_TRACE` | A step is no step of the spec. `Before that, violated at step N` (`earlier_violation` in the JSON) names a property that was already broken |
| 2 | error | No verdict |

`--expect-violation` swaps 0 and 1 and never changes 5. `--no-check-init` skips `init` and still checks `assume`.

With `--domain` the translation of the spec is validated first. Without a pass there is no verdict:
`DOMAIN MISMATCH` means that the two translations differ, `did not complete` that the kernel refused a proof. An error
that names CaDiCaL means that the solver failed.
Report `spec_domain` and `tv_obligations_checked` from the JSON along with `scope`.

`--from-cex` with `--domain` reads what `check --domain` prints, also with `--full-trace`. It refuses a `.xry`
counterexample, an INCONCLUSIVE trace and the output for several specs. Where `check` lists several fitting transitions
(`--a | b-->`), the check looks for one again.

## Project structured logs (`--map MAP.toml`, `xiryu-trace-map/v1`)

Use `--map` when your tests or service already emit structured JSON / JSONL events and you want to check them
directly against a `.xry` or declarative `--domain` `.dsl` without writing a custom converter script or a
`xiryu-stdio/v1` driver. It reuses `obs.toml`'s expression language (`case { ... }`, `coalesce`, `exists`,
`is_null`, `count`/`any`/`all`/`contains`, `object(...)`, `[ghost]`, `ignore`, and `unmapped_fields = "reject"`
by default).

```sh
xiryu trace check --domain state_machine --map examples/trace_check/approval_map.toml --jsonl examples/trace_refine/approval.dsl examples/trace_check/approval_raw_events.jsonl   # CONFORMS, exit 0 (4/5 actions observed; reject unobserved)
xiryu trace check --domain state_machine --map examples/trace_check/approval_map.toml --require-action reject --jsonl examples/trace_refine/approval.dsl examples/trace_check/approval_raw_events.jsonl   # INVALID_TRACE (MISSING_REQUIRED_ACTION), exit 5
xiryu trace check --domain state_machine --map examples/trace_check/approval_cases_map.toml --require-action reject --require-action pay --jsonl examples/trace_refine/approval.dsl examples/trace_check/approval_cases.jsonl # 2/2 conformed, 5/5 actions observed, exit 0
```

Supported top-level keys in `xiryu-trace-map/v1`:

- `schema = "xiryu-trace-map/v1"` (required)
- `records = "$.path"` (optional, JSON only; unwraps an array inside a wrapper object)
- `partition_by = "$.case_id"` (optional; splits one log into independent table-driven runs, resetting ghosts per case, adding `partition_count`, `failed_partition`, and `partitions` to the JSON report before `scope` / `unmodeled`)
- `action = "$.event"` (optional expression; paths read by `action` and `partition_by` are covered automatically)
- `init_action = "init"` (optional; requires `action`; allows this raw value on step 0 and discards it)
- `[actions]` (optional table `raw_event = "spec_action"`; requires `action`; every target must exist in the spec)
- `require_actions = ["submit", "pay"]` (optional array of declared spec action names; merged with repeatable CLI `--require-action ACTION`; checked across the whole batch when `partition_by` is set)
- `unmapped_fields = "reject" | "allow"` (default `"reject"`) and `ignore = ["$.ts"]`
- `[ghost.<name>]` (optional, same syntax as `xiryu-obs/v1`)
- `[map]` (required; must map **every** declared variable of the spec — `hidden` and `rank` are rejected with exit 2)

Projection and coverage reporting (added on `--map` runs in text output and `xiryu-trace-check/v1` JSON):

- `projection`: `input_records`, `projected_records`, `skipped_records`, `action_mapped`, `transition_records`, `matched_action_records`, `unmatched_action_records`, and `partition_count` (`null` unless `partition_by` is set).
- `coverage`: `declared_actions`, `observed_actions`, `unobserved_actions`, `inferred_action_steps`, `required_actions`, `missing_required_actions`, and `observed_states` / `unobserved_states` (values of an `enum` variable named `state`, or `null` when the spec has none). Unobserved actions are never automatically treated as bugs — they are reported as unverified in `scope` and `unmodeled` unless required via `require_actions` / `--require-action`.
- When `action` is configured in the map file, only explicitly matched action records (`inferred: false`) count as observed for `coverage` and `require_actions`; silently inferred actions from dropped fields do not mask drift.

Fail-closed outcomes:

- Exit `2`: invalid TOML/schema, unknown top-level key, `hidden`/`rank`, missing or undeclared variable in `[map]`, undeclared action target in `[actions]`, invalid/undeclared entry in `require_actions` or `--require-action`, `--require-action` without `--map`, `--map` combined with `--from-cex`, `--json-out` pointing to `--map`, empty input traces, undefined `$` path outside `exists`/`coalesce`, or type error.
- Exit `5` (`INVALID_TRACE`, never flipped by `--expect-violation`): `UNMAPPED_FIELD` (extra JSON field not covered or ignored), `MAP_NOT_TOTAL` (out-of-domain enum/int, missing/non-scalar `partition_by` key, missing/non-array `records`), `UNMAPPED_ACTION`, `UNEXPECTED_INIT_ACTION`, `NO_MATCHED_EVENTS` (`action` is mapped, there is at least 1 transition record, and 0 matched a declared action — e.g. renamed log field), or `MISSING_REQUIRED_ACTION` (one or more actions in `require_actions` / `--require-action` were not observed on valid steps; does not overwrite `PROPERTY_VIOLATED` exit 1 or step-level `INVALID_TRACE`).

Table-driven workflow: generate candidate paths with `capability --domain ... --test-paths --json`, run your
existing tests emitting one JSONL file with `case_id`, and check all cases in one command with `--map ... --jsonl`.

## AI agent operations pack (`examples/agent_ops/`)

Use the `workflow` and `state_machine` declarative templates (zero Python, no LLM-framework SDK) to model and
audit tool-call execution policies: read-only vs. destructive permissions, mandatory non-self human approval bound
to an argument digest (`args_digest == approved_digest`), at-most-once execution for irreversible actions via
idempotency keys, and crash/retry bounds.

```sh
xiryu check --domain workflow examples/agent_ops/tool_approval_unsafe.dsl          # VIOLATION, exit 1
xiryu check --domain workflow examples/agent_ops/tool_approval_safe.dsl            # VERIFIED (k-induction), exit 0
xiryu check --domain state_machine examples/agent_ops/retry_idempotency_unsafe.dsl # VIOLATION, exit 1
xiryu check --domain state_machine examples/agent_ops/retry_idempotency_safe.dsl   # VERIFIED (k-induction), exit 0
xiryu capability --domain workflow --capability "run_readonly by llm_agent" --capability "propose_destructive by llm_agent -> approve_destructive by reviewer -> execute_destructive by llm_agent" examples/agent_ops/tool_approval_safe.dsl # SATISFIED, exit 0
xiryu structure --domain state_machine --checks idempotence,scc --terminal "state == done or state == failed" --monotone exec_count --monotone retries examples/agent_ops/retry_idempotency_safe.dsl # PASS, exit 0
xiryu trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl examples/agent_ops/tool_approval_safe.dsl examples/agent_ops/tool_call_conforming.jsonl         # CONFORMS, exit 0
xiryu trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl examples/agent_ops/tool_approval_unsafe.dsl examples/agent_ops/tool_call_tampered_invalid.jsonl # PROPERTY_VIOLATED, exit 1
xiryu trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl examples/agent_ops/tool_approval_safe.dsl examples/agent_ops/tool_call_tampered_invalid.jsonl   # INVALID_TRACE, exit 5
```

What this establishes: `VERIFIED` proves the modeled safety invariants for all reachable states (`k-induction`,
`declarative+tv+explore`); `capability` confirms legitimate paths remain enabled; `structure` audits idempotence,
deadlocks/traps, and monotonicity; `trace check --map` checks whether a single structured JSONL audit log obeys
the modeled policy and fails closed on extra unmapped fields (`UNMAPPED_FIELD`, exit 5).

**Unmodeled (do not claim):** natural-language prompt injection or indirect prompt injection in tool outputs,
semantic faithfulness to user intent, unlogged side-channel tool calls or tampered log files, external APIs that
ignore idempotency keys, real clock timeouts, or runs other than the checked trace.

## Real-runtime recipes and polyglot contract demo

Copy-ready `xiryu-trace-map/v1` mappings and fixtures live under `examples/trace_check/recipes/` (no custom agent SDK or `xiryu-stdio/v1` driver needed):

| Format | Map | Demonstrates |
| :--- | :--- | :--- |
| OpenTelemetry OTLP JSON (`ExportTraceServiceRequest`) | `recipes/otel_otlp_map.toml` | `records = "$.resourceSpans[0].scopeSpans[0].spans"`, order-independent `any(...)`, fail-closed `case { ... }` without `else`; `CONFORMS` (0), `--require-action reject` → `MISSING_REQUIRED_ACTION` (5), skipped audit → `GUARD_FALSE` (5) |
| TypeScript `pino` JSONL | `recipes/pino_map.toml` / `recipes/pino_allow_extra_map.toml` | Strict `unmapped_fields = "reject"` (`CONFORMS` 0, renamed field → `UNMAPPED_FIELD` 5) vs `"allow"` (renamed `action` → `NO_MATCHED_EVENTS` 5) |
| Go `log/slog` JSONL (`slog.Group`) | `recipes/slog_order_map.toml` | Nested group mapping against `examples/declarative/order_unsafe.dsl` (`order_flow.toml`); valid step breaking `require_before` → `PROPERTY_VIOLATED` (1) |
| Python `structlog` JSONL | `recipes/structlog_map.toml` | `partition_by` + map-level `require_actions`; 2/2 partitions & 5/5 actions → `CONFORMS` (0), missing `audit`/`pay` → `MISSING_REQUIRED_ACTION` (5) |

For a multi-runtime end-to-end demo (`examples/trace_check/polyglot/README.md`), both TypeScript `pino` (`bff_pino.jsonl`) and Go `log/slog` (`api_slog.jsonl`) verify against the same `checkout_v1.dsl` (`--domain workflow`, `CONFORMS` 0). Running `xiryu diff --domain workflow --json checkout_v1.dsl checkout_v2.dsl` exits `1` (`REMOVED`) and surfaces author-declared `code_refs` across both `services/bff/src/checkout.ts` and `services/api/payment/handler.go`; re-checking `api_slog.jsonl` against `checkout_v2.dsl` fails with `INVALID_TRACE` (`GUARD_FALSE`, exit `5`).

## Applicability boundaries

- **When to use `--map`:** an existing service or test suite already emits structured JSON/JSONL covering every variable in a small stateful DSFL (workflow, retries, permissions, ordering).
- **When NOT to write a DSFL:** plain calculations, stateless transforms, or a 1:1 rewrite where the old implementation already serves as the oracle — prefer differential testing over DSFL (see `docs/dsfl-adoption.ja.md`).
- **When to use `trace refine` instead:** the log omits spec variables (`hidden`) or needs stutter `rank`.

## What stays unchecked

- One log says nothing about other runs. Use `check` for the spec.
- Whether the log tells what the implementation did.
- `unmodeled` scope: unlogged paths, fields listed in `ignore` (or allowed via `unmapped_fields = "allow"`), and unobserved actions/states (reported in `coverage` and `unmodeled`; they stay unverified unless gated by `require_actions` / `--require-action`).
- `#: src:` entries in `diff --json` `code_refs` are author-declared hints showing which files/runtimes to inspect, not proof that code matches the model.
- `mode ltl` / `ltl_complete` without `loop_start`: liveness is `not_checked` and the exit is 0.
- Two things with one name, such as an action `idle` in a domain with `stutter = true`: `--domain` exits 2 (`is ambiguous`).
- `mode bmc` with `steps 0`, such as most `config_policy` specs: with `--domain` only a trace of one state gets a verdict.
  One with a step exits 2. Use `steps >= 1` for it.
