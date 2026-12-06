# Declarative DSFLs (TOML Schema) in `xiryu`

Declarative Domain-Specific Formal Languages let any project define a custom verification language in a **single zero-dependency `.toml` file** (typically 30–100 lines) with **no untrusted Python code** to write or sandbox.

Every spec verified against a declarative schema runs through a shared declarative frontend (`parse_declarative_spec`, which resolves includes, expands `user`/`deny`/`inc`/`dec` saturation guards, macros, and `defaults`) into two lowering backends inside `xiryu-forge/declarative_domain.py`:
1. **Path A (`emit_xry`)** → `.xry` IR → `bmc_compiler` → CaDiCaL → `xiryu-kernel` (DRAT).
2. **Path B (`build_semantics`)** → symbolic `domain_tv.BSemantics` data.

At runtime, every invocation runs **kernel-certified 1-step DRAT translation validation** (`domain_tv.validate_translation`) between Path A and Path B plus a **budgeted explicit-state cross-check** (`explore`, `explore_induction`, or fair-SCC `explore_ltl`) over Path B's semantics, supporting all four `.xry` verification modes: `bmc`, `induction`, `ltl`, and `ltl_complete`.

---

## Quick Start

```bash
# 1. Scaffold a starter declarative schema (templates: workflow | state_machine | protocol)
python3 xiryu.py domain init ./my_flow.toml --template workflow

# 2. Validate the schema and all inline [[examples]]
python3 xiryu.py domain check ./my_flow.toml

# 3. Verify project spec(s) directly with the schema file (or template name)
python3 xiryu.py check --domain ./my_flow.toml specs/*.dsl
python3 xiryu.py check --domain examples/declarative/peterson_dsl.toml --auto-steps 20 examples/declarative/peterson_liveness.dsl
python3 xiryu.py check --domain cluster examples/infra/rolling_deploy_safe.dsl examples/infra/outbox_network_safe.dsl

# 4. Extract Compose/K8s/Terraform configs into .dsl and verify against config_policy
python3 xiryu.py domain extract auto examples/infra/fixtures/k8s_deploy_safe.yml -o extracted.dsl
python3 xiryu.py check --domain config_policy examples/infra/k8s_policy_safe.dsl

# 5. Or synthesize a declarative schema from requirements.md using one LLM call
python3 xiryu.py domain new my_flow requirements.md --declarative --llm-cmd "claude -p"
```

---

## Built-in Templates

You can use a template directly (`--domain workflow`) or inherit from one via `extends = "workflow"`:

| Template | `state_machine` | Roles / Users / Records | `raw_trans` | Containers (`pool`/`queue`/`bag`) | Default Mode | Included Macros |
| :--- | :---: | :---: | :---: | :---: | :--- | :--- |
| `workflow` | Yes (`state`) | Yes | No | No | `bmc` (`steps` aliased to `horizon`) | `forbid_state`, `forbid_flag`, `require_before`, `separate`, `eventually_state`, `eventually_reach` |
| `state_machine` | Yes (`state`) | No | No | No | `induction` | `never`, `invariant`, `reachable`, `leads_to` |
| `protocol` | No | No | Yes | No | `ltl_complete` | `never`, `invariant`, `reachable`, `leads_to` |
| `cluster` | No (`extends = "protocol"`) | No | Yes | Yes | `induction` | Inherited `protocol` macros + `single_leader`, `no_total_outage`, `quorum_ready`, `no_data_loss`, `always_recovers`, `queue_drains` |
| `config_policy` | No (`extends = "cluster"`) | No | Yes | Yes | `bmc` (`default_steps = 0`) | Inherited `cluster` macros + `forbid_flag`, `forbid_public_db`, `require_auth`, `require_encryption`, `require_healthy`, `no_single_point_of_failure` |

---

## TOML Schema Reference

- **`[domain]`**:
  - `name`: identifier `[A-Za-z_][A-Za-z0-9_]*`.
  - `extends` *(optional)*: `"workflow" | "state_machine" | "protocol" | "cluster" | "config_policy"` or a relative `.toml` path. Inherits `[limits]`, `[features]`, `[keywords]`, `[properties]`, `[defaults]` (never parent `[[examples]]`).
  - `default_mode`: `"bmc" | "induction" | "ltl" | "ltl_complete"`.
  - `allowed_modes`: subset of those four modes allowed in spec files.
  - `default_steps`: non-negative integer default horizon/step bound (`>= 1` for LTL modes).
