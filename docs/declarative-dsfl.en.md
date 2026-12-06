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
- **`[limits]`**: bounds enforced before compilation (`max_steps`, `max_states`, `max_enums`, `max_enum_values <= 1024`, `max_flags`, `max_ints`, `max_int_width <= 1024`, `max_roles`, `max_users`, `max_records`, `max_transitions`, `max_pools`, `max_pool_size`, `max_pool_fields`, `max_queues`, `max_queue_cap`, `max_bags`, `max_bag_cap`, `max_bag_items`). Pool-expanded fields and queue/bag internal variables (`__len`, `__slot_*`, `__cnt_*`) count against `max_flags`, `max_ints`, and `max_enums`. User identifiers and direct references containing `__` are rejected with `SPEC ERROR`.
- **`[features]`**: toggles domain capabilities (`state_machine`, `initial_required`, `roles`, `users`, `flags`, `flags_init_false = true`, `vars`, `ints`, `enums`, `init`, `assume`, `actions`, `raw_trans`, `raw_forbid`, `raw_liveness`, `fairness`, `includes`, `stutter`, `default_fairness = "none" | "weak" | "strong"`, `pools`, `queues`, `bags`). Setting `flags_init_false = false` leaves `flags` unconstrained initially unless constrained by `init` or `kind = "init"` macros.
- **`[keywords]`**: optional renames of any surface directive (`mode`, `steps`, `states`, `initial`, `roles`, `user`, `records`, `flags`, `var`, `counter`, `int`, `enum`, `pool`, `queue`, `bag`, `init`, `assume`, `rule`, `deny`, `transition`, `action`, `havoc`, `trans`, `forbid`, `eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`, `include`). Note `rule` is its own canonical keyword (active when `features.assume = true`, lowering identically to `assume`), so renaming `assume = "rule"` without also renaming `rule` raises a duplicate surface keyword error.
- **`[properties.<macro_name>]`**:
  - `kind`: `"forbid" | "eventually" | "always_eventually" | "assume" | "init"` (`assume` / `init` macros use `expr` — 0-parameter macros supported — and append to `assumes` / `inits`).
  - `params`: list of `{ name = "...", type = "state" | "flag" | "int" | "enum" | "record" | "role" | "user" | "expr" | "state_or_flag" | "pool" | "queue" | "bag" }`.
  - `optional_when`: bool; allows trailing `when <expr>` (defaults `{when}` to `true`).
  - `distinct_params`: optional list of `[param1, param2]` pairs checked for distinctness.
  - `expr` (`forbid` / `eventually` / `assume` / `init`) or `trigger` + `goal` (`always_eventually`): domain expressions referencing `{param}` placeholders.
- **`[defaults]`**: optional `assumes`, `forbids` (applied only in `bmc` / `induction`), `fair` (applied only in `ltl` / `ltl_complete`).
- **`[[examples]]`**: required inline gate cases `{ name, expect, spec, auto_steps?, expect_error? }` checked by `xiryu.py domain check <schema.toml>`. The gate requires at least one `VERIFIED` and one `VIOLATION` case, requires every custom `[properties.*]` macro declared in that file to appear in `[[examples]]` and change outcome when disabled (`VIOLATION` for `forbid`/`eventually`/`always_eventually` macros; `VERIFIED` for `assume`/`init` macros), and for `expect = "SPEC ERROR"` checks parsing/lowering `XrySpecError` (and `expect_error` substring if given).

---

## Surface DSL Directives (Summary)

