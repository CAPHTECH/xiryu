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

# 5. Audit a declarative spec for dead states/actions, unused config fields, and weak guards
python3 xiryu.py meta --domain config_policy examples/infra/k8s_policy_safe.dsl
python3 xiryu.py meta --domain cluster --depth 3 examples/infra/outbox_network_safe.dsl

# 6. Or synthesize a declarative schema from requirements.md using one LLM call
python3 xiryu.py domain new my_flow requirements.md --declarative --llm-cmd "claude -p"
```

---

## Built-in Templates

You can use a template directly (`--domain workflow`) or inherit from one via `extends = "workflow"`:

| Template | `state_machine` | Roles / Users / Records | `raw_trans` | Containers (`pool`/`queue`/`bag`) | Default Mode | Included Macros |
| :--- | :---: | :---: | :---: | :---: | :--- | :--- |
| `workflow` | Yes (`state`) | Yes | No | No | `bmc` (`steps` aliased to `horizon`) | `forbid_state`, `forbid_flag`, `require_before`, `separate`, `eventually_state`, `eventually_reach` |
| `state_machine` | Yes (`state`) | No | No | No | `induction` | `never`, `invariant`, `inevitable`, `leads_to` |
| `protocol` | No | No | Yes | No | `ltl_complete` | `never`, `invariant`, `inevitable`, `leads_to` |
| `cluster` | No (`extends = "protocol"`) | No | Yes | Yes | `induction` | Inherited `protocol` macros + `single_leader`, `no_total_outage`, `quorum_ready`, `no_data_loss`, `always_recovers`, `queue_drains` |
| `config_policy` | No (`extends = "cluster"`) | No | Yes | Yes | `bmc` (`default_steps = 0`) | Inherited `cluster` macros + `forbid_flag`, `forbid_public_db`, `require_auth`, `require_encryption`, `require_healthy`, `no_single_point_of_failure` |

> **Note (`inevitable` vs. reachability):** In `state_machine` and `protocol` (and descendants `cluster` and `config_policy`), `inevitable <cond>` lowers to `eventually <cond>` ($\mathbf{F}\,P$ on every fair trace, i.e. $\mathbf{A}\mathbf{F}\,P$, not existential CTL reachability $\mathbf{E}\mathbf{F}\,P$). There is **no** legacy `reachable` macro alias: writing `reachable` fails with `SPEC ERROR: ... unknown directive 'reachable'`.

---

## TOML Schema Reference

- **`[domain]`**:
  - `name`: identifier `[A-Za-z_][A-Za-z0-9_]*`.
  - `extends` *(optional)*: `"workflow" | "state_machine" | "protocol" | "cluster" | "config_policy"` or a relative `.toml` path. Inherits `[limits]`, `[features]`, `[keywords]`, `[exprs]`, `[effects]`, `[properties]`, `[defaults]` (never parent `[[examples]]`).
  - `default_mode`: `"bmc" | "induction" | "ltl" | "ltl_complete"`.
  - `allowed_modes`: subset of those four modes allowed in spec files.
  - `default_steps`: non-negative integer default horizon/step bound (`>= 1` for LTL modes).
- **`[limits]`**: bounds enforced before compilation (`max_steps`, `max_states`, `max_enums`, `max_enum_values <= 1024`, `max_flags`, `max_ints`, `max_int_width <= 1024`, `max_roles`, `max_users`, `max_records`, `max_transitions`, `max_pools`, `max_pool_size`, `max_pool_fields`, `max_queues`, `max_queue_cap`, `max_bags`, `max_bag_cap`, `max_bag_items`). Pool-expanded fields and queue/bag internal variables (`__len`, `__slot_*`, `__cnt_*`) count against `max_flags`, `max_ints`, and `max_enums`. User identifiers and direct references containing `__` are rejected with `SPEC ERROR`.
- **`[features]`**: toggles domain capabilities (`state_machine`, `initial_required`, `roles`, `users`, `flags`, `flags_init_false = true`, `vars`, `ints`, `enums`, `init`, `assume`, `actions`, `raw_trans`, `raw_forbid`, `raw_liveness`, `fairness`, `includes`, `stutter`, `default_fairness = "none" | "weak" | "strong"`, `pools`, `queues`, `bags`). Setting `flags_init_false = false` leaves `flags` unconstrained initially unless constrained by `init` or `kind = "init"` macros.
- **`[keywords]`**: optional surface renames restricted strictly to the 6 allowlisted directives `RENAMEABLE_KEYWORDS = {"steps", "states", "initial", "transition", "assume", "forbid"}` (for example `steps = "horizon"` in `workflow`). Structural and core keywords (`mode`, `action`, `havoc`, `apply`, `rule`, `pool`, `queue`, `bag`, `include`, `roles`, `user`, `records`, `flags`, `var`, `counter`, `int`, `enum`, `init`, `deny`, `trans`, `eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`, etc.) **cannot** be renamed in `[keywords]` (`XiryuError` listing `(steps, states, initial, transition, assume, forbid)`), and target aliases must be valid identifiers without `__` that do not collide with any structural/core/clause/quantifier keyword or another renameable keyword (e.g. `assume = "rule"` or `steps = "mode"` is rejected with `XiryuError`). Note `rule` remains a canonical keyword (active when `features.assume = true`, lowering identically to `assume`), and `apply` is the fixed clause keyword for invoking `[effects.*]` macros inside `transition` / clause-form `action`.
- **`[exprs.<macro_name>]`** *(reusable expression macros, inherited across `extends`)*:
  - Optional `params = [{ name = "...", type = "..." }]` (same valid parameter types as `[properties.*]`: `state`, `flag`, `int`, `enum`, `record`, `role`, `user`, `expr`, `state_or_flag`, `pool`, `queue`, `bag`), optional `distinct_params = [["p1", "p2"]]`, and required `expr = "..."`.
  - Schema load rejects `__`, base/clause keywords (`not`/`and`/`or`/`next`/`unchanged`/`true`/`false`, `when`/`set`/`clear`/`inc`/`dec`/`reset`/`record`/`clear_record`/`do`/`havoc`/`apply`, `enqueue`/`dequeue`/`drop`/`duplicate`), canonical & active surface keywords, quantifier/expr keywords (`forall`/`exists`/`count`/`in`/`actor`/`has_role`/`none`, plus `state` when `state_machine = true`), duplicates with `[properties.*]` or `[effects.*]`, and cyclic `[exprs.*]` recursion (`XiryuError`). User variables/containers/quantifier vars/action params colliding with active `[exprs.*]` fail with `SPEC ERROR`.
  - Callable in any boolean expression (`init`, `assume`, `rule`, `when`, `do`, `forbid`, `eventually`, `always_eventually`, `forall`/`exists`/`count` bodies, `[properties.*]` `expr`/`trigger`/`goal`, `[effects.*]` clauses) as `name(arg1, ...)`, `name()`, or bare `name` (0-param), including bound pool vars (`i`, `i.field`) and indexed pool slots (`nodes[0]`, `nodes[0].field`), expanding to `BoolExpr` AST nodes preserving operator precedence and `next.` / `actor` context rules.
- **`[effects.<macro_name>]`** *(reusable compound effect macros, inherited across `extends`)*:
  - Optional `params`, optional `distinct_params`, and required `clauses` (non-empty string or non-empty list of non-empty strings containing `when`, `set`, `clear`, `inc`, `dec`, `reset`, `record`, `clear_record`, `havoc`, `enqueue`, `dequeue`, `drop`, `duplicate`, `do`, or nested non-cyclic `apply`; cyclic recursion is rejected).
  - Invoked inside `transition` and clause-form `action` (including parameterized `pool` transitions/actions passing bound vars such as `apply mark_draining(i)`) via `apply <name>`, `apply <name>()`, or `apply <name>(arg1, arg2)`. Multiple `apply` clauses per transition/action are allowed and expand inline before conflict checks (`set`+`clear`, `set`+`havoc`, multiple counter/container ops, `record`+`clear_record`) and auto-framing.
- **`[properties.<macro_name>]`**:
  - `kind`: `"forbid" | "eventually" | "always_eventually" | "assume" | "init"` (`assume` / `init` macros use `expr` — 0-parameter macros supported — and append to `assumes` / `inits`).
  - `params`: list of `{ name = "...", type = "state" | "flag" | "int" | "enum" | "record" | "role" | "user" | "expr" | "state_or_flag" | "pool" | "queue" | "bag" }`.
  - `optional_when`: bool; allows trailing `when <expr>` (defaults `{when}` to `true`).
  - `distinct_params`: optional list of `[param1, param2]` pairs checked for distinctness.
  - `expr` (`forbid` / `eventually` / `assume` / `init`) or `trigger` + `goal` (`always_eventually`): domain expressions referencing `{param}` placeholders.
- **`[defaults]`**: optional `assumes`, `forbids` (applied only in `bmc` / `induction`), `fair` (applied only in `ltl` / `ltl_complete`).
- **`[[examples]]`**: required inline gate cases `{ name, expect, spec, auto_steps?, expect_error? }` checked by `xiryu.py domain check <schema.toml>`. The gate requires at least one `VERIFIED` and one `VIOLATION` case, requires every custom `[properties.*]` macro declared in that file to appear in `[[examples]]` and change outcome when disabled (`VIOLATION` for `forbid`/`eventually`/`always_eventually` macros; `VERIFIED` for `assume`/`init` macros — and for `assume`/`init` macros on `VERIFIED` examples with declared transitions/actions, also requires at least one non-stutter transition to be fireable from a reachable state so macros that freeze all transitions fail with `possible violation masking`; note this checks non-vacuity and non-freezing on examples, **not** that the assumption holds in the real system), requires every `[exprs.*]` and `[effects.*]` macro declared in that file (`own_expr_macros`, `own_effect_macros`) to be exercised by at least one passing non-`SPEC ERROR` `[[examples]]` entry, and for `expect = "SPEC ERROR"` checks parsing/lowering `XrySpecError` (and `expect_error` substring if given).

---

## Surface DSL Directives (Summary)

Enabled per `[features]` (with `steps`, `states`, `initial`, `transition`, `assume`, `forbid` surface-renameable per `[keywords]`):
- **Comments**: full-line `# ...` and trailing `# ...` comments are allowed on all `.dsl` lines, including directives, `include <relpath> # ...` lines (empty `include # ...` remains a `SPEC ERROR`), single-line and multi-line `pool { ... }` blocks, transitions, actions, and property calls (control characters and Unicode line separators remain rejected with `SPEC ERROR`).
- `mode <bmc|induction|ltl|ltl_complete>`, `steps <N>` (or `horizon <N>` in `workflow`), `include <relpath>`.
- `states s1, s2, ...`, `initial s`, `roles r1, r2, ...`, `user u: r1, r2`, `records slot1, ...`, `deny <role|user> <transition>`.
- `flags f1, f2, ...` (init `false`), `var v` (unconstrained bool), `counter c max` (`0..max`, init `0`), `int x lo..hi`, `enum e = v1 | v2`.
- **Bounded Pools (`features.pools = true`)**: `pool <name> <size> { <field>: bool | enum(v1, ...) | int lo..hi [= default] ... }` (multi-line or `;`/`,`-separated). Omitting `= default` leaves that field unconstrained (non-deterministic) in initial states. Access slots via `<pool>[<idx>].<field>`, quantify with `forall(v in <pool>: <expr>)`, `exists(v in <pool>: <expr>)`, `count(v in <pool>: <expr>) <cmp> <const>`, compare bound slot identities (`v1 ==/!= v2`), and parameterize `transition name(v in <pool>, ...)` / `action name(v in <pool>, ...)` (fairness on `name` expands across all concrete instances). Built-in `cluster` pool macros (`single_leader`, `no_total_outage`, `quorum_ready`) expect boolean fields `leader` / `healthy` (`quorum_ready` checks `count(...) < 2`, i.e. at least 2 healthy slots) and bind `n` internally (do not declare a symbol named `n` when using them).
- **Bounded FIFO Queues (`features.queues = true`)**: `queue <name> cap <C> of (v1, v2, ...)` (init empty; `"none"` is reserved). Expressions: `<q>.len`, `<q>.empty`, `<q>.full`, `<q>.head ==/!= <item>`, `<q>.contains(<item>)`. Note `<q>.head == x` means `len > 0 and slot_0 == x`, so when `<q>` is empty, `<q>.head != x` evaluates to `true` (guard with `not <q>.empty and <q>.head != x` if non-emptiness is intended). Transition/clause-style action ops: `enqueue <q> <item>` (guards `len < cap`, so it blocks when full), `dequeue <q> [<item>]` (guards `len > 0`, and `slot_0 == <item>` if given).
- **Bounded Multiset Bags (`features.bags = true`)**: `bag <name> cap <C> of (v1, v2, ...)` (init empty; item count bounded by `max_bag_items`, default `16`). Expressions: `<b>.len`, `<b>.empty`, `<b>.full`, `<b>.has(<item>)`, `<b>.count(<item>)`. Transition/clause-style action ops: `enqueue <b> <item>` (blocks when `len == cap`), `dequeue <b> <item>`, `drop <b> <item>`, `duplicate <b> <item>` (guards `cnt_item > 0 and len < cap`).
- `init <expr>`, `assume <expr>` (or `rule <expr>`), `trans <expr>`. **Violation-masking caveat:** `assume`, `rule`, and `kind = "assume"` macros are unchecked assumptions imposed at every step (and inside the inductive step); a wrong assumption removes behaviors and can hide real violations, so put properties to be proved in `forbid` / safety macros rather than `assume`/`rule`.
- `transition name: src -> dst [by r1, ...] [when guard] [set ...] [clear ...] [inc ...] [dec ...] [reset ...] [record ...] [clear_record ...] [havoc v1, ...] [enqueue ...] [dequeue ...] [drop ...] [duplicate ...] [apply macro[(args)]] [do effect]` (`*` allowed as `src` or `dst`). `havoc <v1>[, <v2>...]` exempts `var`/`flag`/`int`/`counter`/`enum`/`record` or `<pool>[idx].<field>` / `<bound_var>.<field>` from auto-framing (rejects `state`, bare containers/pools, container internals, and conflicts with explicit updates on the same variable). `apply <macro>[(args)]` expands `[effects.*]` macro clauses inline before conflict checks and auto-framing.
- `action name: guard => effect` (automatic `unchanged` framing for unmodified variables) or clause-style `action name: [when guard] [set ...] [havoc ...] [enqueue ...] [apply ...] ...` (clause-style `action` works even when `queues`/`bags` are disabled). **Framing rule:** container internal variables (`__len`, `__slot_*`, `__cnt_*`) are exempted from auto-framing **only** when explicitly mutated by `enqueue`/`dequeue`/`drop`/`duplicate` (on a `bag`, only `__len` and `__cnt_<item>` are modified; other item counters remain framed). Merely reading `next.<q>.empty`, `next.<q>.len`, `next.<b>.has(...)`, etc. in `do` or `action =>` still preserves framing on untouched container variables.
- Safety (`bmc` / `induction`): `forbid <expr>` and safety property macros.
- Liveness (`ltl` / `ltl_complete`): `eventually <expr>`, `always_eventually <trig> -> <goal>`, liveness macros, `fair <transition|expr>`, `weak_fair <transition|en -> tk>`, `strong_fair <transition|en -> tk>` (in user mode, `<transition>` applies fairness to each non-denied eligible user action; use `<transition>@<user>` for a single user, or concrete `<name>__<i>@<user>` for parameterized transitions). **`weak_fair` / `strong_fair` caveat:** in `.xry`/DSFL semantics, fairness treats a transition as enabled whenever its `when` guard holds ($\mathbf{F}\mathbf{G}\,\mathit{guard} \to \mathbf{G}\mathbf{F}\,\mathit{taken}$ for `weak_fair`), even if post-state constraints (`trans`/`assume`/`rule` or container capacity/saturation guards) block its effect. Make each fair action's guard imply its effect is possible (and use `strong_fair` when interleaved actions or `drop` can transiently falsify the guard).

