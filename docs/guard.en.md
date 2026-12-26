# `xiryu guard`: one-command policy checks for CI (Issue #25)

`xiryu guard <pack> [target ...]` runs **extract -> default policy -> check** in one command. It finds the
input files under the targets (default `.`), lowers each unit with one of the two bundled extractors, adds
the pack's policy checks, and verifies every check with DRAT-certified BMC (config packs: the same pipeline
as `check --domain config_policy`; SQL packs: `sql_extract` + two isolated Rust `sql_migration` lowering
paths (Path A `.xry` ≡ Path B `BSemantics`) + 1-step DRAT TV + DRAT-certified BMC). Explicit-state BFS
cross-checking (`reference.py:evaluate()`) and the acceptance gate are not run by native `guard`; run
`xiryu domain check sql_migration` or `xiryu check --domain sql_migration` for those. It prints one line per finding with the cause and a one-line next action,
a summary, a `[xiryu] Scope:` line and `[guard] Result: PASS|FAIL|ERROR|INCONCLUSIVE|REJECTED`.

```console
$ xiryu guard compose examples/guard/compose_unsafe
[guard] Pack: compose (builtin:compose; extractor config_policy, format compose, unit file; 2 check(s): compose.no-public-port, compose.healthcheck)
[guard] FAIL examples/guard/compose_unsafe/compose.yml: compose.no-public-port: A port is published on all host interfaces (or a service uses network_mode: host)
[guard]   hint: bind it to loopback ("127.0.0.1:8080:8080"), or use expose: for traffic between services
[guard] FAIL examples/guard/compose_unsafe/compose.yml: compose.healthcheck [svc_api_healthcheck]: A service has no healthcheck
[guard]   hint: add healthcheck: (test, interval, retries) to the service so depends_on/restart can see failures
[guard] Summary: 1 unit(s) selected, 1 checked; 0 file(s) excluded, 0 skipped; results: 1 VERIFIED, 2 VIOLATION
[xiryu] Scope: guard pack compose (2 check(s)), per unit, each check bounded at steps 0 (bmc) on the facts the config_policy extractor read: 1 of 1 selected unit(s) with a verdict on every applicable check; no verdict: 0 unit(s); not applicable: 0 unit(s); skipped: 0 selected file(s) not read (ERROR); excluded: 0 file(s); waived: 0 violation(s) (those checks do not hold); unmodeled: properties not in the pack's checks, fields the extractor does not read (docs/guard.en.md), interactions between units (each unit is checked on its own), files not selected, excluded or skipped, the deployed system itself; not a proof that the files match what runs
[guard] Result: FAIL
```