Enabled per `[features]` and surface-named per `[keywords]`:
- `mode <bmc|induction|ltl|ltl_complete>`, `steps <N>` (or `horizon <N>` in `workflow`), `include <relpath>`.
- `states s1, s2, ...`, `initial s`, `roles r1, r2, ...`, `user u: r1, r2`, `records slot1, ...`, `deny <role|user> <transition>`.
- `flags f1, f2, ...` (init `false`), `var v` (unconstrained bool), `counter c max` (`0..max`, init `0`), `int x lo..hi`, `enum e = v1 | v2`.
- **Bounded Pools (`features.pools = true`)**: `pool <name> <size> { <field>: bool | enum(v1, ...) | int lo..hi [= default] ... }` (multi-line or `;`/`,`-separated). Omitting `= default` leaves that field unconstrained (non-deterministic) in initial states. Access slots via `<pool>[<idx>].<field>`, quantify with `forall(v in <pool>: <expr>)`, `exists(v in <pool>: <expr>)`, `count(v in <pool>: <expr>) <cmp> <const>`, compare bound slot identities (`v1 ==/!= v2`), and parameterize `transition name(v in <pool>, ...)` / `action name(v in <pool>, ...)` (fairness on `name` expands across all concrete instances). Built-in `cluster` pool macros (`single_leader`, `no_total_outage`, `quorum_ready`) expect boolean fields `leader` / `healthy` (`quorum_ready` checks `count(...) < 2`, i.e. at least 2 healthy slots) and bind `n` internally (do not declare a symbol named `n` when using them).
- **Bounded FIFO Queues (`features.queues = true`)**: `queue <name> cap <C> of (v1, v2, ...)` (init empty; `"none"` is reserved). Expressions: `<q>.len`, `<q>.empty`, `<q>.full`, `<q>.head ==/!= <item>`, `<q>.contains(<item>)`. Note `<q>.head == x` means `len > 0 and slot_0 == x`, so when `<q>` is empty, `<q>.head != x` evaluates to `true` (guard with `not <q>.empty and <q>.head != x` if non-emptiness is intended). Transition/clause-style action ops: `enqueue <q> <item>` (guards `len < cap`, so it blocks when full), `dequeue <q> [<item>]` (guards `len > 0`, and `slot_0 == <item>` if given).
- **Bounded Multiset Bags (`features.bags = true`)**: `bag <name> cap <C> of (v1, v2, ...)` (init empty; item count bounded by `max_bag_items`, default `16`). Expressions: `<b>.len`, `<b>.empty`, `<b>.full`, `<b>.has(<item>)`, `<b>.count(<item>)`. Transition/clause-style action ops: `enqueue <b> <item>` (blocks when `len == cap`), `dequeue <b> <item>`, `drop <b> <item>`, `duplicate <b> <item>` (guards `cnt_item > 0 and len < cap`).
- `init <expr>`, `assume <expr>` (or `rule <expr>`), `trans <expr>`.
- `transition name: src -> dst [by r1, ...] [when guard] [set ...] [clear ...] [inc ...] [dec ...] [reset ...] [record ...] [clear_record ...] [havoc v1, ...] [enqueue ...] [dequeue ...] [drop ...] [duplicate ...] [do effect]` (`*` allowed as `src` or `dst`). `havoc <v1>[, <v2>...]` exempts `var`/`flag`/`int`/`counter`/`enum`/`record` or `<pool>[idx].<field>` / `<bound_var>.<field>` from auto-framing (rejects `state`, bare containers/pools, container internals, and conflicts with explicit updates on the same variable).
- `action name: guard => effect` (automatic `unchanged` framing for unmodified variables) or clause-style `action name: [when guard] [set ...] [havoc ...] [enqueue ...] ...` (clause-style `action` works even when `queues`/`bags` are disabled). **Framing rule:** container internal variables (`__len`, `__slot_*`, `__cnt_*`) are exempted from auto-framing **only** when explicitly mutated by `enqueue`/`dequeue`/`drop`/`duplicate` (on a `bag`, only `__len` and `__cnt_<item>` are modified; other item counters remain framed). Merely reading `next.<q>.empty`, `next.<q>.len`, `next.<b>.has(...)`, etc. in `do` or `action =>` still preserves framing on untouched container variables.
- Safety (`bmc` / `induction`): `forbid <expr>` and safety property macros.
- Liveness (`ltl` / `ltl_complete`): `eventually <expr>`, `always_eventually <trig> -> <goal>`, liveness macros, `fair <transition|expr>`, `weak_fair <transition|en -> tk>`, `strong_fair <transition|en -> tk>` (in user mode, `<transition>` applies fairness to each non-denied eligible user action; use `<transition>@<user>` for a single user, or concrete `<name>__<i>@<user>` for parameterized transitions). **`weak_fair` caveat:** `weak_fair` checks `GF(guard) -> GF(taken)` — if another action (such as `drop` or an interleaved transition) can momentarily falsify the guard, use `strong_fair` (`GF(enabled) -> GF(taken)`).

---

## Infrastructure Config Extraction (`domain extract`) & `include` Workflow