---

## Infrastructure Config Extraction (`domain extract`) & `include` Workflow

`xiryu domain extract` converts real infrastructure configs into deterministic `.dsl` `var`/`int`/`assume` (and optional `pool`) declarations using pure Python stdlib (`xiryu-forge/config_extract.py`) with zero third-party dependencies:

```bash
python3 xiryu.py domain extract <auto|compose|k8s|terraform> <input> [-o PATH] [--max-replicas N] [--emit-pools] [--ignore-kind KIND]
```

Note: `<format>` is a positional argument (there is **no** `--format` CLI flag). Extraction is **fail-closed (`exit 2`)** by default on unsupported Kubernetes kinds (`ConfigMap`, `Namespace`, `HorizontalPodAutoscaler` / `HPA`, `DaemonSet`, `Job`, etc.), unparseable/invalid CIDR strings (in K8s `NetworkPolicy` `ipBlock.cidr`/`except` and Terraform SG/NSG CIDR parsing, raising `XiryuError`), Compose `extends` / unknown `depends_on` / `depends_on` sanitized collisions, Terraform `after_unknown` entries outside its benign-only allowlist (e.g. `vpc_security_group_ids`, security/encryption/network/count fields), YAML anchors/aliases/merge keys/ambiguous unquoted colons, or sanitized identifier collisions / control characters.