The Scope line and `--json` are described in [Agent output](#agent-output-scope-line-and---json) below.

The native binary runs built-in and custom `config_policy` packs **and** `sql_migration` packs (`postgres`,
`mysql` and custom packs using `extractor = "sql_migration"`) directly with no Python required. Every SQL
check runs `sql_extract` plus two isolated Rust `sql_migration` lowering paths (Path A `.sqlm` -> `.xry`,
Path B independent char-by-char parser -> `BSemantics`), 1-step DRAT translation validation, and
DRAT-certified BMC via `xiryu-kernel` + `cadical`. The Python DSFL (`domains/sql_migration/`) and
`check --domain sql_migration` remain available as the reference implementation and acceptance gate.

## Built-in packs

| Pack | Extractor / format | Unit | Checks |
| :--- | :--- | :--- | :--- |
| `k8s` | `config_policy` / Kubernetes YAML | directory (all manifests of one directory, like `kubectl apply -f DIR`) | `k8s.no-nodeport`, `k8s.default-deny-ingress` (only if the unit has workloads), `k8s.pdb` (per Deployment/StatefulSet), `k8s.rolling-update-pdb` (per Deployment/StatefulSet), `k8s.pdb-allows-disruption` (per Deployment/StatefulSet with a matching PDB), `k8s.ingress-service-backend` (per Ingress with a service backend), `k8s.exposed-netpol-allow` (per Ingress/LB/NodePort-exposed workload in a default-deny namespace) |
| `k8s_rbac` | `config_policy` / Kubernetes RBAC YAML | directory (all manifests of one directory) | `k8s-rbac.no-escalation-to-admin` (per subject `subj_*_no_admin_escalation`), `k8s-rbac.no-wildcard-privilege`, `k8s-rbac.no-secret-read-escalation`, `k8s-rbac.no-unrestricted-impersonate` |
| `compose` | `config_policy` / Docker Compose | file | `compose.no-public-port`, `compose.healthcheck` (per service) |
| `openapi` | `config_policy` / OpenAPI 3.x YAML/JSON | file | `openapi.require-auth` (per endpoint `ep_*_auth`), `openapi.no-unauth-admin`, `openapi.no-http-server`, `openapi.no-query-apikey` |
| `aws_iam` | `config_policy` / `xiryu-aws-iam/v1` YAML/JSON or Terraform plan JSON (`aws_iam_*`) | file | `aws-iam.no-escalation-to-admin` (per principal `iam_*_no_admin_escalation`), `aws-iam.no-wildcard-admin`, `aws-iam.no-unbounded-passrole`, `aws-iam.no-public-trust` |
| `terraform` | `config_policy` / `terraform show -json` plan | file | `tf.no-public-db`, `tf.no-broad-public-db`, `tf.db-not-publicly-accessible`, `tf.encrypted-storage` |
| `postgres`, `mysql` | `sql_migration` | directory of `*.sql` (sorted) + optional `releases.toml` | `sql.zero-downtime-lock`, `sql.read-write-safety`, `sql.backfill-safety`, `sql.fk-integrity`, `sql.soft-delete-integrity` |

The packs are the files in `xiryu-forge/guard_packs/`. Their defaults are a starting point, not a
standard: `--checks ID1,ID2` runs a subset, and a custom pack (below) can define other checks.
Fact names and what each extractor reads: [declarative-dsfl.en.md](declarative-dsfl.en.md) (`domain extract`)
and `domains/sql_migration/spec.md` (`domain sql-extract`).

- `k8s` ignores the 20 passive kinds the extractor allows to ignore (ConfigMap, Secret, RBAC, storage,
  monitoring, ...). Other unmodeled workload/auxiliary kinds (`DaemonSet`, `Job`, `CronJob`, `Pod`,
  `HorizontalPodAutoscaler`, CRDs such as Argo `Application` or Istio `Gateway`, etc.) are skipped cleanly
  via `skip_unmodeled_kinds = true` so mixed directories do not fail extraction, **while always explicitly
  reporting every skipped kind and count** in `[guard] NOTE`, `[xiryu] Scope:`, and `unmodeled` (they are
  never treated as checked or `PASS`; a run with only unmodeled kinds still exits 2 with `nothing was
  checked`). Casing spoofs of modeled kinds (e.g. `deployment`) and custom packs with default
  `skip_unmodeled_kinds = false` still fail closed (exit 2), as does `domain extract k8s`. Files under a
  directory that contains `Chart.yaml` are not read (Helm templates are not manifests); each such selected
  file is an `ERROR` (exit 2) until you exclude the chart explicitly (`--exclude 'charts/**'`) or render
  it and pipe it in. `kustomization.yaml`, `skaffold.yaml`, `.github/`, `.vscode/` are excluded; JSON
  manifests need `--include '**/*.json'`.
  Multi-resource interaction checks combine manifests within the same directory unit:
  - `k8s.rolling-update-pdb`: checks that `replicas - maxUnavailable` stays `>= 1` (catches `Recreate` and
    `replicas: 1` with `maxUnavailable: 1`) and `>=` the matching PDB's effective minimum available pods.
  - `k8s.pdb-allows-disruption`: checks that each PDB selecting a workload allows at least 1 voluntary
    disruption (`minAvailable < replicas` or `maxUnavailable >= 1`), preventing node-drain deadlocks.
  - `k8s.ingress-service-backend`: checks that every Ingress backend Service exists in the same namespace
    and exposes the referenced port number or name (unless `ExternalName`).
  - `k8s.exposed-netpol-allow`: checks that any workload exposed by an Ingress backend Service or a
    `LoadBalancer`/`NodePort`/`externalIPs` Service in a default-deny ingress namespace is selected by at
    least one NetworkPolicy with non-empty `ingress` rules.
  Runnable fixtures: `examples/guard/k8s_safe` (`PASS`, exit 0) and `examples/guard/k8s_unsafe` (`FAIL`,
  exit 1).
- `k8s_rbac` analyzes multi-hop Kubernetes RBAC privilege escalation across `ServiceAccount`, `Role`,
  `ClusterRole`, `RoleBinding`, `ClusterRoleBinding`, and `*List` wrappers within each directory unit
  (impersonation, `bind`/`escalate` and binding mutations, namespace-isolated `pods` creation,
  `serviceaccounts/token` minting, wildcard `*/*/*`, and transitive `secrets` read). Shortest BFS hop
  counts (`int subj_<id>_min_hops_to_admin 0..8`, `8` = unreachable) and `# escalation_path[<id>]:`
  comments are emitted. Non-RBAC kinds are skipped with explicit `unmodeled` disclosure (`skip_unmodeled_kinds = true`);
  `domain extract k8s_rbac` remains fail-closed on non-RBAC kinds. Dynamic `ClusterRole.aggregationRule`,
  mismatched `apiVersion`, malformed bindings, and identifier collisions fail closed (exit `2`).
  Runnable fixtures: `examples/guard/k8s_rbac_safe/` and `examples/guard/k8s_rbac_unsafe/`.
- `aws_iam` evaluates single-account AWS IAM composite precedence (`!ExplicitDeny && (IdentityAllow || ResourceAllow) && SCP && PermissionBoundary`)
  and multi-hop escalation (`sts:AssumeRole` gated by target `trust_policy`, `iam:PassRole` + compute
  launch, and IAM policy mutations) on both `xiryu-aws-iam/v1` YAML/JSON policy graphs and Terraform plan
  JSON (`aws_iam_*` and `aws_organizations_policy`). Fails closed (exit `2`) on `Condition` clauses,
  `${...}` policy variables, `NotAction`/`NotResource`/`NotPrincipal`, unknown `Effect`, unresolved
  references, and identifier collisions. Cross-account resource policies and session policies are
  unmodeled. Runnable fixtures: `examples/guard/aws_iam_safe/` and `examples/guard/aws_iam_unsafe/`.
- `openapi` reads OpenAPI `3.0.*` / `3.1.*` YAML and JSON files matching `**/openapi*.{yaml,yml,json}` and
  checks strict `security` inheritance, `security: []`, empty `{}` OR-branch bypasses,
  `x-amazon-apigateway-auth: { type: "NONE" }`, admin/internal endpoints (`admin`, `internal`, `debug`,
  `metrics` path segments, `admin`/`internal` tags, `x-internal: true`, `x-visibility: "internal"`),
  non-loopback `http://` server URLs, and `apiKey` schemes with `in: query`. Only local `#/...` `$ref`
  pointers are resolved (no network/file I/O); Swagger 2.0, external `$ref`, missing/cyclic local `$ref`,
  unknown `securitySchemes`, duplicate keys, and identifier collisions fail closed (exit `2`). Intentional
  public routes (e.g., `/health`) can be waived via `xiryu-guard-waivers/v1`. Runtime auth middleware, JWT
  signature/expiry validation, and gateway plugin implementations are unmodeled. Runnable fixtures:
  `examples/api/openapi_security/`.
- `terraform` reads **plan JSON only, not HCL** (`.tf`). Produce the plan in CI and pipe it:
  `terraform plan -out plan.out && terraform show -json plan.out | xiryu guard --from-stdin terraform`.
  A plan file written as UTF-16 with a byte order mark (PowerShell `>`) is read. A plan with only data
  sources / outputs has nothing to check (not applicable).
- `postgres` / `mysql` include `**/migrations/**/*.sql`, `**/migration/**/*.sql`, `**/migrate/**/*.sql` and
  exclude `**/*.down.sql`; use `--include` for other layouts.

## SQL migrations: known limits

The `sql_migration` model is a bounded model of one rollout, not a reader of whole migration histories:

- at most 4 tables (`MAX_TABLES`), 6 columns per table, 12 migration statements per unit
  (`MAX_RAW_MIG_STMTS`), 4 releases;
- a table must be declared in the unit (a `CREATE TABLE` earlier in the unit, which is read as the
  *existing* baseline schema, or `tables` in `releases.toml`); a migration that alters a table created in an
  earlier file of another unit fails with `reference to undeclared table`;
- statements outside the supported subset (`INSERT`, `DROP TABLE`, `CREATE TYPE` / `ALTER TYPE`, views,
  `DO $$` blocks, `IF NOT EXISTS` re-adds, ...) are refused.

Each of these makes the unit an `ERROR` (exit 2) with a one-line cause and next action (for example
`hint: declare the table in the releases manifest (tables) ...` or `hint: the sql_migration model is
bounded: limit the unit to the migrations of this change with --include ...`). `--changed-files` does not
help here: it selects whole directory units, it does not shrink them; `--include` (or a directory of its
own) does, because a directory unit holds only the selected files of that directory. On real repositories most
migration directories end up here (see [guard-corpus.md](guard-corpus.md)); the practical use today is a
per-change unit: the migrations of one pull request plus a `releases.toml` that declares the touched tables
and the releases that run during the rollout (as in `examples/db/sql_pr_safe/`).

Known false positive: a `CREATE INDEX` without `CONCURRENTLY` on a table created by a `CREATE TABLE` in the
same unit is reported by `sql.zero-downtime-lock`, because `CREATE TABLE` in the input is read as the
existing baseline schema (a live table), not as a new empty table.

## Security: a pack is data

A pack (built-in name or `.toml` file, schema `xiryu-guard-pack/v1`) cannot make xiryu run anything:

- `extractor` is one of two literal names, `config_policy` or `sql_migration`; there is no key for a
  command, script, module, domain directory or policy file, and **unknown keys anywhere fail the run**
  (exit 2) before any input is read;
- every string is validated against a closed grammar; a check expression is one line of identifiers,
  numbers and operators (no newline, `#`, quotes, backslash), so it cannot add statements to the generated
  spec, and the `when` clause of the policy macros is refused (it would make a check vacuous); the only path-like value is `releases`, a bare `*.toml` / `*.json` file name looked up next to the
  migrations and parsed as data;
- a bare pack name is resolved among the built-in packs only, never in the working directory (a path must
  contain `/` or end with `.toml`);
- `ignore_kinds` accepts only the passive Kubernetes kinds the extractor allows;
- guard starts no process itself; the verification pipeline starts only the solver, the kernels and the
  bundled extractor binary, with arguments that never contain pack text (`tests/test_guard.py` checks this
  with a Python subprocess audit hook for `delegate.py`; native Rust `guard` is tested separately for
  zero-Python execution in `tests/test_sql_guard_native.py`);
- symbolic links are not followed; a selected file that is a symbolic link (or lies under a Helm chart) is
  reported as `ERROR ... skipped: not checked` (exit 2), never silently left out.

**External extractors** (Helm, Kustomize, `terraform show`, your own) run only on your side of a pipe:
`helm template . | xiryu guard --from-stdin k8s --stdin-name charts/app` . The responsibility for running
them stays with the caller.

### Custom pack

```toml
schema = "xiryu-guard-pack/v1"

[pack]
name = "compose-db-exposure"        # [a-z0-9_-]
description = "..."
extractor = "config_policy"         # or "sql_migration"
format = "compose"                  # config_policy: auto | aws_iam | compose | k8s | k8s_rbac | openapi | terraform
unit = "file"                       # file | directory
# config_policy only: ignore_kinds = [...], max_replicas = 4, skip_unmodeled_kinds = false
# sql_migration only: dialect = "postgres" | "mysql", releases = "releases.toml", allow_rollback, horizon

[target]
include = ["**/compose.yml"]        # `**/` any directories, `*` / `?` within one path segment
exclude = []

[[check]]
id = "db.not-public"
property = "forbid_flag"            # a config_policy property, or an sql_migration policy name
each = "svc_*_public"               # optional: one check per extracted fact matching the pattern ({var})
expr = "{var}"                      # config_policy only
requires_any = "cfg_*_replicas"     # optional: not applicable unless some fact matches
message = "A service is published on all host interfaces"
hint = "bind the port to 127.0.0.1 or use expose:"
locate = "ports:"                   # optional: first line containing this text is the SARIF location
```

config_policy properties: `forbid_flag`, `forbid_public_db`, `forbid_broad_public_db`, `forbid_external_db`
(forbid the expression), `require_auth`, `require_encryption`, `require_healthy` (require it),
`no_single_point_of_failure` (replicas `<= 1` is a violation). Each check becomes the spec
`mode bmc / steps 0 / <extracted facts> / <property> <expr>`. A check whose expression names a fact the
extractor did not emit is a `SPEC ERROR` (exit 2), not a pass. Example: `examples/guard/custom_pack.toml`.

## Narrowing the input

- `targets`: files or directories; directories are walked (sorted, `.git` skipped) and filtered by the pack's
  `include` / `exclude`. A file named explicitly is always *selected* (the globs do not filter it), but it is
  only *checked* if the extractor reads it: a file whose format cannot be detected, or whose format is not the
  pack's `format`, is not applicable (with a `unit = "file"` pack `-v` lists it as an `n/a` unit; with a
  `unit = "directory"` pack `-v` lists only the unit's checks that did not apply, and the file appears in the unit's
  `files_not_applicable` in `--json`), and a run in which nothing is checked is an `ERROR`.
  A directory (or entry) that cannot be read is an `ERROR ... skipped: not checked` (exit 2) until it is made
  readable or excluded explicitly; it is never silently left out.