`xiryu domain extract` converts real infrastructure configs into deterministic `.dsl` `var`/`int`/`assume` (and optional `pool`) declarations using pure Python stdlib (`xiryu-forge/config_extract.py`) with zero third-party dependencies:

```bash
python3 xiryu.py domain extract <auto|compose|k8s|terraform> <input> [-o PATH] [--max-replicas N] [--emit-pools]
```

Note: `<format>` is a positional argument (there is **no** `--format` CLI flag). Extraction is **fail-closed (`exit 2`)** on unsupported Kubernetes kinds, Compose `extends`, Terraform `after_unknown` on security-relevant attributes, YAML anchors/aliases/merge keys/ambiguous unquoted colons, or sanitized identifier collisions / control characters.

- **Docker Compose (`compose`)**: YAML/JSON `services:` -> `has_public_port` (incl. `network_mode: host` and published ports; `healthcheck: {disable: true}` / `test: ["NONE"]` are treated as no healthcheck), per-service `svc_<s>_present`, `cfg_<s>_replicas`, `svc_<s>_public`, `svc_<s>_healthcheck`, `svc_<s>_restart_always`, `svc_<s>_depends_on_<d>` (plus `pool services` with `present`, `public`, `healthcheck`, `restart_always`, `replicas` when `--emit-pools` is set).
- **Kubernetes (`k8s`)**: multi-doc YAML/JSON over the explicit supported kind set (`Deployment`, `StatefulSet`, `Service`, `Ingress`, `NetworkPolicy`, `PodDisruptionBudget`, `List`) -> `has_loadbalancer`, `has_nodeport`, `has_public_ingress` (also set by `Ingress` rules/backend, `hostNetwork: true`, or container `hostPort`), `has_network_policy`, `default_deny_ingress` (namespace-aware across workloads and allow-all rules), `has_pdb` (`minAvailable > 0` or `maxUnavailable < replicas` / `< 100%`), per-workload `cfg_<w>_replicas`, `cfg_<w>_max_unavailable`, `cfg_<w>_has_pdb`, and per-PDB `cfg_<p>_min_available` (when PDB name ends with `_pdb`) or `cfg_<p>_pdb_min_available` (plus `pool workloads` with `replicas`, `max_unavailable`, `has_pdb` under `--emit-pools`).
- **Terraform (`terraform`)**: `terraform show -json` plan (`planned_values.root_module` + `child_modules`) -> `has_public_ingress`, `public_db_exposed`, `has_unencrypted_storage`, `publicly_accessible`, and per-resource `cfg_<ident>_count` for indexed/counted/compute/DB resources (where `<ident>` is sanitized `<name>` or `<module>_<name>`, plus `pool resources` with `public`, `encrypted` under `--emit-pools`).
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

1. **Base Verification Gate**: runs full base verification (1-step DRAT TV + explicit cross-check; honors `--auto-steps` / `--depth`). If base is not `VERIFIED`, exits immediately (`1` `VIOLATION`, `3` `VACUOUS`/`INCONCLUSIVE`, `4` `REJECTED`, `2` `SPEC ERROR`/`ERROR`/`DOMAIN MISMATCH`) without running mutations. Python DSFLs (e.g. `approval_flow`) fail with exit `2` (`meta --domain` currently supports declarative `.toml` DSFLs only).
2. **Pre-mutation Reachability Sanity Pass** (skip with `--no-reachability`): explicit BFS over Path B `BSemantics` checks every declared `state` (`DEAD STATE: <s> is unreachable`) and non-stutter `action`/`transition` (`DEAD ACTION: <label> can never fire`), catching localized contradictions (such as `assume state == s2 -> false`) that mask dead branches.
3. **Domain-Level Pre-Expansion Mutants** (over resolved/included `.dsl` lines so `pool`/`queue`/`bag` actions mutate as one logical unit with `file:line` labels):
   - Guard weakening (`when` drop + individual top-level `and` conjunct drops on `transition` and clause/arrow `action`).
   - Constraint / fairness removal (`deny`, `assume`, `rule`, `fair`, `weak_fair`, `strong_fair`, and `kind = "assume"` macros).
   - Extracted / included config degradation: flips `assume`/`rule`/`init` boolean config flags (`has_*`, `svc_*`, `cfg_*`, `default_deny_*`, security flags, or included config booleans) and decrements `cfg_*_replicas` / `cfg_*_count` / `cfg_*_min_available` (`K -> K - 1`, or increments `cfg_*_max_unavailable`).
