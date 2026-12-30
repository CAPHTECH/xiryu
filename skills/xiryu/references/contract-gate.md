# PR Contract Gate (`xiryu contract check` & `contract/action.yml`)

Use `xiryu contract check` to run a repository's high-value boundary contracts together in a single PR gate:

1. **Spec health**: `xiryu check --json --evidence` (DRAT kernel-certified where applicable, emitting `xiryu-evidence/v1`), plus optional `capability` / `must_enable` and `structure` checks.
2. **Change drift** (when `--base-ref REF` is given): `xiryu diff` against the git base commit and `xiryu judgment --baseline REF` to catch breaking contract changes or unauthorized deletion/relaxation of saved human judgments (reporting author-declared `code_refs`).
3. **Runtime log verification**: `xiryu trace check --map` (including `#376` projection/coverage stats, zero-matched drift detection, and `--require-action`).
4. **Grounding checks** (Issue #453, opt-in per contract):
   - `[contract.meta]`: mutation audit via `xiryu meta` to catch hollow or over-constrained models (with `allow_survived` matching exact `weakening_mutants[].label` / native Tier 2 `mutants[].label`).
   - `[contract.conformance]`: dynamic `xiryu-stdio/v1` conformance driver (`cmd` argv-only without shell interpolation, requires explicit `--allow-exec`, emits an unsandboxed stderr warning before spawn).
   - `[contract.extracted_source]`: deterministic re-extraction diff against `target` (default `contract.spec`) with `\r\n -> \n` normalization only (comments, pragmas, whitespace, and ordering preserved verbatim).

Every check preserves its own `Assurance`, `Scope`, and `unmodeled` disclosure in text and JSON (`xiryu-contract-report/v1`). Markdown summarizes checks, `grounding`, and aggregated `Scope`/`Unmodeled`; SARIF 2.1.0 records non-passing checks (`exit_code != 0`, omitting passing checks); and the collected evidence envelope (`xiryu-contract-evidence/v1`) carries each contract's verbatim `xiryu-evidence/v1` record, `grounding` summary (`model_mutation_audited`, `runtime_grounding`, `extraction_verified` — only marking exit `0`), and status fields for `diff`, `judgment`, `trace_check`, `meta`, `conformance`, and `extracted_source` (it omits individual `check`/`capability`/`structure` statuses).

## Manifest format (`xiryu-contract.toml`, schema `xiryu-contract/v1`)

Place `xiryu-contract.toml` at the repository root (or pass its path to `xiryu contract check PATH`). Manifest file fields such as `spec`, `obs`, `plan` and `log` resolve relative to the manifest directory. Arguments inside `conformance.cmd` pass through unchanged. For example, Python resolves a relative script argument against the directory where you invoked xiryu. Use an absolute script path when the caller may change directories. Unknown keys and missing required files fail closed (exit 2).

```toml
schema = "xiryu-contract/v1"
name = "payment-boundary-demo"

[[contract]]
name = "payment_auth"
description = "Payment authorization, retry budget, and charge boundary"
spec = "payment.dsl"
domain = "workflow"
code_refs = ["src/payments.rs#approve", "src/payments.rs#charge"]

[contract.capability]
req = "capabilities.txt"

[contract.structure]
checks = ["coverage", "determinism"]

[contract.judgment]
store = "payment.judgments.json"

[contract.trace_check]
log = "payment_ok.jsonl"
map = "trace_map.toml"
jsonl = true
require_actions = ["start_auth", "approve", "charge"]
```

Optional sections per `[[contract]]`:

- `domain` / `frontend_plugin` (mutually exclusive — setting both fails closed with exit `2`):
  - `domain`: a declarative DSFL template, a local `.toml` schema path, or a built-in native Tier 2 `VerifiedDomain` (e.g. `"sql_migration"`).
  - `frontend_plugin`: path to an external `--frontend-plugin` manifest `.toml` (Tier 1 or Tier 2; resolved relative to the manifest directory). When set, report and evidence JSON records include `"frontend_plugin"`.
- `capability`: `req`, `capabilities`, `must_enable`, `depth`, `max_states` (requires `domain`, an inferred native domain such as implicit `.sqlm`, or `frontend_plugin`).
- `structure`: `checks`, `max_states`.
- `diff`: `allow` (`xiryu-diff-allow/v1` TOML), `depth`, `max_states` (applied when `--base-ref` is passed; preserves original spec extension for the temp base file).
- `judgment`: `store` (`xiryu-judgments/v1` JSON), `allow_judgment_change` (default `false`), `depth`, `max_states` (requires a declarative `domain`; fails closed on core `.xry`, native Tier 2 `VerifiedDomain`, and `frontend_plugin`).
- `trace_check`: `log`, `map` (`xiryu-trace-map/v1` TOML), `jsonl`, `require_actions` (requires `map`), `expect_violation`, `no_check_init` (core `.xry` and declarative `domain` only; fails closed on native Tier 2 `VerifiedDomain` and `frontend_plugin`).
- `meta`: `strict` (bool, default `false`), `include_synthetic` (bool, default `false`), `allow_survived` (list of exact surviving mutant `label` strings; blank/control chars rejected), `depth` (non-negative int). No `max_states` key (unknown keys fail closed exit `2`). Surface rules match `xiryu meta` (`CoreXry` / Tier 2 plugin reject `strict` and `include_synthetic`; Tier 2 native domain — explicit `domain = "sql_migration"` or inferred from `.sqlm` — rejects `strict` and `depth`). Non-waivable mutant failures (`UNDECIDED` Core Xry/Tier 2 plugin mutants or `REVIEW_REQUIRED` native-domain mutants) force `FAIL` exit `1` regardless of `allow_survived` or `strict`; native `REJECTED` preserves exit `4` and `ERROR`/`SPEC_ERROR` exit `2` (when returned as the meta exit code, or `FAIL` exit `1` if mixed into a report exiting `1`). Unused `allow_survived` labels are disclosed in `detail` and `report["unused_allow_survived"]`; under `strict = true` any unused label fails exit `1`. Malformed/invalid JSON meta reports fail closed with `ERROR` (exit `2`, beating `REJECTED` 4 / `INCONCLUSIVE` 3); absent reports fail closed (`ERROR` exit `2`) on exits `0`/`1` and preserve early exits `2`/`3`/`4`.
- `conformance`: `cmd` (required non-empty argv array of strings; no shell interpolation, no NUL bytes), `obs` (required `xiryu-obs/v1` TOML path), `plan` (optional `xiryu-test-plan/v1` path; requires a declarative `domain` or native Tier 2 domain), `require_action_coverage` (bool, default `false`), `timeout_ms` (`1..=3_600_000`, default `30000`). Requires `--allow-exec` on CLI (or `allow-exec: "true"` in `contract/action.yml`); fails closed exit `2` without spawning when omitted. Fails closed on `frontend_plugin`.
- `extracted_source`: `extractor` (required explicit name: `aws_iam`, `compose`, `k8s`, `k8s_rbac`, `openapi`, `terraform`, `postgres`, or `mysql`; `"auto"` is rejected), `inputs` (required; exactly 1 file for config extractors, 1+ files/dirs for SQL extractors), `target` (optional; defaults to `contract.spec`), plus SQL-only (`releases`, `horizon` in `1..=MAX_HORIZON`, `allow_rollback`) or config-only (`max_replicas >= 1`, `emit_pools`), and **`k8s`-only** `ignore_kind` (even `ignore_kind = []` is rejected on SQL and non-`k8s` config extractors). Line endings normalize `\r\n -> \n` only; comments and pragmas (`-- xiryu:`, `#: x.frontend.origin:`) must match verbatim. Extraction errors (e.g. missing input/target or parser failure) emit an `ERROR` check (exit `2`, `extraction_verified = false`) and still write report/evidence/SARIF/Markdown artifacts.

All files referenced by `obs`, `plan`, `inputs` (including `.sql` files inside SQL directories), `target`, and `releases` are protected against `--*-out` overwrite collisions.

## Grounding summary (`grounding`)

Each contract object in `xiryu-contract-report/v1` (`contracts[]`) and `xiryu-contract-evidence/v1` (`records[]`) emits:

- `model_mutation_audited`: `true` iff `[contract.meta]` ran and exited `0` (including when all `SURVIVED` mutant labels are listed in `allow_survived`).
- `runtime_grounding`: `"both"`, `"conformance"`, `"trace_check"`, or `"none"` — counts checks **only** when exited `0` (failed, errored, inconclusive, rejected, invalid, or skipped checks never count as grounded).
- `extraction_verified`: `null` when `[contract.extracted_source]` was not configured, `true` iff exited `0`, `false` otherwise.

When `runtime_grounding == "none"`, Markdown and text output (and `unmodeled`) include:
`model-only; unmodeled: whether the implementation can take this run`.

Python DSFLs (such as `approval_flow`) fail closed with exit `2`; run `xiryu check --domain approval_flow` separately. Native Tier 2 `sql_migration` runs directly with `domain = "sql_migration"` (no Python required), and external Tier 1/2 frontends run with `frontend_plugin = "path/to/plugin.toml"`.

```toml
[[contract]]
name = "db_expand_contract"
spec = "examples/db/expand_contract_safe.sqlm"
domain = "sql_migration"

[contract.structure]
checks = ["coverage", "determinism"]

[[contract]]
name = "custom_frontend_tier2"
spec = "path/to/model.vspec"
frontend_plugin = "path/to/tier2.toml"

[contract.structure]
checks = ["coverage", "determinism"]
```

## CLI usage

```bash
# Run the bundled example manifest (spec health + capability + structure + judgment + mapped trace check)
xiryu contract check examples/contract_gate/xiryu-contract.toml

# PR mode: diff each contract against a base git commit and audit judgment baseline tampering
# (add --allow-exec only when a manifest declares [contract.conformance] with a trusted driver)
xiryu contract check --base-ref origin/main \
  --json-out xiryu-contract.json \
  --evidence-out xiryu-contract-evidence.json \
  --sarif-out xiryu-contract.sarif \
  --markdown-out xiryu-contract.md \
  xiryu-contract.toml
```

Exit codes (maximum across all executed checks):

| Exit | Result | Meaning |
| :---: | :--- | :--- |
| `0` | `PASS` | Every check across every contract passed (`VERIFIED`, `SATISFIED`, `PASS`, `MATCH`, `ALLOWED`, `NEW_CONTRACT`, `CONFORMS`) |
| `1` | `FAIL` | Violation, capability failure, behavioral drift, judgment collision/contradiction/tampering, trace property violation, unallowed `SURVIVED` / non-waivable `UNDECIDED` / unused `allow_survived` (strict) meta failure, conformance violation, or extracted source drift |
| `2` | `ERROR` | Invalid manifest, unknown key, missing file, missing `--base-ref` commit, missing `--allow-exec` for `[contract.conformance]`, Python DSFL, output collision, malformed meta report or absent report on exits `0`/`1` (absent report on early exits `2`/`3`/`4` is preserved), extraction failure, or tool/`DOMAIN MISMATCH` error |
| `3` | `INCONCLUSIVE` | `INCONCLUSIVE`, `VACUOUS`, `UNREACHABLE`, `UNDECIDED`, `INCOMPLETE`, or conformance `COVERAGE_INSUFFICIENT` |
| `4` | `REJECTED` | `xiryu-kernel` refused a DRAT proof (including during `[contract.meta]`) |
| `5` | `INVALID_TRACE` | Trace projection failure, zero-matched event drift, missing required action, or conformance invalid trace |

## GitHub Action (`contract/action.yml`)

Use the separate composite action `CAPHTECH/xiryu/contract@<sha>` (existing `action.yml` for `xiryu guard` is unchanged):

```yaml
permissions:
  contents: read
  security-events: write

steps:
  - uses: actions/checkout@v4
    with:
      fetch-depth: 0 # required for --base-ref diff and judgment --baseline
  - uses: CAPHTECH/xiryu/contract@<full-commit-sha> # v0.11.0+
    with:
      version: v0.15.0
      manifest: xiryu-contract.toml
      allow-exec: "false" # set to "true" only to run trusted [contract.conformance] drivers (unsandboxed)
```

Inputs are passed to `action/contract-action.sh` strictly through environment variables (never interpolated into shell code). On pull requests, `base-ref` defaults to `github.event.pull_request.base.sha`. `allow-exec` defaults to `"false"` and passes `--allow-exec` only when set to `"true"`.

## External integration (loosely coupled)

`xiryu contract check` has zero dependency on `higher-graphen` or `codegraphen`. Integration is strictly via:
- `code_refs` declared in `xiryu-contract.toml` and merged with non-URL `#: src:` annotations from `check --evidence` and `diff --json`.
- `xiryu-contract-evidence/v1` (`--evidence-out`), which embeds each contract's verbatim `xiryu-evidence/v1` record. See [docs/evidence-bridge.en.md](../../../docs/evidence-bridge.en.md) for the lossless field mapping, fail-closed rules, and live `codegraphen 0.17.0` ingest verification (`sync` first, then `evidence --action ingest --format xiryu`, keeping all persisted `hg_evidence` rows at `review_status: "unreviewed"`; note that `codegraphen 0.17.0` exits `0` without error, retains `diff_status`/`judgment_status`/`trace_check_status` only when non-null strings and normalizes `status` via `merge_worst_contract_status`, and silently drops `grounding`, `exit_code`, `meta_status`, `conformance_status`, `extracted_source_status`, plugin metadata, `shared_frontend`, `stages`, and `assumptions[]` from `hg_evidence.witness_json` — keep the original envelope if you need them, tracked in `CAPHTECH/codegraphen#1`).

## What remains unchecked

- Author-declared `code_refs` are hints for triage; they do **not** prove that the implementation matches the model.
- **Code-only changes outside logs and spec:** In the synthetic multi-runtime v1→v2 evaluation (`research/contract-gate-v2/README.md`, `#381`), `xiryu contract check --base-ref` caught unauthorized `judgment` relaxation (`C1`), spec-only drift (`C3`), and log schema drift (`C4`) with zero false alarms on benign refactors (`C5`, with `unmapped_fields = "allow"`), but passed (`exit 0`) when only implementation code changed (`C2`). Pair with `codegraphen` (which caught `C2` via `target_code_sha256`) to flag code-only drift; treat `codegraphen`'s `unmodeled_code_boundary` alerts on internal helpers as non-blocking review hints (`ReviewStatus::Unreviewed`) rather than a hard CI fail gate.
- Without `--base-ref`, behavioral `diff` and `judgment --baseline` tampering checks are skipped (disclosed in `Scope` and `unmodeled`).
- Newly added contracts or judgment stores absent at `--base-ref` report `NEW_CONTRACT` / skipped baseline check rather than a historical diff.
- Unobserved actions reported by `trace check --map` remain unverified unless listed in `require_actions`.
- Deployed code outside modeled transitions and recorded logs is unchecked.
- `[contract.conformance]` drivers run **unsandboxed** as `Command::new(&argv[0]).args(&argv[1..])` (no shell) and emit `[xiryu] WARNING: unsandboxed conformance command execution: ...` on `stderr` strictly before spawn. Isolate untrusted drivers externally (e.g. OS sandbox/container); never enable `--allow-exec` on untrusted PR forks.
- `[contract.meta]` checks weakening mutants only; surviving mutants outside the mutation operators remain unchecked, and `allow_survived` suppresses listed labels explicitly.
- `[contract.extracted_source]` verifies deterministic re-extraction equality only (not runtime behavior outside extracted config/SQL artifacts or extractor blind spots).
- For native Tier 2 `VerifiedDomain` (e.g. `sql_migration`) and Tier 2 `frontend_plugin` contracts, DRAT TV checks Path A == Path B on the parsed semantics (residual correlated-misreading risk remains disclosed in each check's `unmodeled`, including `diff`). External `frontend_plugin` subprocesses run unsandboxed over stdio, and `xiryu contract check` forwards their `[xiryu] WARNING:` lines to `stderr`.
- When a contract's `frontend_plugin` manifest contents or selected `domain`/`frontend_plugin` entry changes relative to `--base-ref`, `diff` compares old and new specs under the current frontend only and discloses that in `unmodeled`. When a behavioral `diff` completes and reaches baseline selection comparison (excluding early returns such as `NEW_CONTRACT`, `UNSUPPORTED_CORE_DIFF`, or missing child JSON), an absent baseline manifest, undefined contract entry, or unreadable/malformed baseline manifest (including malformed TOML or unreadable git objects) is disclosed specifically in `unmodeled` while preserving the diff verdict (historical selection is undetermined when unreadable/malformed). External plugin executable/script changes since `--base-ref` are not re-executed at `--base-ref`.

## Governance, Policy-Tampering Defense & Proof-Bundle Audit (`examples/security/governance/`)

For Break-glass emergency privilege operations, CI/CD release governance, and third-party audit packets (Issue #405):

- **Two-person Break-glass & CI/CD release controls**: `examples/security/governance/` bundles `break_glass_{safe,unsafe}.dsl` (2-person approval, TTL expiry, forbidden audit deletion), `release_control_{safe,unsafe}.dsl` (review + QA + signature verification before production promotion), `xiryu-contract.toml` (`contract check --json --evidence-out` -> `PASS`, exit `0`, 2 contracts / 10 checks), and mapped audit logs (`trace check --map`).
- **Policy-tampering defense**:
  - Protect `.dsl`, `.xry`, `xiryu-contract.toml`, `*.judgments.json`, `*allow*.toml`, `*waivers*.toml`, `*trace_map*.toml`, and `.github/workflows/` via `CODEOWNERS` ([CODEOWNERS.example](../../../examples/security/governance/CODEOWNERS.example)) + Branch Protection (required code-owner reviews & required status checks).
  - Run `judgment --baseline` (`TAMPERED`, exit `1` on silent deletion or downgrade to `undecided`) and keep `guard --waivers` time-bounded (expired waivers fail; `ERROR` / `VACUOUS` / `INCONCLUSIVE` / `REJECTED` can never be waived).
  - Pair `trace check` with WORM audit log storage, mandatory access proxies, and `trace attest` to detect unlogged or mock bypasses.
- **Third-party audit proof bundle**: export with `check --proof-bundle DIR SPEC.xry` and re-verify solver-free / AI-free using `xiryu-kernel` only (`check --recheck-bundle --manifest-sha256 HEX --kernel PATH --json --evidence BUNDLE_DIR` -> `unsat_drat_kernel_rechecked`, exit `0`).
- **Honest audit boundary (non-compliance claim)**: these controls do **not** guarantee legal compliance with SOC 2, ISO 27001, or PCI-DSS. `--recheck-bundle` certifies **only** UNSAT of the saved CNF formulas under the pinned manifest SHA-256 — not spec-to-CNF soundness, producer authenticity, `init` non-vacuity, spec-to-code equivalence, or absence of unlogged bypasses.

## Replay an existing test against the current implementation

When an existing test already exercises the decision, compare its cost and
observations with a dedicated driver before adopting a runtime gate. From a built
checkout with CaDiCaL, run `python3 -B research/contract-adoption/test_adoption.py -v`.
It executes a trusted local fixture in a temporary directory (OK, exit 0).

In the [API audit example](../../../research/contract-adoption/README.md), changing
only the final decision from skipped to unknown leaves the original log valid
(PASS, exit 0). The existing assertion and the live driver both catch it
(conformance FAIL, exit 1 at step 4). Restoring the implementation restores PASS.
Missing execution permission and an unresolved script path both give exit 2.
The fixture checks one decision. Intermediate labels in the replay are annotated,
and unobserved effects remain unchecked.

## Check stored evidence

Before interpreting an imported record, inspect the original contract report,
envelope and Plan for the revision under review. Model-only and live passes had
identical stored witnesses in the [codegraphen 0.20.0 replay](../../../research/evidence-retention/README.md).
Even a runtime mismatch retained the model proof fields. Treat a drift warning
as a review candidate and check the affected behavior directly.

To reproduce the seven cases on Linux with an optional codegraphen 0.20.0
installation, Git, CaDiCaL and a trusted release checkout, run
`python3 -B research/evidence-retention/check.py` (exit 0). The experiment uses
temporary stores. Other consumers and versions remain unchecked.

## Compare the gate with stronger tests

For a code-only change, check whether a direct boundary assertion would catch it.
From a trusted release checkout with Git and CaDiCaL, run
`python3 -B research/contract-gate-live/test_live.py -v` (outer OK, exit 0).
Read the per-arm results. In [this checkout study](../../../research/contract-gate-live/README.md)
the fixed-log gate missed C2 (PASS, exit 0). Live conformance and a direct test
each detected it (exit 1). The combined gate caught four known anomalies but
only one failed conformance. No TypeScript code or external effects were exercised.
