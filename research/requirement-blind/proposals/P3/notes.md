# P3 Review Notes — Plain-Text Structured Checklist

## Target A: RelayQ Distributed Job Lifecycle Specification

### States, Actors, Timers
- States (`R1.3`, `R1.4`): non-terminal `{PENDING, LEASED, CANCEL_REQUESTED, DEAD_LETTER}`; terminal `{SUCCEEDED, CANCELLED, PURGED}`.
- Actors (`R1.6`): `caller`, `worker`, `operator`, internal `sweeper`.
- Key constants: `idempotency_window = 86400000 ms`, `lease_ttl_ms = 30000`, `max_heartbeats = 10`, `cancel_timeout = 60000 ms`, `sweeper <= 5000 ms`, `retry_backoff_ms = 1000`, `max_requeues = 3`, `max_attempts in 1..10`, `priority in 0..9`.

### State-by-Event Matrix (anomalies marked `*`)
| State | `RenewLease` | `CompleteJob` | `FailJob` | `CancelJob` (false / true) | `RequeueJob` | `PurgeJob` | `sweeper` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `PENDING` | `STALE_TOKEN` (`null`?*) | `STALE_TOKEN` (`null`?*) | `STALE_TOKEN` (`null`?*) | `CANCELLED` (200) | `INVALID_STATE` | `INVALID_STATE` | n/a |
| `LEASED` | `<`: renew / cap 10; `>`: expired; `==`: * | `<`: `SUCCEEDED`; `>`: expired; `==`: * | `<`: retry/`DEAD_LETTER`; `>`: expired; `==`: * | `false`: `CANCEL_REQUESTED`; `true` op: `CANCELLED`; `true` caller: * | `INVALID_STATE` | `INVALID_STATE` | `>`: R5.2 (overruns `max_attempts` after requeue*) |
| `CANCEL_REQUESTED` | `<`: `{cancel_requested: true}`; `>`: expired; `==`: * | `<`: `SUCCEEDED`; `>`: expired; `==`: * | * (omitted) | `false`: *; `true` op: `CANCELLED`; `true` caller: * | `INVALID_STATE` | `INVALID_STATE` | `>`: `CANCELLED` (`CANCEL_TIMEOUT` unreachable*) |
| `DEAD_LETTER` | `STALE_TOKEN` (`null`?*) | `STALE_TOKEN` (`null`?*) | `STALE_TOKEN` (`null`?*) | * (omitted) | `PENDING` (keeps `attempt_count` -> violates `R1.5`*) | `PURGED` (erases idem key -> violates `R2.2`*) | n/a |
| `SUCCEEDED` | * (`lease_expires_at = null`, retained token) | R3.6 dup (digest mismatch*, status code*) | `INVALID_STATE` | `INVALID_STATE` | `INVALID_STATE` | `INVALID_STATE` | n/a |
| `CANCELLED` | `INVALID_STATE` | * (`R4.3` retains lease -> `R3.4` transitions `CANCELLED -> SUCCEEDED`*) | `INVALID_STATE` | `200` no-op | `INVALID_STATE` | `INVALID_STATE` | n/a |
| `PURGED` | `STALE_TOKEN` (`null`?*) | `STALE_TOKEN` (`null`?*) | `STALE_TOKEN` (`null`?*) | `INVALID_STATE` | `INVALID_STATE` | `200` no-op | n/a |

Additional cross-checks:
- `SubmitJob` / `R2.2`: window anchor (`created_at` vs `terminal_at`), boundary (`<` vs `<=`), differing `priority`/`max_attempts` on matching `payload_hash`.
- `AcquireLease` / `R2.4`: FIFO tie-break key (`created_at` vs `available_at` vs last transition to `PENDING`).
- `heartbeat_count`: lifetime vs per-attempt scope never stated (`R1.2`, `R3.1`, `R3.2`, `R6.1`), unlike `attempt_count` (`R1.5`) and `fencing_token` (`R6.2`).
- `payload_hash` / `result_digest`: SHA-256 hex in `R1.2` vs non-empty check in `R2.1`, `R3.4`.

