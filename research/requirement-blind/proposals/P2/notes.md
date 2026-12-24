# Plain-Text Review Notes (P2)

## Spec A: RelayQ Distributed Job Lifecycle Specification

### States
- Non-terminal: `PENDING`, `LEASED`, `CANCEL_REQUESTED`, `DEAD_LETTER`
- Terminal: `SUCCEEDED`, `CANCELLED`, `PURGED`

### Actors
- `caller` (tenant-scoped), `worker`, `operator` (any tenant), `sweeper` (internal)

### Constants / Windows
- `idempotency_window = 86400000 ms` (24 h)
- `lease_ttl_ms = 30000 ms`
- `max_heartbeats = 10`
- `cancel_timeout = 60000 ms`
- `sweeper_interval <= 5000 ms`
- `retry_backoff_ms = 1000 ms`
- `max_requeues = 3`
- `max_attempts`: `1..10` (default `3`, immutable)
- `priority`: `0..9` (default `0`)

### State x Event Matrix

| State | `AcquireLease` | `RenewLease` (match tok) | `CompleteJob` (match tok) | `FailJob` (match tok) | `CancelJob(force=false)` | `CancelJob(force=true, caller)` | `CancelJob(force=true, op)` | `sweeper` (`now > exp`) | `RequeueJob` | `PurgeJob` |
|---|---|---|---|---|---|---|---|---|---|---|
| `PENDING` | `LEASED` if `avail<=now`; bumps `attempt_count` (violates R1.5 after R6.1!) | Unspec if `worker_id=null,tok=0` (A-17) | Unspec if `worker_id=null,tok=0` (A-17) | Unspec if `worker_id=null,tok=0` (A-17) | `CANCELLED` (R4.1) | `CANCELLED` (R4.1) | `CANCELLED` (R4.1) | N/A | `409 INVALID_STATE` | `409 INVALID_STATE` |
| `LEASED` | N/A | `<exp`: renew or `409 MAX_HB`; `>exp`: `409 LEASE_EXPIRED`; `==exp`: MISSING (A-05) | `<exp`: `SUCCEEDED`; `>exp`: `409 LEASE_EXPIRED`; `==exp`: MISSING (A-05) | `<exp`: R5.2 or `DEAD_LETTER`; `>exp`: `409 LEASE_EXPIRED`; `==exp`: MISSING (A-05) | `CANCEL_REQUESTED` (R4.2) | MISSING (A-09) | `CANCELLED` retains lease fields (R4.3 -> A-04) | R5.2 (`PENDING` or `DEAD_LETTER`) | `409 INVALID_STATE` | `409 INVALID_STATE` |
| `CANCEL_REQUESTED` | N/A | `<exp`: `200 {cancel_requested:true}`; `>exp`: `409 LEASE_EXPIRED`; `==exp`: MISSING (A-05) | `<exp`: `SUCCEEDED`; `>exp`: `409 LEASE_EXPIRED`; `==exp`: MISSING (A-05) | MISSING (A-06) | MISSING (A-11) | MISSING (A-09) | `CANCELLED` retains lease fields (R4.3 -> A-04) | `CANCELLED` by `<= t_c+35s`; R4.4 `t_c+60s` UNREACHABLE (A-03) | `409 INVALID_STATE` | `409 INVALID_STATE` |
| `DEAD_LETTER` | Never (R5.3) | `409 STALE_TOKEN` (lease_holder=null) | `409 STALE_TOKEN` | `409 STALE_TOKEN` | MISSING (A-10) | MISSING (A-10) | MISSING (A-10) | N/A | `PENDING` if `requeue<3`, retains `attempt_count` (A-01) & `cancel_*` (A-16) | `PURGED`, erases `idem_key`/`payload_hash` (A-02) |
| `SUCCEEDED` | N/A | MISSING; `lease_expires_at==null` (A-07) | Duplicate R3.6; digest mismatch/status AMBIG (A-08) | `409 INVALID_STATE` (if tok matches) | `409 INVALID_STATE` | `409 INVALID_STATE` | `409 INVALID_STATE` | N/A | `409 INVALID_STATE` | `409 INVALID_STATE` |
| `CANCELLED` | N/A | `409 INVALID_STATE` (force-cancel) / `STALE_TOKEN` (sweeper) | Force-cancel: `<exp` transitions `CANCELLED->SUCCEEDED`! (A-04); `>exp`: `LEASE_EXPIRED` | `409 INVALID_STATE` (force-cancel) / `STALE_TOKEN` (sweeper) | No-op `200` (R4.5) | No-op `200` (R4.5) | No-op `200` (R4.5) | N/A | `409 INVALID_STATE` | `409 INVALID_STATE` |
| `PURGED` | N/A | `409 STALE_TOKEN` | `409 STALE_TOKEN` | `409 STALE_TOKEN` | `409 INVALID_STATE` | `409 INVALID_STATE` | `409 INVALID_STATE` | N/A | `409 INVALID_STATE` | No-op `200` (R6.5) |