- `--include GLOB` (repeatable) replaces the pack's include globs; `--exclude GLOB` adds exclusions. Globs
  match paths relative to the working directory: a `**` path segment matches any number of directories,
  `*` and `?` stay within one segment (`**` inside a segment is refused). Matching takes time linear in the
  pattern times the path (no backtracking regular expression).
- `--changed-files FILE`: only units touched by a path listed in FILE (one per line, relative to the
  working directory). A file unit is selected when it is listed; a directory unit when any listed path is in
  its directory, including a deleted manifest and a changed `releases.toml` (both change the verdict of the
  files that remain); it is then checked whole. A listed waivers file (`--waivers`) or pack file (a custom
  `.toml`, or a built-in pack file) changes the check conditions of every unit, so every selected unit is
  re-checked (`[guard] Changed: ...`). Other conditions (the guard arguments in your workflow, the xiryu
  version) are not seen: run without `--changed-files` when you change them. Write the list with
  `git diff -z --name-only BASE HEAD | tr '\0' '\n' > changed.txt` (all change kinds, no quoting): a line
  starting with `"` (a name quoted by git) is refused. guard itself never runs `git`.
- `--from-stdin` (with `--stdin-name NAME` for reports, `--releases PATH` for SQL): one unit from stdin.

A run in which nothing is selected, or every selected unit is not applicable, is an `ERROR` (exit 2): it
verified nothing. With `--changed-files` it is a pass (`[guard] Nothing to check` when no unit changed).