- **Docker Compose (`compose`)**: YAML/JSON `services:` -> `has_public_port` (incl. `network_mode: host` and published ports; `healthcheck: {disable: true}` / `test: ["NONE"]` are treated as no healthcheck), per-service `svc_<s>_present`, `cfg_<s>_replicas`, `svc_<s>_public`, `svc_<s>_healthcheck`, `svc_<s>_restart_always`, `svc_<s>_depends_on_<d>` (rejects unknown `depends_on` targets and sanitized `depends_on` collisions at extract time; plus `pool services` with `present`, `public`, `healthcheck`, `restart_always`, `replicas` when `--emit-pools` is set).
- **Kubernetes (`k8s`)**: multi-doc YAML/JSON over the explicit supported kind set (`Deployment`, `StatefulSet`, `Service`, `Ingress`, `NetworkPolicy`, `PodDisruptionBudget`, plus list containers `List`, `DeploymentList`, `StatefulSetList`, `ServiceList`, `IngressList`, `NetworkPolicyList`, `PodDisruptionBudgetList`) -> `has_loadbalancer`, `has_nodeport`, `has_public_ingress` (also set by `Service.spec.externalIPs`, `Ingress` rules/backend, `hostNetwork: true`, or container `hostPort`), `has_network_policy` and `default_deny_ingress` (both namespace-aware across all workload namespaces and fail-closed on allow-all rules; invalid `ipBlock.cidr` / `ipBlock.except` CIDR strings fail closed with `XiryuError`), `has_pdb` (`minAvailable > 0`, integer `maxUnavailable < replicas`, or percentage `ceil(replicas * maxUnavailable% / 100) < replicas`, required across **all** declared workloads — or an effective standalone PDB when no workloads exist), per-workload `cfg_<w>_replicas`, `cfg_<w>_max_unavailable`, `cfg_<w>_has_pdb`, and per-PDB `cfg_<p>_min_available` (when sanitized identifier `<p>` ends with `_pdb`) or `cfg_<p>_pdb_min_available` (plus `pool workloads` with `replicas`, `max_unavailable`, `has_pdb` under `--emit-pools`).
  - **Opt-in `--ignore-kind KIND`**: repeatable (`--ignore-kind ConfigMap --ignore-kind Namespace`) and comma-separated (`--ignore-kind ConfigMap,Namespace`), matching manifest `kind` case-sensitively to skip unmodeled metadata/ancillary kinds during `k8s` extraction. When valid unmodeled kinds are skipped and `>= 1` modeled resource remains, the generated `.dsl` header includes `# WARNING: ignored unmodeled K8s kinds (opt-in): <sorted kinds>`. Fails closed with `XiryuError` (`exit 2`) if `--ignore-kind` specifies an empty kind, is used with non-`k8s` formats (`compose`/`terraform` or `auto` detecting them), if all documents are ignored leaving zero modeled resources, or if any security-modeled K8s kind (`Deployment`, `StatefulSet`, `Service`, `Ingress`, `NetworkPolicy`, `PodDisruptionBudget`, and `*List`, checked case-insensitively) is passed (`cannot ignore security-modeled Kubernetes kind '...'`).