4. **Statuses, `--strict`, and `# meta:allow-redundant`**:
   - `CAUGHT` (`VIOLATION`), `SURVIVED` (`VERIFIED`), `REDUNDANT (allowed)` (`SURVIVED` annotated with `# meta:allow-redundant` on the preceding comment line, since `.dsl` directives do not allow trailing `#` comments), `VACUOUS` (never counted as `CAUGHT`), and `INCONCLUSIVE` (escalated via `--depth` / `--auto-steps` in `induction` / `ltl_complete`).
   - Mutants run in parallel (`--jobs N`) using `runner.verify_spec` + explicit cross-check (`--verify-mutants-tv` additionally enforces 1-step DRAT TV on every mutant).
   - **Exit codes**: in default advisory mode, prints `WARN` for `DEAD STATE`/`DEAD ACTION`/`SURVIVED`/`VACUOUS`/`INCONCLUSIVE` and exits `0` when base is `VERIFIED` and at least one mutant ran (`1` if no mutants were generated). Under `--strict`, exits `1` on any `DEAD STATE`/`DEAD ACTION`, any un-annotated `SURVIVED`, or any `VACUOUS`/`INCONCLUSIVE`. (By contrast, non-`--domain` `xiryu meta <spec.xry>` remains unchanged and exits `1` on any `WARN`/`UNDECIDED`.)

---

## Guarantees & Assurance Levels (incl. LTL Deadlock / `stutter` Warning)

> **Important (LTL Deadlock & `stutter`):** Consistent with `.xry`, finite runs that deadlock (no enabled transition/action) are **never** LTL counterexamples. Both `workflow` and `state_machine` default to `stutter = false`: if a workflow can halt in an undesired state without looping forever, `mode ltl_complete` can report `INFINITE-STEP VERIFIED` on liveness properties because halted runs are excluded. When stuck states must violate liveness, set `stutter = true` in `[features]` or add explicit self-loops.

> **Role-only `deny`:** Without `user` declarations, transitions take a single role in `by <role>`, and `deny <role> <transition>` disables that transition. Multiple roles in `by r1, r2` require at least one `user` declaration (where `deny` enforces deny-overrides per eligible user).

Every verified declarative spec prints `[xiryu] Assurance:`:
- **`declarative+tv+explore`**: Path A (`.xry` → CaDiCaL → `xiryu-kernel` DRAT) and Path B (`BSemantics`) passed kernel-certified 1-step DRAT TV **and** agreed with the explicit-state explorer (`explore` / `explore_induction` / fair-SCC `explore_ltl`); counterexamples (`VIOLATION`) are replayed step-by-step against Path B (`replay_trace` / `replay_lasso`) and displayed in domain terms.
- **`declarative+tv`** (Result line suffixed `(TV-only; explicit search skipped)`): 1-step DRAT TV passed and `xiryu-kernel` certified the `.xry`, while the explicit-state explorer exceeded its state/time budget (`--require-reference` converts this to `INCONCLUSIVE`, exit 3) or bounded `fair_run` vacuity differed from unbounded fair cycles.
- **`none`** (`INCONCLUSIVE`, exit 3): explicit search over budget under `--require-reference`, k-induction CTI / incomplete LTL bound, or bounded `mode ltl` where `NO LASSO WITHIN N STEPS` held within `steps` while `explore_ltl` found an infinite fair counterexample beyond `steps` (increase `steps` or switch to `mode ltl_complete`).
- **Residual risk (shared frontend & desugaring):** Path A (`emit_xry`) and Path B (`build_semantics`) share the same frontend (`parse_declarative_spec`) and AST desugaring — including `user` expansion, `deny`, `inc`/`dec` saturation guards, `[properties.*]` macro expansion, per-user fairness expansion, and `defaults` — and `explore` / `explore_induction` / `explore_ltl` evaluate Path B's `BSemantics`. Thus 1-step TV and `explore` verify backend lowering equivalence, NOT frontend/desugaring or custom macro correctness; mitigate those with thorough `VERIFIED` + `VIOLATION` `[[examples]]` and `domain check`. Note also `--reference-memory` and `--no-cache` are ignored for in-process declarative execution.