## Waivers

```toml
schema = "xiryu-guard-waivers/v1"

[[waiver]]
target = "deploy/legacy/*"          # glob over the reported unit path (file, or directory for directory units)
check = "k8s.no-nodeport"           # a check id, or "*"
reason = "Edge proxy until OPS-142"  # required
expires = 2027-03-31                # optional (UTC date); from the next day the waiver has expired
pack = "k8s"                        # optional: only for this pack
```

`--waivers FILE` applies them. Rules:

- only a `VIOLATION` can be waived. `ERROR`, `SPEC ERROR`, `DOMAIN MISMATCH`, `INCONCLUSIVE`, `VACUOUS`,
  `REJECTED` cannot (exclude the input explicitly instead);
- a waiver without `target`, `check` or `reason`, with an unknown key or a malformed date, fails the run
  (exit 2);
- an **expired waiver fails the run** (`WAIVER EXPIRED`, exit 1), whether or not it still matches anything;
  the finding it covered is reported unwaived;
- the summary always counts applied, expired and unused waivers. `--strict` prints every waived finding with
  its reason and expiry and every unused waiver, and writes the audit log: JSON Lines
  (`xiryu-guard-audit/v1`, events `applied`, `expired`, `expired_not_applied`, `unused`) to
  `--audit-log PATH` (appended), or to stderr as `[guard] AUDIT {...}` lines without it.