---

## Target B: Production Rollout Controller (`PRC-SPEC-2.4`)

### States, Actors, Timers
- States (`R1.4`): non-terminal `{PENDING_APPROVAL, CANARY_10, CANARY_50, STAGE_100, PAUSED_FREEZE, PAUSED_HEALTH, PAUSED_REVOKED, AUTO_ROLLING_BACK, ROLLING_BACK}`; terminal `{SUCCEEDED, ROLLED_BACK, ROLLED_BACK_COMPLETE, REJECTED}`.
- Actors (`R1.2`): `Deployer`, `Approver`, `Operator`, `System` (multi-role humans allowed).
- Key constants: `AUTO` requires `LOW` + valid sig + `staging_soak_hours >= 24` + 0 rollbacks in 7d; approval expiry `approved_at + 60m` (strict `<`); soak `30m / 45m / 15m`; ramp `<= 5m`; freeze `[start, end)`; health windows `60s` UTC tumbling, `>= 100` reqs, `DEGRADED` = 3 consecutive, `CRITICAL` = 1; `resume` = 2 consecutive clean evaluated windows; rollback drain `<= 60s`.

### Key Cross-Rule Checks (anomalies marked `*`)
- `HOTFIX` (`R1.3` forces `HIGH`) vs `AUTO` (`R2.2` iff `LOW`) vs `R4.4` freeze bypass (requires `AUTO`) -> *unreachable*.
- Expiry (`R2.6`, 60m, no renewal `R2.7`) vs soak (`R3.3`, `30 + 45 = 75m`, ramps add up to `10m`) -> `STAGE_100` / `SUCCEEDED` / `last_known_good` update / explicit rollback target *unreachable*.
- Single active rollout (`R1.5`) vs emergency rollback creating second non-terminal `ROLLING_BACK` record (`R6.2`, `R6.3`) -> *contradiction*.
- Freeze traffic stability (`R4.2`) vs `HEALTH_CRITICAL` auto-rollback from `PAUSED_FREEZE` (`R5.4`) -> *contradiction*.
- Fail-closed audit writes (`R6.5`) vs unconditional 60s `AUTO_ROLLING_BACK` (`R5.4`) -> *contradiction*.
- Mid-ramp `0% -> 10%` stays in `PENDING_APPROVAL` (`R3.4`) vs `R6.2` claiming `0%` traffic, `R2.4` `reject`, `R2.7` grant replacement, `R4.3`, `R5.1`/`R5.3`/`R5.4`.
- `STAGE_100` omitted from `R5.3`, `R5.4`, `R6.2` despite `R3.6`.
- `PAUSED_HEALTH`, `PAUSED_REVOKED` omitted from `R5.4`.
- `revoke` (`R2.5`): source states (`PENDING_APPROVAL`, `PAUSED_*`, `AUTO_ROLLING_BACK`, `ROLLING_BACK`), self-revoke (`R1.2`), traffic weight in `PAUSED_REVOKED`.
- `last_known_good == NONE` (`R1.6`, `R5.7`, `R6.1`) and blank-target "default rollback baseline" (`R6.1`, `R6.2`).
- Expiry unchecked before `PENDING_APPROVAL -> CANARY_10` (`R3.5`) and `STAGE_100 -> SUCCEEDED` (`R3.6`).
- Soak timer across ramps and `PAUSED_FREEZE`/`PAUSED_HEALTH`; `INSUFFICIENT_DATA` vs streaks (`R5.2`, `R5.3`, `R5.6`); `resume` during active freeze (`R4.2`, `R4.3`, `R5.6`); `HEALTH_DEGRADED` streak across `PAUSED_FREEZE` (`R4.3`, `R5.3`); `idempotency_key` scope/mismatch/expiry (`R1.7`); `HOTFIX` escalation ref self-issuance/binding (`R1.2`, `R1.3`).