- **Terraform (`terraform`)**: `terraform show -json` plan (`planned_values.root_module` + `child_modules`) -> `has_public_ingress` (Azure NSG `azurerm_network_security_rule` / `azurerm_network_security_group` also treats `"any"` case-insensitively alongside `"*"` and `"internet"` in `source_address_prefix` / `source_address_prefixes` as public, and sets `public_db_exposed` if touching DB ports), `public_db_exposed`, `has_unencrypted_storage`, `publicly_accessible`, and per-resource `cfg_<ident>_count` for indexed/counted/compute/DB resources (where `<ident>` is sanitized `<name>` or `<module>_<name>`, plus `pool resources` with `public`, `encrypted` under `--emit-pools`). Invalid CIDR strings fail closed with `XiryuError` (`exit 2`).
- **Unmodeled fields**: container/pod security fields such as `privileged`, `securityContext`, `capabilities`, `hostPath`, `docker.sock` mounts, and image tags are not extracted into the `.dsl` model.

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

## Domain-Level Reachability & Mutation Audit (`meta --domain`)

`xiryu meta --domain <domain> <spec.dsl>` (`xiryu-forge/declarative_meta.py`) audits declarative `.toml` specs for dead branches, redundant guards/assumptions, and unused extracted config fields:

```bash
python3 xiryu.py meta --domain <name_or_toml> [--depth N | --auto-steps [MAX]] [--jobs N] [--strict] [--verify-mutants-tv] [--no-reachability] <spec.dsl>
```