## Exit codes

The maximum over every (unit, check) result, as for `check` with several specs:

| Exit | Result | When |
| :--- | :--- | :--- |
| 0 | `PASS` | every applicable check `VERIFIED`, or `VIOLATION` covered by a valid waiver |
| 1 | `FAIL` | a `VIOLATION` without a valid waiver, or an expired waiver (`WAIVER EXPIRED`) |
| 2 | `ERROR` | extraction error, `SPEC ERROR`, `ERROR`, `DOMAIN MISMATCH`, a selected file that was not read (Helm chart, symbolic link, unreadable directory), invalid pack / waiver file / arguments, nothing checked |
| 3 | `INCONCLUSIVE` | some check `INCONCLUSIVE` / `VACUOUS` |
| 4 | `REJECTED` | some check `REJECTED` |

## SARIF 2.1.0

`--sarif PATH` writes one run (`tool.driver.name = xiryu-guard`) with one rule per pack check, plus
`xiryu-guard/no-verdict` (errors) and `xiryu-guard/waiver-expired`. Every result other than `VERIFIED` and
`NOT_APPLICABLE` is a SARIF result with `level: error` (a check that does not apply is not a problem to
annotate; `-v` lists those, and a run in which nothing applied still exits 2 with
`executionSuccessful: false`), a location relative to `%SRCROOT%` (the working directory) and the line of the check's
`locate` text (line 1 otherwise; directory units point at a file of the directory); waived findings carry
`suppressions: [{kind: external, status: accepted, justification: <reason>}]`. `invocations[0]` records the
exit code and `executionSuccessful` (false for exit 2+). A SARIF file is also written when the pack or the
waivers file is invalid. Locations are approximate: the extractors do not keep source positions.

