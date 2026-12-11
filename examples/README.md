# xiryu User-Facing Examples (`examples/`)

All runnable user-facing showcase specifications, real-world config/SQL extraction fixtures, refinement pairs, and dependent-type theorem proofs live under `examples/`.

> **Note:** `domains/<name>/examples/` (under `domains/approval_flow/` and `domains/sql_migration/`) is strictly internal compiler acceptance-gate test data for `domain_engine.py`, not a user-facing showcase directory.

| Directory | Domain / Kernel | What It Demonstrates |
| :--- | :--- | :--- |
| `examples/db/` | `sql_migration` (`.sqlm`), `domain sql-extract`, `db_migration`, `protocol` | Zero-downtime SQL schema migrations in `.sqlm` (`expand_contract_safe.sqlm`, `expand_contract_premature_drop_unsafe.sqlm`, `backfill_null_race_unsafe.sqlm`, `postgres_lock_unsafe.sqlm`, `mysql_online_ddl_safe.sqlm`, `mysql_missing_lock_none_unsafe.sqlm`, `rollback_expand_only_safe.sqlm`, `rollback_after_drop_unsafe.sqlm`, `soft_delete_fk_{safe,unsafe}.sqlm`), real PR `migrations/*.sql` directories (`sql_pr_safe/`, `sql_pr_unsafe/`) lowered via `domain sql-extract`, plus declarative Expand-Contract, Write Skew, and soft-delete FK `.dsl` models |
| `examples/api/` | `protocol`, `workflow`, `state_machine`, `refine` | Idempotency-Key + Saga compensation (`idempotent_saga_{safe,unsafe}.dsl`), multi-tenant BOLA/IDOR authorization (`multitenant_bola_{safe,unsafe}.dsl`), and cross-domain refinement (`payment_v2_design.dsl` -> `payment_v1_req.dsl`) |
| `examples/mobile/` | `protocol` | Offline sync ETag conflict detection (`offline_sync_{safe,unsafe}.dsl`) and single-flight Refresh Token rotation (`token_refresh_{safe,unsafe}.dsl`) |
| `examples/web/` | `protocol` | Browser checkout retry + out-of-order delayed payment Webhook race (`checkout_race_{safe,unsafe}.dsl`) |
| `examples/infra/` | `config_policy`, `cluster`, `domain extract` | Compose / Kubernetes / Terraform extraction (`fixtures/*`) + `include` security & availability policies (incl. `tf_split_sg_policy.dsl`: two security groups whose CIDR union is all of IPv4, the README 60-second demo), rolling deploys, and transactional outbox |
| `examples/guard/` | `xiryu guard` (`compose` pack, waivers, custom pack) | `compose_safe` (PASS) / `compose_unsafe` (FAIL), `waivers.toml` (waives both findings), `custom_pack.toml` (a data-only pack); see [docs/guard.en.md](../docs/guard.en.md) |
| `examples/approval_flow/` | `approval_flow` (`.aflow`) | Representative Python DSFL approval workflow specs (`safe_workflow.aflow`, `unsafe_pay_without_approval.aflow`, `sod_self_approval_unsafe.aflow`) |
| `examples/declarative/` | Custom `.toml` DSFLs | Custom single-file pure-TOML DSFL schemas (`order_flow.toml`, `peterson_dsl.toml`, `approval_declarative.toml`) and `.dsl` specs |
| `examples/refine/` | `refine` (`.xry`) | Core `.xry` stuttering safety refinement (`design.xry`, `requirements.xry`, `map.txt`) |
| `examples/trace_refine/` | `trace refine` (`.xry` + `obs.toml`) | Raw-JSON implementation traces refining an abstract approval workflow: UUID separation-of-duties comparison, array length, `null`, a ghost history flag, a `hidden` variable, and a stutter `rank` (`good.json` conforms; `self_approval.json` violates; `unknown_status.jsonl` is `MAP_NOT_TOTAL`) |
| `examples/tt_universal/` & `examples/poc_tt_bridge/` | `xiryu-tt` (`.xrytt`), `prove` | Unbounded $\forall n \in \mathbb{N}$ inductive proofs (`universal_invariants.xrytt`) and synthesized boolean, bounded-`Nat`, and declarative macro laws (`macro_laws.xrytt`) |
| `examples/poc_rbac/`, `poc_approval/`, `poc_retry/`, `poc_ltl/`, `poc_peterson/`, `poc_theorem/`, `self_verify/` | Core `.xry` & `xiryu-kernel` / `xiryu-tt` | Foundational `.xry` BMC, k-Induction, fair LTL / `ltl_complete`, raw CNF/DRAT (`rbac.cnf`/`rbac.drat`), Peano arithmetic (`add_zero.xrytt`), and architecture self-check (`xiryu_arch.xry`) |
