# Production Rollout Controller — Engineering Specification

- **Document ID:** PRC-SPEC-2.4
- **Status:** Normative Design
- **Component:** `rollout-controller` (single-region production plane)

## S1. Scope, Roles, and Lifecycle States

- **R1.1 (Scope and Deployment Record):**
  The Production Rollout Controller manages single-region, multi-service progressive canary rollouts through traffic stages `10% -> 50% -> 100%`. Each deployment record stores the following fields:

  | Field | Type / Values | Purpose |
  | --- | --- | --- |
  | `deployment_id` | UUID | Unique identifier for a rollout or rollback record |
  | `service_id` | string | Target service identifier |
  | `version` | string | Immutable artifact version being deployed or restored |
  | `artifact_signature` | string | Detached cryptographic signature over the artifact digest |
  | `staging_soak_hours` | integer (`>= 0`) | Completed soak hours for `version` in staging |
  | `priority` | `STANDARD` \| `HOTFIX` | Deployment priority class |
  | `risk_tier` | `LOW` \| `MEDIUM` \| `HIGH` | Change risk classification |
  | `approval_mode` | `DUAL_PARTY` \| `AUTO` | Assigned approval workflow |
  | `state` | enum (`R1.4`) | Current lifecycle state |
  | `candidate_traffic_pct` | integer (`0..100`) | Live traffic percentage routed to candidate `version` |
  | `submitted_by` | user ID | Submitting `Deployer` (or `Operator` for rollback records) |
  | `approved_at` | UTC timestamp \| `NONE` | Timestamp when approval finalized |
  | `created_at` | UTC timestamp | Record creation timestamp |

- **R1.2 (Actor Roles):**
  Every action is attributed to an actor holding one or more of the roles `Deployer`, `Approver`, `Operator`, or `System`. A human user may hold multiple roles simultaneously (for example, both `Deployer` and `Approver`).

- **R1.3 (HOTFIX Classification):**
  Every deployment submitted with `priority = HOTFIX` MUST be classified with `risk_tier = HIGH` and MUST carry an escalation reference issued by an `Operator`. The controller rejects any `HOTFIX` submission lacking an escalation reference or requesting a lower `risk_tier`.

- **R1.4 (Lifecycle States):**
  The controller defines nine non-terminal states and four terminal states. Once a deployment record enters a terminal state, it MUST NOT transition to any other state.
  - Non-terminal: `PENDING_APPROVAL`, `CANARY_10`, `CANARY_50`, `STAGE_100`, `PAUSED_FREEZE`, `PAUSED_HEALTH`, `PAUSED_REVOKED`, `AUTO_ROLLING_BACK`, `ROLLING_BACK`.
  - Terminal: `SUCCEEDED`, `ROLLED_BACK`, `ROLLED_BACK_COMPLETE`, `REJECTED`.

- **R1.5 (Single Active Rollout Per Service):**
  At most one deployment record for a given `service_id` may occupy a non-terminal state at any instant. Any request that would cause a second deployment record for the same `service_id` to enter a non-terminal state MUST be rejected.

- **R1.6 (Known-Good Version and History):**
  Each service maintains a version history recording every deployment's `version` and terminal status, plus a `last_known_good` pointer initialized to `NONE` when a service is first onboarded. Whenever a deployment transitions to `SUCCEEDED`, the controller updates `last_known_good` to that deployment's `version`.

- **R1.7 (Time Source and Idempotency):**
  All timestamps, intervals, soak checks, and expiration checks use the controller's single authoritative UTC clock encoded as ISO-8601. Retrying `submit`, `approve`, `reject`, `revoke`, `resume`, or `rollback` with a previously processed `idempotency_key` MUST return the original outcome without applying the transition twice.

## S2. Approval Qualification, Validity, and Revocation

- **R2.1 (DUAL_PARTY Approval):**
  A `DUAL_PARTY` deployment requires approval grants from two distinct users holding the `Approver` role before it may leave `PENDING_APPROVAL`. Neither approver may be the `Deployer` who submitted the deployment, even if that user also holds the `Approver` role.