## GitHub Action

```yaml
permissions:
  contents: read
  security-events: write          # for the SARIF upload
steps:
  - uses: actions/checkout@v4
    with:
      fetch-depth: 0              # for changed-only
  - uses: actions/setup-python@v5
    with:
      python-version: "3.12"
  - uses: CAPHTECH/xiryu@b0d275c12ede56615a5bc20656fc26270f3d38c9   # v0.3.5
    with:
      version: v0.3.5             # pinned xiryu release (required)
      pack: k8s
      targets: deploy
      waivers: .xiryu/waivers.toml
      strict: "true"
      changed-only: "true"
```

Always pin the action to a full commit SHA (`uses: CAPHTECH/xiryu@<sha> # v1.x.y`), not a moving tag: the action
installs and runs code in your workflow. `@v1` is meant to stay compatible within major version 1 (inputs,
outputs, exit codes), but a SHA pin is what makes the run reproducible. `version` must be an exact release
tag (`vMAJOR.MINOR.PATCH`); the action copies `install.sh` out of its own checkout and runs
`install.sh --prebuilt --ref <version>`, which installs the SHA-256-verified single release archive of that
tag (for v0.8.1 and earlier it also clones the tag), then checks `xiryu --version`. Inputs: `pack`, `targets` (one per line),
`include` (optional globs, one per line; replaces the pack's default include globs, e.g. `**/*.sql` for SQL packs outside `migrations/`),
`exclude` (optional globs, one per line), `waivers`, `strict`, `audit-log`, `changed-only` (+ `base-ref`, default the pull request base SHA),
`sarif-file`, `upload-sarif` (default `true`; skipped for pull requests from forks, which cannot write
security events), `xiryu-path` (use an existing binary instead of installing). Outputs: `exit-code`,
`sarif-file`. The upload step uses `github/codeql-action/upload-sarif` pinned to a commit SHA; the last step
fails the job with guard's exit code, after the SARIF upload. When `GITHUB_STEP_SUMMARY` is set, the action
also appends a fenced Markdown summary block containing the verdict (including `PASS (with waivers)` when
active waivers apply), `[guard] Pack:` / `Summary:` / `Result:`, `[xiryu] Scope:`, and up to 20
`[guard] FAIL` / `hint:` / `WAIVER EXPIRED` lines (with a truncation note when more exist). Inputs reach the shell only through
environment variables. Use a Linux runner or a macOS runner with Apple Silicon. Older releases that delegate SQL packs (before Issue #375 Phase 2) or all packs require Python 3.11+ on `PATH`.

What is tested: `tests/test_guard_action.py` runs the action's steps with a local binary (outputs, SARIF,
changed-only against a real git history, input validation, no shell evaluation of inputs) and checks
`action.yml` statically; `.github/workflows/guard-action.yml` runs the action with `uses: ./` and a local
build. [Separate runs with the published v0.3.3, v0.3.4 and v0.3.5 releases](guard-corpus.md#public-release-action-check-78)
tested installation through `version:`, the three Compose outcomes and local SARIF files with uploads disabled.

## Agent output: Scope line and `--json`

guard follows the agent output contract of `check` ([agent-output.en.md](agent-output.en.md), Issue #36). It
prints no witness (each finding is one cause line and one `hint:` line), so there is no diff form and no
`--full-trace`.

**Scope line.** Every run that produced a report prints one `[xiryu] Scope: <scope>; unmodeled: <unmodeled>`
line before `[guard] Result:`. Errors before a report (invalid pack, waivers file or arguments, a missing
target, nothing selected) print none. The scope states:

- what a verdict covers: the pack and the number of checks (`--checks: N of M` for a subset), `per unit`, and the
  bound: `bounded at steps 0 (bmc)` on the facts the `config_policy` extractor read, or the bounded
  `sql_migration` model of the unit's migrations;
- `V of N selected unit(s) with a verdict on every applicable check`: a unit has a verdict when each check
  that applies to it is `VERIFIED`, `VIOLATION` or `WAIVED`; any other result (ERROR, SPEC ERROR, DOMAIN
  MISMATCH, INCONCLUSIVE, VACUOUS, REJECTED) means no verdict for the unit, and so does a skipped file in a
  directory unit's directory (the checks of a directory unit combine its files, e.g. a PodDisruptionBudget or a
  NetworkPolicy in another file, so a file that was not read can change the unit's verdict);
- every unit or file that is not covered: `no verdict: E unit(s) (N <STATUS> result(s), ..., K unit(s) with a
  skipped file)` (units are counted once; the parenthesis counts results and the units with a skipped file),
  `not applicable: A unit(s)` plus, for the other units, `F file(s) not read in other units` (a file of a
  directory unit whose format is not detected or is not the pack's) and not-applicable check results,
  `skipped: S selected file(s) not read (ERROR)`, `excluded: X file(s)`. A skipped file of a directory unit is
  also listed in its unit's JSON `files_skipped`;
- `waived: W violation(s) (those checks do not hold)`;
- `unmodeled resources skipped (not checked): K resource(s) (<Kind>: <count>, ...)` when a `k8s` pack with
  `skip_unmodeled_kinds = true` skips unmodeled Kubernetes kinds (also prepended to `unmodeled` and emitted
  as `[guard] NOTE <unit>: ...` / JSON `notes`);
- `selection: only units touched by --changed-files`, `selection: every selected unit (--changed-files lists a
  file that changes the check conditions)` or `selection: one unit read from stdin` when that applies.

The scope starts with `not a proof (no unit has a verdict)` when `V` is 0, for example when nothing was selected
under `--changed-files` (which still exits 0) or every unit was not applicable (exit 2). `unmodeled` names
properties outside the pack's checks, fields the extractor does not read, interactions between units, files not
selected, excluded or skipped, and the deployed system.

**`--json` (schema `xiryu-guard/v1`).** `--json` prints one compact JSON line and nothing else on stdout (the
human report is not printed; `--strict` audit lines go to stderr).
`--json-out PATH` writes the same line to PATH and keeps the human report (`--json-out -` is `--json`). A PATH
of `--json-out`, `--sarif` or `--audit-log` that leads to a file the run reads, also one found in a target
directory, is refused (exit 2) and the file stays as it is. An earlier guard report there is replaced. Keys,
in this order:

- `schema`, `exit_code`, `result` (`PASS` / `FAIL` / `ERROR` / `INCONCLUSIVE` / `REJECTED`, as the
  `[guard] Result:` line);
- `pack`: `name`, `source`, `extractor`, `format` (config_policy) or `dialect` (sql_migration), `unit`, `checks`
  (the ids that ran);
- `scope`, `unmodeled`: the two halves of the Scope line;
- `summary`: `units_selected`, `units_with_verdict`, `units_without_verdict`, `units_not_applicable`,
  `files_skipped`, `files_excluded`, `nothing_checked`, `results` (count per status);
- `waivers`: null without `--waivers`, otherwise `file`, `total`, `applied`, `expired`, `unused`;
- `notes`: e.g. the `Changed: ...` note of `--changed-files`;
- `units`: one entry per selected unit with exactly
  `unit, files, files_not_applicable, files_skipped, outcome, exit_code` (`files`: the selected files of the
  unit that were read or offered to the extractor; `files_not_applicable`: those the extractor did not read;
  `files_skipped`: skipped entries in a directory unit's directory, which make it `no_verdict` with
  `exit_code` 2; `outcome` `verdict`, `no_verdict` or `not_applicable`);
- `skipped`: `{path, reason}` for every selected file that was not read;
- `results`: every (unit, check) result, `VERIFIED` and `NOT_APPLICABLE` included, with exactly
  `unit, check, entity, status, exit_code, message, hint, location, waiver, expired_waiver`;
- `error`: null.

Within `/v1` keys are only added. A unit or file that cannot be read or checked is a result in the JSON. A run
that fails before it has a report (invalid pack, waivers file or arguments, a missing target, nothing selected)
exits 2 with one stderr line and nothing on stdout, also with `--json`, as `check --json` does for an unknown
domain (unlike an unreadable `check` spec, which is a record in the `check` JSON). `--json-out PATH` then gets
an error document (`result` `ERROR`, `scope` `not a proof (no verdict)`, `error` set, empty lists), also when
argparse refuses the command line (`error` starts with `invalid arguments:`) and when the run is aborted by an
unexpected exception, so a file from an earlier run is not left in place. PATH is written with an error document
before anything is checked, so an unwritable PATH fails the run (exit 2) before a `[guard] Result:` line is
printed; only a write that fails after that (e.g. a full disk) can follow a printed result. `--sarif`, the
verdicts and the exit codes are the same with or without `--json`.
`message` of a non-violation result may contain timings (`kernel-checked in 0.02s`).

## What a PASS means

`PASS` means: for every selected unit, the facts the bundled extractor read from the files satisfy every
applicable check of the pack (each verified with kernel-checked certificates, as for `check --domain`), or
the violation was explicitly waived. It does not mean that the files match the deployed system, that fields
the extractor does not read are safe (container `securityContext`, images, RBAC, ...), or that skipped,
excluded or not-applicable files were checked. The Scope line and the JSON `summary` / `units` state, for the
run at hand, how many units this covers and which were not checked.
