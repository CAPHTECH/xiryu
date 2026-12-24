# RelayQ Distributed Job Lifecycle Specification

- **Version:** 2.4 | **Status:** Approved Production Specification | **Profile:** Single Logical Coordinator

## S1. Scope, Data Model, and Lifecycle States

- **R1.1** RelayQ coordinates asynchronous background job execution through a single logical coordinator backed by a linearizable metadata store and a single monotonic coordinator clock `now` in Unix epoch milliseconds. All lease expirations, retry schedules, cancellation escalations, and idempotency checks are evaluated exclusively against `now`.
- **R1.2** Every persisted job record stores the fields below. Only `job_id`, `tenant_id`, and `max_attempts` are declared immutable in the data model.

  | Field | Type / Default | Description |
  |---|---|---|
  | `job_id` | UUID (immutable) | Opaque identifier assigned on creation |
  | `tenant_id` | string (immutable) | Non-empty owning tenant identifier |
  | `idempotency_key` | string or `null` | Optional non-empty deduplication key |
  | `payload_hash` | SHA-256 hex or `null` | Digest of the submitted job payload |
  | `state` | enum | Current lifecycle state (`R1.3`) |
  | `priority` | int `0..9` (`0`) | Scheduling priority; higher runs first |
  | `max_attempts` | int `1..10` (`3`, immutable) | Configured retry ceiling |
  | `attempt_count` | int (`0`) | Number of lease attempts assigned |
  | `requeue_count` | int (`0`) | Number of operator dead-letter requeues |
  | `heartbeat_count` | int (`0`) | Heartbeat renewals recorded (`max_heartbeats = 10`) |
  | `lease_holder` | string or `null` | `worker_id` currently or last holding the lease |
  | `fencing_token` | int (`0`) | Monotonically increasing lease generation token |
  | `lease_expires_at` | epoch ms or `null` | Expiration timestamp of the active lease |
  | `available_at` | epoch ms | Earliest timestamp eligible for leasing |
  | `cancel_requested_at` | epoch ms or `null` | Timestamp cancellation was requested |
  | `cancel_actor` | `"caller"`, `"operator"`, or `null` | Actor associated with cancellation |
  | `cancel_reason` | string `<= 256 B` or `null` | Recorded cancellation reason |
  | `result_digest` | SHA-256 hex or `null` | Worker-reported output digest |
  | `dead_letter_at` | epoch ms or `null` | Timestamp job entered `DEAD_LETTER` |
  | `dead_letter_reason` | enum or `null` | `"ATTEMPTS_EXHAUSTED"`, `"NON_RETRYABLE_ERROR"`, or `"CANCEL_TIMEOUT"` |
  | `created_at` | epoch ms | Submission timestamp |
  | `terminal_at` | epoch ms or `null` | Timestamp job entered a terminal state |