- **R2.2 (AUTO Approval Eligibility):**
  On submission, the `System` assigns `approval_mode = AUTO` and grants automated approval while the deployment is in `PENDING_APPROVAL` if and only if all four conditions hold: `risk_tier == LOW`, `artifact_signature` verifies against the trusted release keyring, `staging_soak_hours >= 24`, and the service has recorded zero completed rollbacks (`ROLLED_BACK` or `ROLLED_BACK_COMPLETE`) during the preceding `7` days. Validly signed deployments that fail any of the other three conditions are assigned `approval_mode = DUAL_PARTY`.

- **R2.3 (Unsigned Artifacts and High-Risk Review):**
  Any deployment whose `artifact_signature` is absent or fails cryptographic verification MUST transition directly to `REJECTED` at `0%` candidate traffic upon submission. Deployments with `risk_tier = MEDIUM` or `risk_tier = HIGH` (including `HOTFIX` deployments) carrying a valid signature are eligible for `DUAL_PARTY` approval.

- **R2.4 (Approval Rejection):**
  While a deployment is in `PENDING_APPROVAL`, any `Approver` other than the submitting `Deployer` may invoke `reject`. Rejection immediately transitions the deployment to `REJECTED` at `0%` candidate traffic.

- **R2.5 (Approval Revocation):**
  If an `Approver` invokes `revoke` before a deployment completes, the controller MUST halt further stage progression and transition the deployment to `PAUSED_REVOKED`.

- **R2.6 (Approval Expiration):**
  Every approval grant (`DUAL_PARTY` or `AUTO`) expires at `approved_at + 60 minutes`, where `approved_at` is the UTC timestamp when approval finalized (the second distinct grant for `DUAL_PARTY`, or the automated grant timestamp for `AUTO`). Before promoting from `CANARY_10` to `CANARY_50` or from `CANARY_50` to `STAGE_100`, the controller MUST verify that the current time is strictly before `approved_at + 60 minutes`; if expired, promotion MUST be denied and the deployment remains in its current canary stage pending operator rollback.

- **R2.7 (No Mid-Rollout Renewal):**
  Approval grants may be attached, renewed, or replaced only while a deployment is in `PENDING_APPROVAL`. Once a deployment has left `PENDING_APPROVAL`, the controller MUST NOT attach new approval grants to that `deployment_id` or extend its `approved_at` timestamp.

## S3. Canary Stages, Soak Durations, and Traffic Shifting

- **R3.1 (Strict Stage Ordering):**
  Every deployment MUST traverse `PENDING_APPROVAL (0%) -> CANARY_10 (10%) -> CANARY_50 (50%) -> STAGE_100 (100%) -> SUCCEEDED (100%)`. Skipping any intermediate canary stage is forbidden.

- **R3.2 (Automatic Promotion Trigger):**
  When a deployment in `CANARY_10` or `CANARY_50` satisfies both its approval expiration check (`R2.6`) and its minimum soak duration (`R3.3`), the `System` automatically initiates promotion to the next canary stage without requiring further human intervention.

- **R3.3 (Minimum Soak Durations):**
  Each stage enforces a mandatory minimum soak duration before the next transition:

  | Stage | Candidate Traffic | Minimum Soak | Next Stage |
  | --- | --- | --- | --- |
  | `CANARY_10` | `10%` | `30` minutes | `CANARY_50` |
  | `CANARY_50` | `50%` | `45` minutes | `STAGE_100` |
  | `STAGE_100` | `100%` | `15` minutes | `SUCCEEDED` |

- **R3.4 (Progressive Traffic Ramps):**
  Traffic transitions (`0% -> 10%`, `10% -> 50%`, `50% -> 100%`) execute as progressive ramps completing in at most `5` minutes; the deployment record's stage updates to the destination stage once candidate traffic reaches the destination percentage. The load-balancer routing algorithm (such as random weighted split versus consistent hashing) and the intermediate step curve inside the `5`-minute ramp window are explicitly left to implementation freedom, provided candidate traffic never exceeds the destination stage percentage during the ramp.