1. **Base Verification Gate**: runs full base verification (1-step DRAT TV + explicit cross-check; honors `--auto-steps` / `--depth`, though both flags are ignored in fixed-bound `mode bmc` / `mode ltl` and apply only to `induction` / `ltl_complete`). If base is not `VERIFIED`, exits immediately (`1` `VIOLATION`, `3` `VACUOUS`/`INCONCLUSIVE`, `4` `REJECTED`, `2` `SPEC ERROR`/`ERROR`/`DOMAIN MISMATCH`) without running mutations. Python DSFLs (e.g. `approval_flow`) fail with exit `2` (`meta --domain` currently supports declarative `.toml` DSFLs only).
2. **Pre-mutation Reachability Sanity Pass** (skip with `--no-reachability`): explicit BFS over Path B `BSemantics` checks every declared `state` and non-stutter `action`/`transition`. In `mode bmc`, bounded warnings read `DEAD STATE (within <steps> steps): <s> not reached within BMC bound` and `DEAD ACTION (within <steps> steps): <act> never fires within BMC bound`; in `induction` / `ltl` / `ltl_complete`, warnings read `DEAD STATE: <s> is unreachable` and `DEAD ACTION: <act> can never fire`. Catches localized contradictions (such as `assume state == s2 -> false`) that mask dead branches.
3. **Domain-Level Pre-Expansion Mutants** (over resolved/included `.dsl` lines using the schema's configured `[keywords]` so `pool`/`queue`/`bag` actions mutate as one logical unit with `file:line` labels):
   - Guard weakening (`when` drop + individual top-level `and` conjunct drops on `transition` and clause/arrow `action`).
   - Constraint / fairness removal (`deny`, `assume`, `rule`, `fair`, `weak_fair`, `strong_fair`, and `kind = "assume"` macros).
   - Extracted / included config degradation: flips `assume`/`rule`/`init` boolean config flags (`has_*`, `svc_*`, `cfg_*`, `default_deny_*`, security flags, or included config booleans) and decrements `cfg_*_replicas` / `cfg_*_count` / `cfg_*_min_available` (`K -> K - 1`, or increments `cfg_*_max_unavailable`).
4. **Statuses, `--strict`, and `# meta:allow-redundant` / `:all`**:
   - `CAUGHT` (`VIOLATION` on safety guards `when`/`=>`/`deny`, fairness `fair*`, and config/limit checks `cfg_*`/`has_*`/`svc_*`), `ASSUME-REQUIRED` (`VIOLATION` when removing an `assume`/`rule`/`kind="assume"` macro line exposes a violation — printed as `[meta] ASSUME-REQUIRED (review: removing '...' exposes VIOLATION — verify assumption holds in reality): '...'` and tracked separately in `assume_required=`), `SURVIVED` (`VERIFIED`), `REDUNDANT (allowed)` (`SURVIVED` exempted via comment annotation — `# meta:allow-redundant` or `# meta:allow-redundant:all` placed **either** on the preceding comment line **or** as a trailing `#` comment on the directive line itself; bare `# meta:allow-redundant` exempts conjunct/constraint/config mutations such as `weaken_guard_conjunct`, `remove_assume`, or `degrade_config_*`, while full `when`/`=>` guard removal requires `# meta:allow-redundant:all`), `VACUOUS` (never counted as `CAUGHT`), and `INCONCLUSIVE` (escalated via `--depth` / `--auto-steps` in `induction` / `ltl_complete`; ignored in `bmc`).
   - Mutants run in parallel (`--jobs N`) using `runner.verify_spec` + explicit cross-check (`--verify-mutants-tv` additionally enforces 1-step DRAT TV on every mutant).
   - **Exit codes**: matching `.xry` `meta` parity, exits `1` by default whenever any unallowed `SURVIVED` mutant exists (`survived > 0`) or 0 mutants were generated; exits `0` when base is `VERIFIED`, `>= 1` mutant ran, and `survived == 0` (even if `assume_required > 0` — `ASSUME-REQUIRED` is a human review flag rather than an error exit, so it exits `0` even under `--strict`). Under `--strict`, **also** exits `1` on any reachability warning (`DEAD STATE`/`DEAD ACTION`), reachability explicit budget exceeded (`reachability_over_budget`), `VACUOUS`, or `INCONCLUSIVE`. (Non-`--domain` `xiryu meta <spec.xry>` remains unchanged and exits `1` on any `WARN`/`UNDECIDED`.)

---

## Guarantees & Assurance Levels (incl. LTL Deadlock / `stutter` Warning)

> **Important (LTL Deadlock & `stutter`):** Consistent with `.xry`, finite runs that deadlock (no enabled transition/action) are **never** LTL counterexamples. Both `workflow` and `state_machine` default to `stutter = false`: if a workflow can halt in an undesired state without looping forever, `mode ltl_complete` can report `INFINITE-STEP VERIFIED` on liveness properties because halted runs are excluded. When stuck states must violate liveness, set `stutter = true` in `[features]` or add explicit self-loops.

> **Role-only `deny`:** Without `user` declarations, transitions take a single role in `by <role>`, and `deny <role> <transition>` disables that transition. Multiple roles in `by r1, r2` require at least one `user` declaration (where `deny` enforces deny-overrides per eligible user).

Every verified declarative spec prints `[xiryu] Assurance:`:
- **`declarative+tv+explore`**: Path A (`.xry` → CaDiCaL → `xiryu-kernel` DRAT) and Path B (`BSemantics`) passed kernel-certified 1-step DRAT TV **and** agreed with the explicit-state explorer (`explore` / `explore_induction` / fair-SCC `explore_ltl`); counterexamples (`VIOLATION`) are replayed step-by-step against Path B (`replay_trace` / `replay_lasso`) and displayed in domain terms.
- **`declarative+tv`** (Result line suffixed `(TV-only; explicit search skipped)`): 1-step DRAT TV passed and `xiryu-kernel` certified the `.xry`, while the explicit-state explorer exceeded its state/time budget (`--require-reference` converts this to `INCONCLUSIVE`, exit 3) or bounded `fair_run` vacuity differed from unbounded fair cycles.
- **`none`** (`INCONCLUSIVE`, exit 3): explicit search over budget under `--require-reference`, k-induction CTI / incomplete LTL bound, or bounded `mode ltl` where `NO LASSO WITHIN N STEPS` held within `steps` while `explore_ltl` found an infinite fair counterexample beyond `steps` (increase `steps` or switch to `mode ltl_complete`).
- **Refinement & Dependent-Type Macro Proofs**: Declarative `.toml` domains integrate directly with `xiryu.py refine [--domain D] [--design-domain D1] [--req-domain D2] <design> <req> <map.txt>` (enforcing 1-step DRAT TV before checking stuttering safety simulation; see [refinement.en.md](refinement.en.md)) and `xiryu.py prove --equiv / --implies "<lhs>" "<rhs>" --domain <D>` (machine-checking propositional `[exprs.*]` and `forbid`/`assume`/`init` `[properties.*]` macro laws in `xiryu-tt`).
- **Residual risk (shared frontend & desugaring):** Path A (`emit_xry`) and Path B (`build_semantics`) share the same frontend (`parse_declarative_spec`) and AST desugaring — including `user` expansion, `deny`, `inc`/`dec` saturation guards, `[exprs.*]` / `[effects.*]` (`apply`) / `[properties.*]` macro expansion, per-user fairness expansion, and `defaults` — and `explore` / `explore_induction` / `explore_ltl` evaluate Path B's `BSemantics`. Thus 1-step TV and `explore` verify backend lowering equivalence, NOT frontend/desugaring or custom macro correctness; mitigate those with thorough `VERIFIED` + `VIOLATION` `[[examples]]` and `domain check` (and `prove --equiv` / `--implies --domain` for propositional macro identities). Note also `--reference-memory` and `--no-cache` are ignored for in-process declarative execution.