- **R1.3** Every job occupies exactly one of seven lifecycle states: `PENDING`, `LEASED`, `CANCEL_REQUESTED`, `DEAD_LETTER`, `SUCCEEDED`, `CANCELLED`, or `PURGED`.
- **R1.4** `SUCCEEDED`, `CANCELLED`, and `PURGED` are terminal states. Once a job enters a terminal state, it MUST NOT transition to any other state. `PENDING`, `LEASED`, `CANCEL_REQUESTED`, and `DEAD_LETTER` are non-terminal states.
- **R1.5** `max_attempts` is immutable after submission. Across the entire lifetime of a job, `attempt_count` MUST never decrease and MUST satisfy `0 <= attempt_count <= max_attempts`.
- **R1.6** The coordinator enforces strict role and tenant authorization across four roles: `caller`, `worker`, `operator`, and internal `sweeper`:
  - `SubmitJob`: `caller` only (under the caller's own `tenant_id`).
  - `AcquireLease`, `RenewLease`, `CompleteJob`, `FailJob`: `worker` only.
  - `RequeueJob`, `PurgeJob`: `operator` only.
  - `GetJob`, `CancelJob`: `caller` (strictly for jobs matching caller's `tenant_id`) or `operator` (any tenant).

  Any request violating role or tenant scope MUST be rejected with `403 FORBIDDEN` without mutating state.
- **R1.7** Any job-scoped RPC targeting an unknown `job_id` MUST return `404 NOT_FOUND`. `GetJob(job_id)` returns `200 OK` with the persisted job record for authorized actors. Every mutating operation executes atomically as a single linearizable transaction in the metadata store.

## S2. Submission, Idempotency Keys, and Scheduling

- **R2.1** `SubmitJob(tenant_id, payload_hash, idempotency_key?, priority?, max_attempts?)` validates non-empty `tenant_id`, non-empty `payload_hash`, `priority` in `0..9` (default `0`), and `max_attempts` in `1..10` (default `3`); violations return `400 INVALID_ARGUMENT`. An explicit empty string `""` for `idempotency_key` is rejected with `400 INVALID_ARGUMENT` (callers skipping deduplication omit the field or pass `null`). Idempotency keys are strictly scoped to the tuple `(tenant_id, idempotency_key)`: identical `idempotency_key` values submitted under distinct `tenant_id` values MUST be processed as completely independent jobs with no cross-tenant deduplication or `409 CONFLICT`.

- **R2.2** When `idempotency_key` is non-null, the coordinator maintains an `86400000 ms` (`24 h`) idempotency window for `(tenant_id, idempotency_key)`. Any `SubmitJob` arriving within that window with a matching `(tenant_id, idempotency_key)` MUST NOT create a new job regardless of the existing job's current state (including terminal states). If `payload_hash` differs from the original job, the coordinator MUST reject the request with `409 CONFLICT`. For a matching `payload_hash` on an otherwise identical retry, the coordinator returns `200 OK` with the existing `job_id` and current `state`.

- **R2.3** When `idempotency_key` is `null` or no matching entry exists within the idempotency window, `SubmitJob` creates a new job in `PENDING` with `attempt_count = 0`, `requeue_count = 0`, `heartbeat_count = 0`, `fencing_token = 0`, `lease_holder = null`, `lease_expires_at = null`, `created_at = now`, `available_at = now`, and all nullable lifecycle fields set to `null`. It returns `201 Created` with `{job_id, state: "PENDING"}`.

- **R2.4** `AcquireLease(worker_id)` requires a non-empty `worker_id` (else `400 INVALID_ARGUMENT`). Eligible jobs are those in `PENDING` with `available_at <= now`. Among eligible jobs, `AcquireLease` MUST select the job with the highest `priority`, breaking ties in FIFO order.

- **R2.5** If no `PENDING` job satisfies `available_at <= now`, `AcquireLease` returns `204 No Content`. Whether `AcquireLease` returns immediately on an empty queue or blocks using long-polling (including the wait timeout and internal wake-up mechanism) is explicitly left to implementation freedom, provided eligibility checks and lease timestamp calculation use `now` at assignment time.

- **R2.6** Concurrent `AcquireLease` calls MUST be serialized such that at most one worker ever receives an active lease for a given job at any instant.

## S3. Lease Execution, Heartbeats, and Completion Reports

- **R3.1** The queue enforces a fixed, immutable lease duration `lease_ttl_ms = 30000`. Upon selecting an eligible `PENDING` job, `AcquireLease` atomically:
  1. sets `state = LEASED` and `lease_holder = worker_id`;
  2. increments `fencing_token` by `1` and increments `attempt_count` by `1`;
  3. sets `lease_expires_at = now + lease_ttl_ms`;
  4. returns `200 OK` with `{job_id, fencing_token, lease_expires_at, attempt_count, payload_hash}`.

- **R3.2** `RenewLease(job_id, worker_id, fencing_token)` enforces `R1.7` (`404 NOT_FOUND`) and then `R3.3` (`409 STALE_TOKEN`). If `state == CANCELLED`, it rejects with `409 INVALID_STATE` without mutating state. If `now > lease_expires_at`, it rejects with `409 LEASE_EXPIRED` without mutating state. While `now < lease_expires_at`:
  - If `state == CANCEL_REQUESTED`, it returns `200 OK` with `{cancel_requested: true, lease_expires_at}` and MUST NOT modify `lease_expires_at` or `heartbeat_count`.
  - If `state == LEASED` and `heartbeat_count == 10`, it MUST reject with `409 MAX_HEARTBEATS_REACHED` without extending `lease_expires_at`.
  - If `state == LEASED` and `heartbeat_count < 10`, it increments `heartbeat_count` by `1`, sets `lease_expires_at = now + lease_ttl_ms`, and returns `200 OK` with `{cancel_requested: false, lease_expires_at}`.

- **R3.3** Every `RenewLease`, `CompleteJob`, and `FailJob` call MUST match both `job.lease_holder == worker_id` and `job.fencing_token == fencing_token`. Any request where either value differs—including a delayed request from the same `worker_id` carrying an older `fencing_token` after lease expiry and re-acquisition—MUST be rejected with `409 STALE_TOKEN` without mutating the job.

- **R3.4** `CompleteJob(job_id, worker_id, fencing_token, result_digest)` rejects an empty `result_digest` with `400 INVALID_ARGUMENT`, enforces `R1.7` and `R3.3`, and applies `R3.6` if `state == SUCCEEDED`. Otherwise, if `now > lease_expires_at`, it returns `409 LEASE_EXPIRED`. If `now < lease_expires_at`, the coordinator MUST accept the call—even if `CancelJob` was invoked while the attempt was running—and atomically:
  1. set `state = SUCCEEDED`, store `result_digest`, and set `terminal_at = now`;
  2. clear `lease_expires_at = null` while retaining `lease_holder` and `fencing_token`;
  3. emit a completion audit event and return `200 OK`.

- **R3.5** `FailJob(job_id, worker_id, fencing_token, error_code, retryable)` requires non-empty `error_code` and boolean `retryable` (else `400 INVALID_ARGUMENT`) and enforces `R1.7` and `R3.3`. If `state` is `SUCCEEDED` or `CANCELLED`, it returns `409 INVALID_STATE`. For a job in `LEASED`, if `now > lease_expires_at` it returns `409 LEASE_EXPIRED`; if `now < lease_expires_at`, it clears `lease_holder = null` and `lease_expires_at = null`, and then:
  - If `retryable == true`, applies the retry-or-dead-letter rule in `R5.2` and returns `200 OK`.
  - If `retryable == false`, sets `state = DEAD_LETTER`, `dead_letter_at = now`, `dead_letter_reason = "NON_RETRYABLE_ERROR"`, emits a dead-letter audit event, and returns `200 OK`.

- **R3.6** When `CompleteJob` arrives for a job already in `SUCCEEDED` with matching `job.lease_holder == worker_id` and `job.fencing_token == fencing_token`, the coordinator MUST treat it as a duplicate completion report regardless of `now` relative to `lease_expires_at`: it keeps `state = SUCCEEDED`, leaves `terminal_at` unchanged, and MUST NOT emit a second completion audit event.

## S4. Cancellation Protocol

- **R4.1** `CancelJob(job_id, force?, reason?)` defaults `force` to `false` and `reason` to `"CALLER_CANCELLED"` for `caller` or `"OPERATOR_CANCELLED"` for `operator`; non-boolean `force` or `reason` not being a string of at most 256 bytes returns `400 INVALID_ARGUMENT`. On a job in `PENDING`, an authorized `caller` or `operator` (regardless of `force`) immediately transitions `state` to `CANCELLED`, sets `terminal_at = now`, `cancel_requested_at = now`, `cancel_actor`, and `cancel_reason`, emits a cancellation audit event, and returns `200 OK`.

- **R4.2** When an authorized `caller` or `operator` invokes `CancelJob` with `force = false` on a job in `LEASED`, the coordinator transitions `state` to `CANCEL_REQUESTED`, sets `cancel_requested_at = now`, `cancel_actor`, and `cancel_reason`, emits a cancellation-requested audit event, and returns `202 Accepted`. The worker learns of cancellation on its next `RenewLease` call (`R3.2`) and is expected to stop work cleanly.

- **R4.3** When an `operator` invokes `CancelJob` with `force = true` on a job in `LEASED` or `CANCEL_REQUESTED`, the coordinator immediately transitions `state` to `CANCELLED`, sets `terminal_at = now`, updates `cancel_actor = "operator"` and `cancel_reason`, sets `cancel_requested_at = now` if currently `null`, retains `lease_holder`, `fencing_token`, and `lease_expires_at` unchanged for forensic audit, emits a cancellation audit event, and returns `200 OK`.

- **R4.4** If a job remains in `CANCEL_REQUESTED` at or after `now >= cancel_requested_at + 60000`, the coordinator MUST escalate it to `DEAD_LETTER`, set `dead_letter_at = now`, set `dead_letter_reason = "CANCEL_TIMEOUT"`, clear `lease_holder = null` and `lease_expires_at = null`, and emit a dead-letter audit event.

- **R4.5** If `CancelJob` is invoked on a job in `CANCELLED`, the coordinator returns `200 OK` as an idempotent no-op without modifying any field or emitting a duplicate audit event. If `CancelJob` is invoked on a job in `SUCCEEDED` or `PURGED`, it rejects with `409 INVALID_STATE`.

## S5. Expiry Sweeper and Dead-Letter Transitions

- **R5.1** The internal `sweeper` executes at least once every `5000 ms`, scanning jobs in `LEASED` and `CANCEL_REQUESTED`. For every scanned job with `now > lease_expires_at`, the sweeper clears `lease_holder = null` and `lease_expires_at = null`, and then:
  - If `state == LEASED`, executes `R5.2`.
  - If `state == CANCEL_REQUESTED`, transitions `state` to `CANCELLED`, sets `terminal_at = now`, and emits a cancellation audit event.

- **R5.2** Retry scheduling uses a fixed, immutable backoff `retry_backoff_ms = 1000`. When invoked by lease expiry (`R5.1`) or retryable failure (`R3.5`):
  - If `attempt_count < max_attempts`, the coordinator transitions `state` to `PENDING` and sets `available_at = now + retry_backoff_ms`.
  - If `attempt_count >= max_attempts`, the coordinator transitions `state` to `DEAD_LETTER`, sets `dead_letter_at = now`, sets `dead_letter_reason = "ATTEMPTS_EXHAUSTED"`, and emits a dead-letter audit event.

- **R5.3** Jobs in `DEAD_LETTER` remain there indefinitely until an `operator` invokes `RequeueJob` or `PurgeJob`; there is no automatic TTL expiration or automatic purge from `DEAD_LETTER`. Jobs in `DEAD_LETTER` are never returned by `AcquireLease`.

## S6. Operator Dead-Letter Requeue, Purge, and Audit Guarantees

- **R6.1** When an `operator` invokes `RequeueJob(job_id)` on a job in `DEAD_LETTER` (regardless of `dead_letter_reason`, explicitly including `"ATTEMPTS_EXHAUSTED"` and `"NON_RETRYABLE_ERROR"`), if `requeue_count >= 3` the coordinator rejects with `409 MAX_REQUEUES_REACHED`. Otherwise, it atomically:
  1. transitions `state` to `PENDING` and increments `requeue_count` by `1`;
  2. sets `available_at = now` and clears `dead_letter_at = null` and `dead_letter_reason = null`;
  3. retains `attempt_count` unchanged to preserve execution history;
  4. emits a requeue audit event and returns `200 OK`.

- **R6.2** `RequeueJob` MUST leave `fencing_token` unchanged (never resetting or decrementing it). Subsequent `AcquireLease` calls after requeue continue incrementing `fencing_token` monotonically across the entire lifetime of the job so pre-requeue workers remain fenced out under `R3.3`.

- **R6.3** `RequeueJob` invoked on any state other than `DEAD_LETTER` returns `409 INVALID_STATE`. Non-`operator` actors calling `RequeueJob` or `PurgeJob` receive `403 FORBIDDEN` (`R1.6`).

- **R6.4** When an `operator` invokes `PurgeJob(job_id)` on a job in `DEAD_LETTER`, the coordinator atomically:
  1. transitions `state` to `PURGED` and sets `terminal_at = now`;
  2. clears `lease_holder`, `lease_expires_at`, `cancel_requested_at`, `cancel_actor`, `cancel_reason`, `result_digest`, `dead_letter_at`, and `dead_letter_reason`;
  3. immediately erases the job's `idempotency_key` binding and `payload_hash` so no submission fingerprint remains retained after purge (retaining `job_id`, `tenant_id`, `state = PURGED`, `terminal_at`, `priority`, `created_at`, `available_at`, and numeric counters `max_attempts`, `attempt_count`, `requeue_count`, `heartbeat_count`, and `fencing_token`);
  4. emits a purge audit event and returns `200 OK`.

- **R6.5** `PurgeJob` invoked on a job already in `PURGED` returns `200 OK` as an idempotent no-op without modifying any field or emitting a duplicate audit event. `PurgeJob` invoked on any state other than `DEAD_LETTER` or `PURGED` rejects with `409 INVALID_STATE`.

- **R6.6** Audit events required by `R3.4`, `R3.5`, `R4.1`–`R4.4`, `R5.1`, `R5.2`, `R6.1`, and `R6.4` MUST be emitted once per corresponding transition. The audit sink storage backend, wire serialization format, batching strategy, delivery latency, and audit retention period are explicitly left to implementation freedom.

### Shared Error Code Reference

| Code | Meaning |
|---|---|
| `400 INVALID_ARGUMENT` | Malformed, empty, or out-of-range request argument |
| `403 FORBIDDEN` | Caller role or tenant scope does not permit the operation |
| `404 NOT_FOUND` | Unknown `job_id` |
| `409 CONFLICT` | Conflicting submission under an active `(tenant_id, idempotency_key)` |
| `409 INVALID_STATE` | Job state does not accept the requested operation |
| `409 STALE_TOKEN` | `worker_id` or `fencing_token` does not match the job's lease |
| `409 LEASE_EXPIRED` | Active lease deadline has already elapsed |
| `409 MAX_HEARTBEATS_REACHED` | Heartbeat renewal limit (`10`) has been reached |
| `409 MAX_REQUEUES_REACHED` | Operator requeue limit (`3`) has been reached |