- **R3.5 (Post-Approval Activation):**
  Once a deployment in `PENDING_APPROVAL` satisfies its approval requirement (`DUAL_PARTY` under `R2.1` or `AUTO` under `R2.2`) and no freeze rule prohibits changing candidate traffic weight, the `System` initiates the `0% -> 10%` progressive ramp toward `CANARY_10`.

- **R3.6 (Rollout Completion):**
  After completing the `15`-minute soak in `STAGE_100` with no active `HEALTH_DEGRADED` or `HEALTH_CRITICAL` condition, the controller transitions the deployment to `SUCCEEDED`, leaving `100%` of traffic on the new version.

## S4. Change-Freeze Windows

- **R4.1 (Freeze Window Representation):**
  Operators may configure scheduled or ad-hoc change-freeze windows per `service_id`. Each window is evaluated in UTC as a half-open interval `[start, end)`: the freeze is active at `t == start` and inactive at `t == end`. Overlapping windows for the same `service_id` merge into a single effective freeze union, so a freeze ends only when no configured window covers `t`.

- **R4.2 (Traffic Stability During Freeze):**
  While the effective freeze union for a service is active, the controller MUST keep the candidate traffic weight of every active deployment unchanged unless the deployment has `priority == HOTFIX` (under `R4.4`) or the transition is an operator-initiated emergency rollback (`S6`).

- **R4.3 (Pausing and Resuming Across Freezes):**
  When a service's freeze union transitions from inactive to active while a `STANDARD` deployment is in `CANARY_10` or `CANARY_50`, the controller moves the deployment to `PAUSED_FREEZE`. When the freeze union transitions from active to inactive, any deployment in `PAUSED_FREEZE` returns to the canary stage it occupied before entering `PAUSED_FREEZE`.

- **R4.4 (HOTFIX Freeze Bypass):**
  During an active change-freeze window, a `HOTFIX` deployment is permitted to enter `CANARY_10` and advance through canary stages only when it holds `AUTO` approval granted by the `System`, eliminating human approval wait time during production incidents.

- **R4.5 (Freeze Audit Records):**
  Every freeze union activation, freeze union deactivation, freeze-induced pause, and freeze-induced return MUST be written to the service audit log.

## S5. Health Gates and Automated Fault Handling

- **R5.1 (Monitored Candidate Metrics):**
  Whenever a deployment serves non-zero candidate traffic, the controller monitors three metrics scoped to candidate requests: `error_rate` (HTTP 5xx percentage), `p99_latency` (99th-percentile latency in milliseconds), and `availability` (percentage of requests completing without transport error).

- **R5.2 (Evaluation Cadence and Minimum Sample):**
  Health metrics are evaluated on `60`-second tumbling windows aligned to whole UTC minutes. Any window observing fewer than `100` candidate requests is labeled `INSUFFICIENT_DATA` and does not trigger a threshold breach on its own.

- **R5.3 (HEALTH_DEGRADED Detection and Action):**
  Three consecutive evaluation windows breaching any `HEALTH_DEGRADED` threshold trigger `HEALTH_DEGRADED`. Values equal to a threshold do not constitute a breach. When `HEALTH_DEGRADED` fires for a deployment in `CANARY_10` or `CANARY_50`, the controller MUST transition the deployment to `PAUSED_HEALTH` while retaining its current candidate traffic weight.

  | Metric | `HEALTH_DEGRADED` (3 windows) | `HEALTH_CRITICAL` (1 window) |
  | --- | --- | --- |
  | `error_rate` | `> 1.0%` | `> 5.0%` |
  | `p99_latency` | `> 500ms` | `> 2000ms` |
  | `availability` | `< 99.9%` | `< 95.0%` |