- **`[limits]`**: bounds enforced before compilation (`max_steps`, `max_states`, `max_enums`, `max_enum_values <= 1024`, `max_flags`, `max_ints`, `max_int_width <= 1024`, `max_roles`, `max_users`, `max_records`, `max_transitions`, `max_pools`, `max_pool_size`, `max_pool_fields`, `max_queues`, `max_queue_cap`, `max_bags`, `max_bag_cap`).
- **`[features]`**: toggles domain capabilities (`state_machine`, `initial_required`, `roles`, `users`, `flags`, `vars`, `ints`, `enums`, `init`, `assume`, `actions`, `raw_trans`, `raw_forbid`, `raw_liveness`, `fairness`, `includes`, `stutter`, `default_fairness = "none" | "weak" | "strong"`, `pools`, `queues`, `bags`).
- **`[keywords]`**: optional renames of any surface directive (`mode`, `steps`, `states`, `initial`, `roles`, `user`, `records`, `flags`, `var`, `counter`, `int`, `enum`, `pool`, `queue`, `bag`, `init`, `assume`, `deny`, `transition`, `action`, `trans`, `forbid`, `eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`, `include`).
- **`[properties.<macro_name>]`**:
  - `kind`: `"forbid" | "eventually" | "always_eventually"`.
  - `params`: list of `{ name = "...", type = "state" | "flag" | "int" | "enum" | "record" | "role" | "user" | "expr" | "state_or_flag" | "pool" | "queue" | "bag" }`.
  - `optional_when`: bool; allows trailing `when <expr>` (defaults `{when}` to `true`).
  - `distinct_params`: optional list of `[param1, param2]` pairs checked for distinctness.
  - `expr` (`forbid` / `eventually`) or `trigger` + `goal` (`always_eventually`): domain expressions referencing `{param}` placeholders.
- **`[defaults]`**: optional `assumes`, `forbids` (applied only in `bmc` / `induction`), `fair` (applied only in `ltl` / `ltl_complete`).
- **`[[examples]]`**: required inline gate cases `{ name, expect, spec, auto_steps?, expect_error? }` checked by `xiryu.py domain check <schema.toml>`. The gate requires at least one `VERIFIED` and one `VIOLATION` case, requires every custom `[properties.*]` macro declared in that file to appear in `[[examples]]` and trigger a real `VIOLATION` (re-checked with the macro disabled so dead/always-false macros fail), and for `expect = "SPEC ERROR"` checks parsing/lowering `XrySpecError` (and `expect_error` substring if given).

---

## Surface DSL Directives (Summary)

Enabled per `[features]` and surface-named per `[keywords]`:
- `mode <bmc|induction|ltl|ltl_complete>`, `steps <N>` (or `horizon <N>` in `workflow`), `include <relpath>`.
- `states s1, s2, ...`, `initial s`, `roles r1, r2, ...`, `user u: r1, r2`, `records slot1, ...`, `deny <role|user> <transition>`.
- `flags f1, f2, ...` (init `false`), `var v` (unconstrained bool), `counter c max` (`0..max`, init `0`), `int x lo..hi`, `enum e = v1 | v2`.
- **Bounded Pools (`features.pools = true`)**: `pool <name> <size> { <field>: bool | enum(v1, ...) | int lo..hi [= default] ... }` (multi-line or `;`/`,`-separated). Access slots via `<pool>[<idx>].<field>`, quantify with `forall(v in <pool>: <expr>)`, `exists(v in <pool>: <expr>)`, `count(v in <pool>: <expr>) <cmp> <const>`, compare bound slot identities (`v1 ==/!= v2`), and parameterize `transition name(v in <pool>, ...)` / `action name(v in <pool>, ...)` (fairness on `name` expands across all concrete instances).
- **Bounded FIFO Queues (`features.queues = true`)**: `queue <name> cap <C> of (v1, v2, ...)` (init empty; `"none"` is reserved). Expressions: `<q>.len`, `<q>.empty`, `<q>.full`, `<q>.head ==/!= <item>`, `<q>.contains(<item>)`. Transition/clause-style action ops: `enqueue <q> <item>`, `dequeue <q> [<item>]`.
- **Bounded Multiset Bags (`features.bags = true`)**: `bag <name> cap <C> of (v1, v2, ...)` (init empty). Expressions: `<b>.len`, `<b>.empty`, `<b>.full`, `<b>.has(<item>)`, `<b>.count(<item>)`. Transition/clause-style action ops: `enqueue <b> <item>`, `dequeue <b> <item>`, `drop <b> <item>`, `duplicate <b> <item>`.
- `init <expr>`, `assume <expr>`, `trans <expr>`.
- `transition name: src -> dst [by r1, ...] [when guard] [set ...] [clear ...] [inc ...] [dec ...] [reset ...] [record ...] [clear_record ...] [enqueue ...] [dequeue ...] [drop ...] [duplicate ...] [do effect]` (`*` allowed as `src` or `dst`).
- `action name: guard => effect` (automatic frame conditions for unmodified variables) or clause-style `action name: [when guard] [set ...] [enqueue ...]` when `queues`/`bags` are enabled.
- Safety (`bmc` / `induction`): `forbid <expr>` and safety property macros.
- Liveness (`ltl` / `ltl_complete`): `eventually <expr>`, `always_eventually <trig> -> <goal>`, liveness macros, `fair <transition|expr>`, `weak_fair <transition|en -> tk>`, `strong_fair <transition|en -> tk>` (in user mode, `<transition>` applies fairness to each non-denied eligible user action; use `<transition>@<user>` for a single user).

