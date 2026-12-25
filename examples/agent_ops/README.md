# AI Agent Operations Examples (`examples/agent_ops/`)

Concise declarative DSFL models (`workflow` and `state_machine` templates, zero Python) and
`xiryu-trace-map/v1` audit-log checks for operational AI agent tool-call policies. No LLM-framework
SDK is required or added.

## Files

| File | Domain | Expected verdict | What it models |
| :--- | :--- | :--- | :--- |
| `tool_approval_unsafe.dsl` | `workflow` (`bmc`, horizon 5) | `VIOLATION` (exit `1`) | Approval bypass (`execute_without_approval`) and missing argument-digest check after approval |
| `tool_approval_safe.dsl` | `workflow` (`induction`, horizon 1) | `VERIFIED` (exit `0`) | Read-only tools direct; destructive tools require non-self human approval bound to `args_digest == approved_digest` (inductive invariants, no `assume`) |
| `retry_idempotency_unsafe.dsl` | `state_machine` (`bmc`, steps 6) | `VIOLATION` (exit `1`) | Blind retry without idempotency-key dedup (`exec_count == 2`) and uncapped retries (`retries > 2`) |
| `retry_idempotency_safe.dsl` | `state_machine` (`induction`, steps 1) | `VERIFIED` (exit `0`) | At-most-one irreversible execution via `idem_recorded` dedup and bounded retries (`retries <= 2`) |
| `tool_call_map.toml` | `xiryu-trace-map/v1` | — | Projects structured JSONL tool-call audit logs onto `tool_approval_{safe,unsafe}.dsl` (`unmapped_fields = "reject"`) |
| `tool_call_conforming.jsonl` | — | `CONFORMS` (exit `0`) on safe | Read-only call, propose, human approve, execute with matching digest `v1` |
| `tool_call_tampered_invalid.jsonl` | — | `PROPERTY_VIOLATED` (exit `1`) on unsafe; `INVALID_TRACE` (exit `5`, `GUARD_FALSE`) on safe | Digest changed from `v1` to `v2` after human approval before execution |
| `tool_call_bypass_violation.jsonl` | — | `INVALID_TRACE` (exit `5`, `GUARD_FALSE`) on safe | Destructive execution logged straight after `proposed` without human approval |

## Commands

```sh
X=xiryu-forge-rs/target/release/xiryu   # or `xiryu` if installed on PATH

# 1. Policy model checks (k-induction safe vs. BMC counterexamples)
"$X" check --domain workflow examples/agent_ops/tool_approval_unsafe.dsl          # VIOLATION, exit 1
"$X" check --domain workflow examples/agent_ops/tool_approval_safe.dsl            # VERIFIED, exit 0
"$X" check --domain state_machine examples/agent_ops/retry_idempotency_unsafe.dsl # VIOLATION, exit 1
"$X" check --domain state_machine examples/agent_ops/retry_idempotency_safe.dsl   # VERIFIED, exit 0

# 2. Positive capability & structural audits
"$X" capability --domain workflow \
  --capability "run_readonly by llm_agent" \
  --capability "propose_destructive by llm_agent -> approve_destructive by reviewer -> execute_destructive by llm_agent" \
  --capability "propose_destructive by llm_agent -> approve_destructive by reviewer -> tamper_args by llm_agent -> abort_tampered by llm_agent" \
  examples/agent_ops/tool_approval_safe.dsl                                       # SATISFIED, exit 0
"$X" capability --domain state_machine \
  --capability "start_call -> crash_after_commit -> retry_after_timeout -> replay_dedup" \
  examples/agent_ops/retry_idempotency_safe.dsl                                   # SATISFIED, exit 0
"$X" structure --domain workflow --checks idempotence,scc \
  --terminal "state == executed or state == rejected" \
  examples/agent_ops/tool_approval_safe.dsl                                       # PASS, exit 0
"$X" structure --domain state_machine --checks idempotence,scc \
  --terminal "state == done or state == failed" \
  --monotone exec_count --monotone retries \
  examples/agent_ops/retry_idempotency_safe.dsl                                   # PASS, exit 0

# 3. Runtime tool-call audit-log checks (xiryu-trace-map/v1)
"$X" trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl \
  examples/agent_ops/tool_approval_safe.dsl examples/agent_ops/tool_call_conforming.jsonl        # CONFORMS, exit 0
"$X" trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl \
  examples/agent_ops/tool_approval_unsafe.dsl examples/agent_ops/tool_call_tampered_invalid.jsonl # PROPERTY_VIOLATED, exit 1
"$X" trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl \
  examples/agent_ops/tool_approval_safe.dsl examples/agent_ops/tool_call_tampered_invalid.jsonl   # INVALID_TRACE, exit 5
"$X" trace check --domain workflow --map examples/agent_ops/tool_call_map.toml --jsonl \
  examples/agent_ops/tool_approval_safe.dsl examples/agent_ops/tool_call_bypass_violation.jsonl   # INVALID_TRACE, exit 5
```

## What stays unmodeled

These models verify finite-state policy mechanics **after** a tool call is proposed and gated by
structured runtime checks. They do **not** establish safety against:

- Natural-language prompt injection or indirect prompt injection embedded in tool outputs
- Semantic mismatch between user intent and the proposed tool call or arguments
- Unlogged side-channel tool calls, out-of-band network requests, or spoofed audit log entries
- External APIs that ignore or drop idempotency keys, or real wall-clock timeout/clock-skew behavior
- Any runtime behavior not reflected in the declared variables and JSONL log fields (`trace check` checks one log at a time, not all runs)
- Shared parsing mistakes in the declarative frontend (`xiryu-decl-ir`), as noted on each `Scope:` line