- **R5.4 (HEALTH_CRITICAL Detection and Action):**
  Any single evaluation window breaching any `HEALTH_CRITICAL` threshold in `R5.3` triggers `HEALTH_CRITICAL`. Values equal to a threshold do not constitute a breach. When a deployment in `CANARY_10`, `CANARY_50`, or `PAUSED_FREEZE` triggers `HEALTH_CRITICAL`, the controller MUST immediately transition it to `AUTO_ROLLING_BACK` and shift its candidate traffic weight to `0%` within `60` seconds, unconditionally.

- **R5.5 (Severity Precedence):**
  If a single evaluation window simultaneously meets both `HEALTH_CRITICAL` and the third consecutive breach required for `HEALTH_DEGRADED`, `HEALTH_CRITICAL` takes precedence and executes `R5.4`.

- **R5.6 (Manual Resume from PAUSED_HEALTH):**
  Deployments in `PAUSED_HEALTH` never resume automatically. An `Operator` may invoke `resume` only after two consecutive evaluated windows (each with at least `100` candidate requests) complete without breaching any `HEALTH_DEGRADED` threshold. On an accepted `resume`, the controller transitions the deployment back to the canary stage it occupied before entering `PAUSED_HEALTH`.

- **R5.7 (Auto-Rollback Completion):**
  When `AUTO_ROLLING_BACK` reduces candidate traffic to `0%`, the controller restores `100%` of service traffic to `last_known_good` and transitions the deployment to `ROLLED_BACK`.

## S6. Emergency Rollback and Audit Guarantees

- **R6.1 (Emergency Rollback Authorization and Target):**
  Only an `Operator` may invoke `rollback` for a service; `Deployer` and `Approver` roles alone MUST be denied. Emergency rollback requires neither `DUAL_PARTY` nor `AUTO` approval and is permitted during active change-freeze windows. The request may specify an explicit target version, which MUST exist in the service history with terminal status `SUCCEEDED` (any other explicit target MUST be rejected), or may leave the target version blank to restore the service's default rollback baseline.

- **R6.2 (Rollback Record Activation):**
  When an `Operator` invokes `rollback` while a deployment is in `CANARY_10`, `CANARY_50`, `PAUSED_FREEZE`, `PAUSED_HEALTH`, or `PAUSED_REVOKED`, the controller MUST immediately create a distinct rollback deployment record in state `ROLLING_BACK` targeting the selected version, while keeping the offending deployment record in its current non-terminal state until candidate traffic reaches `0%`. If a deployment is already in `AUTO_ROLLING_BACK` or `ROLLING_BACK`, the `rollback` request MUST be rejected with HTTP `409`. A `PENDING_APPROVAL` deployment serves `0%` candidate traffic and is terminated through `reject` (`R2.4`). If no deployment is active, the rollback record enters `ROLLING_BACK` immediately to shift traffic from the currently serving version to the target version.

- **R6.3 (Rollback Traffic Drain and Completion):**
  While in `ROLLING_BACK`, the controller shifts all non-target version traffic (candidate and any displaced prior version) to `0%` and target version traffic to `100%` within `60` seconds. Once `100%` of traffic is served by the target version, any offending deployment transitions to `ROLLED_BACK` and the rollback deployment record transitions to `ROLLED_BACK_COMPLETE`.

- **R6.4 (Immutable Audit Log):**
  Every state transition, approval grant, approval rejection, approval revocation, health classification, traffic ramp start or completion, freeze event, and rollback action MUST be persisted to an append-only audit log capturing `event_id`, `service_id`, `deployment_id`, `actor`, `from_state`, `to_state`, `candidate_traffic_pct`, and UTC `timestamp`.

- **R6.5 (Fail-Closed Audit Writes):**
  If persisting an audit log entry fails, the controller MUST abort the pending transition rather than mutating deployment state or traffic routing without an audit record.

- **R6.6 (Asynchronous Notifications):**
  Outbound webhook and paging notifications triggered by rollout events are best-effort asynchronous deliveries. Retry cadence, backoff intervals, and payload formatting are explicitly left to implementation freedom and MUST NOT delay or block rollout, health-gate, or rollback transitions.