Cross-cutting checks:
- R2.2 vs R6.4: `idempotency_key` erased on purge within 24h window (A-02).
- R2.2: differing `priority`/`max_attempts` with matching `payload_hash` (A-13); window anchor & `86400000 ms` boundary (A-14).
- R2.4: FIFO ordering key for retried/requeued jobs and same-ms tie-break (A-12).
- R1.2/R3.1/R3.2/R5.2/R6.1: `heartbeat_count` lifetime vs per-attempt (A-15).

---

## Spec B: Production Rollout Controller (PRC-SPEC-2.4)

### States
- Non-terminal (9): `PENDING_APPROVAL`, `CANARY_10`, `CANARY_50`, `STAGE_100`, `PAUSED_FREEZE`, `PAUSED_HEALTH`, `PAUSED_REVOKED`, `AUTO_ROLLING_BACK`, `ROLLING_BACK`
- Terminal (4): `SUCCEEDED`, `ROLLED_BACK`, `ROLLED_BACK_COMPLETE`, `REJECTED`

### Actors
- `Deployer`, `Approver`, `Operator`, `System` (human users may hold multiple roles).

### Timing Check
- Approval TTL: `approved_at + 60 min` (R2.6), no renewal after leaving `PENDING_APPROVAL` (R2.7).
- Soaks (R3.3): `CANARY_10 = 30 min`, `CANARY_50 = 45 min`, `STAGE_100 = 15 min`.
- Ramps (R3.4): up to `5 min` each; stage updates only once destination % reached.
- Earliest check for `CANARY_50 -> STAGE_100`: `approved_at + 30 + 45 = approved_at + 75 min` (up to `85 min`) > `60 min` -> `STAGE_100` and `SUCCEEDED` UNREACHABLE (B-02).

### State x Event Matrix (key cells)

| State | `revoke` (R2.5) | `freeze` activates/active (R4.2/R4.3) | `HEALTH_DEGRADED` (R5.3) | `HEALTH_CRITICAL` (R5.4) | `rollback` (R6.2) | `resume` (R5.6) |
|---|---|---|---|---|---|---|
| `PENDING_APPROVAL` | Conflicts w/ R2.4 `REJECTED` (B-07) | Blocks `0->10%`; no trigger/expiry on unfreeze (B-15) | Mid `0->10%` ramp has `>0%` traffic, unhandled (B-06) | Mid `0->10%` ramp has `>0%` traffic, unhandled (B-06) | Says `0%` traffic; contradicts `0->10%` ramp (B-06) | N/A |
| `CANARY_10` | `PAUSED_REVOKED` (actor/pct issues: B-07, B-08) | `PAUSED_FREEZE` (`STANDARD`); mid-ramp freeze (B-14); `HOTFIX` bypass unreachable (B-01) | `PAUSED_HEALTH` (mid-ramp B-14; `INSUFFICIENT_DATA` B-17) | `AUTO_ROLLING_BACK` (audit fail-closed conflict B-05) | Creates 2nd non-terminal record (violates R1.5, B-03) | N/A |
| `CANARY_50` | `PAUSED_REVOKED` (B-07, B-08) | `PAUSED_FREEZE` (`STANDARD`); mid-ramp (B-14) | `PAUSED_HEALTH` (mid-ramp B-14) | `AUTO_ROLLING_BACK` (B-05) | Violates R1.5 (B-03) | N/A |
| `STAGE_100` | `PAUSED_REVOKED` (B-07, B-08) | Not paused (no weight change) | MISSING (B-09) | MISSING (B-09) | MISSING from R6.2 (B-09) | N/A |
| `PAUSED_FREEZE` | Unspec (B-07) | Soak timer? (B-16) | MISSING (B-10) | `AUTO_ROLLING_BACK` vs R4.2 (B-04) | Violates R1.5 (B-03) | N/A |
| `PAUSED_HEALTH` | Unspec (B-07) | Unspec interaction w/ `resume` (B-15) | Already paused | MISSING (B-10) | Violates R1.5 (B-03) | 2 clean windows (`INSUFFICIENT_DATA`/recency B-17); active freeze (B-15); soak timer (B-16) |
| `PAUSED_REVOKED` | Unspec (B-07) | Unspec | MISSING (B-10) | MISSING (B-10) | Violates R1.5 (B-03) | N/A |
| `AUTO_ROLLING_BACK` | Conflicts w/ R5.4 60s drain (B-07) | R4.2 omits S5 exemption (B-04) | N/A | N/A | `409` (R6.2) | N/A |
| `ROLLING_BACK` | Conflicts w/ R6.3 60s drain (B-07) | Exempted by R4.2 | N/A | N/A | `409` (R6.2) | N/A |

Additional cross-cutting checks:
- `last_known_good == NONE` on onboarding (B-11).
- `last_known_good` not updated on `ROLLED_BACK_COMPLETE` (B-12).
- `R6.1` "default rollback baseline" undefined when `last_known_good` is currently serving (B-13).
- `R1.7` `idempotency_key` scope, parameter mismatch, retention (B-18).