---

## Infrastructure Config Extraction (`domain extract`) & `include` Workflow

`xiryu domain extract` converts real infrastructure configs into deterministic `.dsl` `var`/`int`/`assume` (and optional `pool`) declarations using pure Python stdlib (`xiryu-forge/config_extract.py`) with zero third-party dependencies:

```bash
python3 xiryu.py domain extract <auto|compose|k8s|terraform> <input> [-o PATH] [--max-replicas N] [--emit-pools]
```

- **Docker Compose (`compose`)**: YAML/JSON `services:` -> `has_public_port`, per-service `svc_<s>_present`, `cfg_<s>_replicas`, `svc_<s>_public`, `svc_<s>_healthcheck`, `svc_<s>_restart_always`, `svc_<s>_depends_on_<d>` (plus `pool services` with `--emit-pools`).
- **Kubernetes (`k8s`)**: multi-doc YAML/JSON (`Deployment`, `StatefulSet`, `Service`, `NetworkPolicy`, `PodDisruptionBudget`, `List`) -> `has_loadbalancer`, `has_nodeport`, `has_public_ingress`, `has_network_policy`, `default_deny_ingress`, `has_pdb`, per-workload `cfg_<w>_replicas`, `cfg_<w>_max_unavailable`, `cfg_<w>_has_pdb` (plus `pool workloads` with `--emit-pools`).
- **Terraform (`terraform`)**: `terraform show -json` plan (`planned_values.root_module` + `child_modules`) -> `has_public_ingress`, `public_db_exposed`, `has_unencrypted_storage`, `publicly_accessible`, per-resource `cfg_<res>_count` (plus `pool resources` with `--emit-pools`).

Combine extracted snippets with `config_policy` or `cluster` via `include` (see `examples/infra/`):

```dsl
mode bmc
steps 0
include k8s_safe_extracted.dsl
forbid_flag has_public_ingress
require_auth default_deny_ingress and has_network_policy
no_single_point_of_failure cfg_web_api_replicas
```

---

## Guarantees & Assurance Levels (incl. LTL Deadlock / `stutter` Warning)

> **Important (LTL Deadlock & `stutter`):** Consistent with `.xry`, finite runs that deadlock (no enabled transition/action) are **never** LTL counterexamples. Both `workflow` and `state_machine` default to `stutter = false`: if a workflow can halt in an undesired state without looping forever, `mode ltl_complete` can report `INFINITE-STEP VERIFIED` on liveness properties because halted runs are excluded. When stuck states must violate liveness, set `stutter = true` in `[features]` or add explicit self-loops.

> **Role-only `deny`:** Without `user` declarations, transitions take a single role in `by <role>`, and `deny <role> <transition>` disables that transition. Multiple roles in `by r1, r2` require at least one `user` declaration (where `deny` enforces deny-overrides per eligible user).

Every verified declarative spec prints `[xiryu] Assurance:`:
- **`declarative+tv+explore`**: Path A (`.xry` → CaDiCaL → `xiryu-kernel` DRAT) and Path B (`BSemantics`) passed kernel-certified 1-step DRAT TV **and** agreed with the explicit-state explorer (`explore` / `explore_induction` / fair-SCC `explore_ltl`); counterexamples (`VIOLATION`) are replayed step-by-step against Path B (`replay_trace` / `replay_lasso`) and displayed in domain terms.
- **`declarative+tv`** (Result line suffixed `(TV-only; explicit search skipped)`): 1-step DRAT TV passed and `xiryu-kernel` certified the `.xry`, while the explicit-state explorer exceeded its state/time budget (`--require-reference` converts this to `INCONCLUSIVE`, exit 3) or bounded `fair_run` vacuity differed from unbounded fair cycles.
- **`none`** (`INCONCLUSIVE`, exit 3): explicit search over budget under `--require-reference`, k-induction CTI / incomplete LTL bound, or bounded `mode ltl` where `NO LASSO WITHIN N STEPS` held within `steps` while `explore_ltl` found an infinite fair counterexample beyond `steps` (increase `steps` or switch to `mode ltl_complete`).
- **Residual risk (shared frontend & desugaring):** Path A (`emit_xry`) and Path B (`build_semantics`) share the same frontend (`parse_declarative_spec`) and AST desugaring — including `user` expansion, `deny`, `inc`/`dec` saturation guards, `[properties.*]` macro expansion, per-user fairness expansion, and `defaults` — and `explore` / `explore_induction` / `explore_ltl` evaluate Path B's `BSemantics`. Thus 1-step TV and `explore` verify backend lowering equivalence, NOT frontend/desugaring or custom macro correctness; mitigate those with thorough `VERIFIED` + `VIOLATION` `[[examples]]` and `domain check`. Note also `--reference-memory` and `--no-cache` are ignored for in-process declarative execution.
