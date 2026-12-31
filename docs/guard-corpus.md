# `xiryu guard` on real repositories (Issue #25, pre-release quality gate)

For the native Rust rerun of these revisions, see [the input compatibility study](../research/native-guard/README.md). The tables below retain the historical Python measurements.

Run on 2026-12-11 against 14 public repositories (shallow clones, some sparse). The repositories were treated
as untrusted data: nothing from them was executed; xiryu only read their files (`python3 -I xiryu-forge/delegate.py guard
<pack> . --sarif ...`, working directory = the clone). No third-party file is committed: every edge case below
is reproduced in `tests/test_guard.py` (`CorpusRegressionTest`) with a minimal synthesized input.

Counts are results of (unit, check) pairs: a unit is a file (`compose`, `terraform`) or a directory (`k8s`,
`postgres`, `mysql`). `VIOLATION` = the built-in pack's policy does not hold for the facts the extractor read;
`ERROR` = guard refused to decide (fail closed, exit 2) with a cause and a next-action hint.

## Repositories and results (final run)

| Repository @ commit (sparse paths) | Pack | Exit | Units sel./checked | VERIFIED | VIOLATION | ERROR (SPEC ERROR) | N/A | Time |
| :--- | :--- | :---: | :--- | ---: | ---: | ---: | ---: | ---: |
| [GoogleCloudPlatform/microservices-demo](https://github.com/GoogleCloudPlatform/microservices-demo) @ `cd7185dbb081` | k8s | 2 | 11 / 9 (15 files under a Helm chart, 39 excluded: kustomization/skaffold/.github) | 6 | 32 | 18 (15 not-read Helm files) | 4 | 1.3 s |
| same | compose | 2 | 0 (no Compose file: "no input matched") | | | | | 0.2 s |
| [kubernetes/examples](https://github.com/kubernetes/examples) @ `22934a040acb` | k8s | 2 | 72 / 64 | 10 | 30 | 53 | 8 | 1.4 s |
| same | compose | 2 | 0 (no input matched) | | | | | 0.1 s |
| [argoproj/argocd-example-apps](https://github.com/argoproj/argocd-example-apps) @ `8088f4c0d970` | k8s | 2 | 9 / 7 (17 files under Helm charts) | 3 | 19 | 21 (17 not-read Helm files) | 2 | 0.9 s |
| [dockersamples/example-voting-app](https://github.com/dockersamples/example-voting-app) @ `63e9150ca17a` | k8s | 1 | 3 / 1 | 0 | 7 | 0 | 2 | 0.3 s |
| same | compose | 1 | 3 / 3 | 5 | 15 | 0 | 0 | 0.7 s |
| [istio/istio](https://github.com/istio/istio) @ `30f7c2c160c0` (`samples/`) | k8s | 2 | 36 / 36 (5 files under a Helm chart) | 10 | 25 | 31 (5 not-read Helm files) | 0 | 1.3 s |
| [docker/awesome-compose](https://github.com/docker/awesome-compose) @ `2fee7d3e736c` | compose | 1 | 39 / 39 | 9 | 111 | 0 | 0 | 3.4 s |
| same | k8s | 2 | 51 / 0 (all not applicable: "nothing was checked") | | | | 51 | 0.2 s |
| [bridgecrewio/checkov](https://github.com/bridgecrewio/checkov) @ `375ed1dc5ea2` (`tests/terraform/`) | terraform | 2 | 113 / 52 | 28 | 0 | 45 | 61 | 1.2 s |
| [terraform-compliance/cli](https://github.com/terraform-compliance/cli) @ `8d274b730c94` (`tests/`) | terraform | 2 | 168 / 116 | 20 | 0 | 111 | 52 | 1.0 s |
| [mattermost/mattermost](https://github.com/mattermost/mattermost) @ `72d16c5efbbd` (`server/channels/db/migrations/`) | postgres | 2 | 1 / 1 (244 `*.down.sql` excluded) | 0 | 0 | 1 | 0 | 0.2 s |
| same (only PostgreSQL migrations exist) | mysql | 2 | 1 / 1 | 0 | 0 | 1 | 0 | 0.2 s |
| [sqlc-dev/sqlc](https://github.com/sqlc-dev/sqlc) @ `2f3020603c46` (`examples/`) | postgres, mysql | 2 | 0 (schema/query files are not in `migrations/` dirs: no input matched) | | | | | 0.2 s |
| [pressly/goose](https://github.com/pressly/goose) @ `c2c0d0c4c20a` (`testdata/`, `tests/`) | postgres | 2 | 2 / 2 | 0 | 0 | 2 | 0 | 0.2 s |
| [golang-migrate/migrate](https://github.com/golang-migrate/migrate) @ `a746b101346e` (`database/`) | postgres | 2 | 16 / 16 (55 down excluded) | 61 | 4 | 3 | 0 | 14.2 s |
| same | mysql | 2 | 16 / 16 | 46 | 4 | 3 (+15 SPEC ERROR) | 0 | 12.7 s |
| [calcom/cal.com](https://github.com/calcom/cal.com) @ `ae027bb70e69` (`packages/prisma/migrations/`) | postgres | 2 | 595 / 595 | 15 | 0 | 592 | 0 | 12.6 s |
| [documenso/documenso](https://github.com/documenso/documenso) @ `d95266f575cc` (`packages/prisma/migrations/`) | postgres | 2 | 173 / 173 | 0 | 0 | 173 | 0 | 0.5 s |

No run crashed (no traceback, every exit code in 0..2), and every `ERROR` line was followed by a `hint:` line.
A file under a Helm chart (a directory with `Chart.yaml`) is not read; since the independent review it counts as
`ERROR` (exit 2) until excluded explicitly, so those repositories show it in the ERROR column (their exit code
was 2 before as well). Times are from the final run; the other counts did not change between the last two runs.
SQL times include the `sql_migration` acceptance gate where its cache was not used (`-I` ignores
`PYTHONHASHSEED`, so the gate ran live).

## Spot checks of findings

- `k8s.no-nodeport` (3): `kubernetes/examples` `web/guestbook/frontend-service.yaml` and
  `_archived/selenium/selenium-hub-svc.yaml`, `example-voting-app` `k8s-specifications/` all contain
  `type: NodePort`: true positives.
- `compose.healthcheck`: in `awesome-compose/aspnet-mssql/compose.yaml` `db` has a `healthcheck:` (VERIFIED) and
  `web` has none (VIOLATION): correct per service. `compose.no-public-port`: no `awesome-compose` file binds
  to `127.0.0.1`; all publish on every interface: true per the policy.
- `sql.zero-downtime-lock` (4, golang-migrate cockroachdb/firebird/sqlserver/yugabytedb examples): migration
  `1285849751_add_index_on_user_emails.up.sql` runs `CREATE UNIQUE INDEX` without `CONCURRENTLY` on `users`,
  created by `1085649617_create_users_table.up.sql` in the same directory. The extractor reads that
  `CREATE TABLE` as the existing (live) table, so this is correct if the index migration is rolled out after
  the table holds data, and the false positive of known limit 2 if both run in one rollout. guard cannot tell
  which; a per-change unit (only the new migration + `releases.toml`) makes it unambiguous.
- `k8s.pdb` / `k8s.default-deny-ingress`: the sample apps declare no PodDisruptionBudget or default-deny
  NetworkPolicy next to the workloads: true per the policy, but see the composition false positive below.

## Edge cases found and fixed (regression tests with synthesized inputs)

| Seen in | Problem | Fix | Test |
| :--- | :--- | :--- | :--- |
| argocd-example-apps | a directory with only a ConfigMap made the run `ERROR` (extractor: "no modeled resources after ignoring kinds") | not applicable: nothing modeled | `test_passive_kinds_only_directory_is_not_applicable` |
| checkov | a plan with only data sources made the run `ERROR` ("no managed resources") | not applicable | `test_utf16_plan_and_plan_without_resources` |
| checkov | plan JSON written as UTF-16 with BOM (PowerShell) was "not UTF-8" | decode UTF-16 when a BOM is present | same |
| microservices-demo, istio, kubernetes/examples | a directory unit error did not say which file failed | the failing file is named in the message and the SARIF location | `test_directory_unit_error_names_the_file` |
| microservices-demo (`skaffold.yaml`, `kind: Config`), example-voting-app (`.vscode/launch.json`, JSON with comments) | tool configuration read as manifests -> `ERROR` | `k8s` pack excludes skaffold/kustomization/.vscode/.github and reads YAML only | `test_tool_config_files_are_not_manifests` |
| awesome-compose (`k8s` pack) | every unit not applicable -> `PASS` although nothing was verified | "nothing was checked" is `ERROR` (except with `--changed-files`) | `test_nothing_checked_is_not_a_pass` |
| golang-migrate | `*.down.sql` (`DROP TABLE`) and non-migration `*.sql` (sqlc queries) were extracted | SQL packs include `**/migrations/**` etc. and exclude `*.down.sql` | `test_sql_pack_defaults_to_migration_directories` |
| golang-migrate (`mysql` pack on PostgreSQL migrations) | a `SPEC ERROR` message showed a deleted temporary spec path | `<generated spec>` instead of the path; dialect-mismatch hint | `test_checker_refusal_names_no_temporary_path` |

Found by an independent code review of guard (not by the corpus), fixed with synthesized tests:

| Problem | Fix | Test |
| :--- | :--- | :--- |
| `--changed-files` / action `changed-only`: deleting a manifest (e.g. the default-deny NetworkPolicy) or changing only `releases.toml` selected no unit -> `PASS` | a directory unit is selected by any change in its directory; the action passes every change kind | `test_changed_files_deleted_manifest_reselects_its_directory`, `test_changed_only_sees_deletions_and_unusual_names` |
| names git quotes (`"`, `\`, control characters) never matched -> `PASS` | action uses `git diff -z`; guard refuses quoted lines | same, `test_changed_files_refuses_git_quoted_names_and_bad_stdin_name` |
| a selected file under a `Chart.yaml` directory or a symbolic link was only listed -> could `PASS` | each is `ERROR ... skipped: not checked` until excluded explicitly | `test_helm_charts_and_symlinks_are_skipped_visibly` |
| pack / waiver globs and fact patterns compiled to backtracking regexes (`**/` x 12 > 60 s) | linear wildcard matcher; `**` only as a whole segment | `GlobTest` |
| `expr = "x when false"` made a check vacuous (`VERIFIED`) | `when` refused in pack expressions | `expr when clause` in `test_malicious_packs_are_rejected_and_run_nothing` |

A second independent review (after the PR was opened) found more silent-`PASS` paths, fixed the same way:

| Problem | Fix | Test |
| :--- | :--- | :--- |
| `--changed-files` listing only the waivers file (e.g. a removed waiver) or the pack file selected no unit -> `PASS`, also with `--strict` | a change to the waivers file or the pack file re-checks every selected unit (`[guard] Changed: ...`); a changed releases manifest also re-selects file units of its directory | `test_changed_waivers_or_pack_file_rechecks_every_unit` |
| on POSIX, `--changed-files` turned `\` into `/`, so `app\prod/compose.yml` never matched -> `PASS` | only the platform's own separators are rewritten | `test_changed_files_keeps_backslash_on_posix` |
| a directory `os.walk` could not read was dropped -> its files were neither checked nor reported | `ERROR ... skipped: not checked: cannot read it` until excluded explicitly | `test_unreadable_directory_is_an_error_not_a_pass` |
| action: `targets: --help` printed help, exit 0 -> the action passed | targets are passed after `--`; an exit 0 without a `[guard] Result: PASS` line is turned into exit 2 | `test_option_like_inputs_are_targets_and_a_non_check_exit_fails` |
| the SQL limit hint suggested `--changed-files`, which cannot shrink a directory unit | the hint suggests `--include` (or a directory of its own) | `test_sql_model_limits_give_a_cause_and_next_action` |
| docs: "files named explicitly are always checked" (an undetected / other format is not applicable) and "every non-`VERIFIED` result" in SARIF (`NOT_APPLICABLE` is not emitted) | docs distinguish *selected* from *checked* and name the SARIF exclusion | `test_explicit_file_is_selected_but_not_necessarily_checked`, `test_docs_state_selection_changed_files_and_sarif_scope` |

## Decisions on the corpus findings (#78)

Keep limits 1–5. The SQL bounds keep the model finite and a per-change manifest supplies the baseline
without reconstructing a database's history. A Terraform plan supplies resolved resources that HCL
alone cannot provide. For Kubernetes, keep rejecting unmodeled kinds and unsupported quoted scalars
to avoid silently dropping facts. Render overlays before checking them so the input includes every
component that affects the verdict.

1. **SQL migration histories are mostly `ERROR`.** The `sql_migration` model is bounded (`MAX_TABLES = 4`,
   `MAX_COLS_PER_TABLE = 6`, `MAX_RAW_MIG_STMTS = 12`) and needs every touched table declared in the unit.
   Real migration directories alter tables created in earlier files or directories (cal.com: 381 of 592
   errors are `reference to undeclared table`), exceed the caps (cal.com: `table ... declares N baseline
   columns, exceeding sql_migration limit`), or use statements outside the subset (`ALTER TYPE ... ADD VALUE`,
   `CREATE TYPE ... AS ENUM`, `INSERT`, `DROP INDEX`, views, `DO $$` blocks, mattermost's
   `ADD COLUMN IF NOT EXISTS`, goose's `-- +goose Down` sections and `AUTOINCREMENT`). guard prints the cause
   and a next action (declare the table in `releases.toml` `tables`, limit the unit to the migrations of the change with `--include`),
   and never reports these as a pass. The usable form today is a per-change unit (the migrations of one pull
   request plus a `releases.toml`).
2. **Same-file `CREATE TABLE` + `CREATE INDEX` false positive.** `sql.zero-downtime-lock` reports a
   non-concurrent `CREATE INDEX` on a table created earlier in the same unit, because `CREATE TABLE` in the
   input is read as the existing baseline schema (reproduced with a 2-statement file; in this corpus it is the
   reading behind the 4 golang-migrate `VIOLATION`s, see the spot checks). Changing this changes the
   extractor's semantics in the Rust forge implementation (`domain sql-extract` output and
   verdicts). Keep that baseline contract in the extractor.
3. **Terraform: plan JSON only, no HCL.** Unknown-after-apply attributes are refused by the extractor
   (checkov 45, terraform-compliance 111 `ERROR`s: "unknown non-benign attribute ... in
   change.after_unknown"), which is fail-closed by design; test-fixture plans are heavy in such values.
4. **Kubernetes coverage.** Kinds the extractor does not model fail the unit: `Pod` (27) and
   `ReplicationController` (13) in kubernetes/examples, `Job`, `DaemonSet`, `HorizontalPodAutoscaler`, and CRDs
   (Argo `Application`/`ApplicationSet`, Istio `Gateway`/`VirtualService`/`ServiceEntry`, cert-manager). One
   valid YAML construct is not read: a double-quoted scalar spanning several lines
   (istio `samples/addons/grafana.yaml`, "unclosed quoted string"), fail-closed.
5. **Composition false positives.** A directory unit sees only its own files. microservices-demo applies its
   NetworkPolicies through a kustomize component in another directory, so `k8s.default-deny-ingress` fails
   for the workload directory although the composed deployment would have the policies. Remedy:
   `kustomize build overlay | xiryu guard --from-stdin k8s`.
6. **Fixed at extraction.** Both extractors reject `CREATE INDEX CONCURRENTLY` and
   `CREATE UNIQUE INDEX CONCURRENTLY` for MySQL. The guard reports an extraction `ERROR` (exit 2)
   before generating a spec. Previously the checker reported `SPEC ERROR` (also exit 2).
   PostgreSQL still accepts the syntax outside a transaction and rejects it inside one.
   See `test_concurrently_is_postgres_only_and_outside_transactions` and
   `test_mysql_concurrently_rejected_at_extraction`.

## Public release Action check (#78)

For v0.3.5, the Guard job in [run 49224074123](https://github.com/CAPHTECH/xiryu/actions/runs/49224074123)
checked out [v0.3.5 at `b0d275c`](https://github.com/CAPHTECH/xiryu/commit/b0d275c12ede56615a5bc20656fc26270f3d38c9)
and ran the same three steps with `version: v0.3.5`. The Action installed `xiryu 0.3.5` from the
[published release](https://github.com/CAPHTECH/xiryu/releases/tag/v0.3.5), and the job passed.

For v0.3.4, the Guard job in [run 49185600062](https://github.com/CAPHTECH/xiryu/actions/runs/49185600062)
checked out [v0.3.4 at `c03e09a`](https://github.com/CAPHTECH/xiryu/commit/c03e09aebffd8506103887d2f9ab01a678357e49)
and ran the same three steps with `version: v0.3.4`. The Action installed `xiryu 0.3.4` from the
[published release](https://github.com/CAPHTECH/xiryu/releases/tag/v0.3.4), and the job passed.
The v0.3.3 results follow.

The Guard job passed in [run 49104200638](https://github.com/CAPHTECH/xiryu/actions/runs/49104200638)
and again in [run 49104325867](https://github.com/CAPHTECH/xiryu/actions/runs/49104325867)
on `ubuntu-latest` with Python 3.12. Both runs checked out
[v0.3.3 at `3df9fed`](https://github.com/CAPHTECH/xiryu/commit/3df9fed2f95c07475b4ee281f1f51572d017cb43)
and ran `uses: ./` with `version: v0.3.3` and no `xiryu-path` override. The Action installed the
[published release](https://github.com/CAPHTECH/xiryu/releases/tag/v0.3.3) and checked `xiryu --version`.

| Compose inputs under `examples/guard/` | Exit | Evidence |
|---|---:|---|
| `compose_safe` | 0 | The safe step passed. |
| `compose_safe` and `compose_unsafe` | 1 | The step failed as expected. SARIF included `compose.no-public-port`. |
| All inputs with `waivers.toml` and `strict: "true"` | 0 | Every reported finding had a suppression. The audit log was nonempty. |

The runner validated all three local SARIF files with `tests/test_guard.py`'s `sarif_problems`.
The workflow set `upload-sarif: "false"`. SARIF upload, inline pull request annotations, a Marketplace
listing and a `v1` tag remain unverified [U].
