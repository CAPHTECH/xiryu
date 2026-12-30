# Evidence Bridge Contract (`xiryu` → External Verifier-Agnostic Consumers)

This document defines the `xiryu`-side JSON evidence bridge contract for Issue #366.

**Ownership boundary:** `xiryu` owns these stable, zero-dependency JSON schemas (`xiryu-evidence/v1`, `xiryu-contract-evidence/v1`, `xiryu-diff/v1`) and their fail-closed semantics. `xiryu` has **zero** runtime or Cargo dependency on `higher-graphen` or `codegraphen`. Verifier-agnostic ingestion and promotion into external stores (for example, `higher-graphen-runtime::SemanticProofInputDocument`) live in `CAPHTECH/codegraphen#1`.

## 1. Schemas and Lossless Field Mapping

### 1.1 `xiryu-evidence/v1` (`xiryu-forge-rs/src/evidence.rs`)

Emitted per spec by `xiryu check --json --evidence` (and `--json-out`), inside the enclosing result object (`xiryu-check/v1` or `xiryu-domain-check/v1`, `results[]` in `xiryu-forge-rs/src/cli/check_json.rs:175–222`), and embedded verbatim under `records[].evidence` in `xiryu-contract-evidence/v1`.

**Enclosing fields (outside `xiryu-evidence/v1`):** `status` and `mode` do **not** appear inside `xiryu-evidence/v1` itself. In `xiryu check --json --evidence`, they live on each `results[]` element (`spec`, `status`, `exit_code`, `mode`, `steps`, `phase`, `detail`, `scope`, `unmodeled`, `trace`, `violated`, `hint`, `error`, plus `evidence`). In `xiryu-contract-evidence/v1`, each `records[]` element carries the **aggregate** contract `status` (`PASS` / `FAIL` / `ERROR` / `INCONCLUSIVE` / `REJECTED` / `INVALID_TRACE`, `cli/contract/mod.rs:104–112`) rather than the inner `check` verdict (`VERIFIED`, etc.) or `mode`.

| `xiryu-evidence/v1` field | Type / values | Source | Consumer mapping (target / verifier-agnostic) |
| --- | --- | --- | --- |
| `schema` | `"xiryu-evidence/v1"` | `evidence.rs` | Envelope / parser dispatch tag |
| `surface` | `"core_xry"` \| `"declarative_dsfl"` \| `"native_verified_domain"` \| `"core_xry_proof_bundle"` | `evidence.rs`, `verified_domain_impl.rs` | Verifier surface / frontend tier discriminator |
| `shared_frontend` | `{ present, component, shared_by[], checked_by_tv, assumption }` | `evidence.rs` | Shared frontend trust disclosure (`xiryu-decl-ir`, `checked_by_tv: false` on `declarative_dsfl`; `present: false` on `core_xry`, `native_verified_domain`, `core_xry_proof_bundle`) |
| `stages.parsing` | `{ subject, component, shared_frontend, status, evidence_kind, assumptions[] }` | `evidence.rs` | Stage provenance (`status`: `"executed"` \| `"failed"` \| `"not_run"`) |
| `stages.dsfl_translation` | `{ subject, status, evidence_kind, tv_status, obligations_checked, assumptions[] }` | `evidence.rs:485–535` | 1-step DRAT TV (`status`: `"checked"` \| `"not_applicable"` \| `"failed"` \| `"not_run"`; `evidence_kind`: `"drat_1step_tv"` \| `"tv_counterexample"` \| `"kernel_rejected"` \| `"none"`; `tv_status`: `"PASS"` \| `"NOT_APPLICABLE"` \| `"FAIL"` \| `"ERROR"` \| `null`) |
| `stages.cnf_encoding` | `{ subject, status, evidence_kind, lean_model_reference, assumptions[] }` | `evidence.rs:424–439` | Unverified Rust encoder disclosure. `lean_model_reference`: `{ theorem_scope: "lean_model_bool_1step_safety_only", proves_rust_binary: false, correspondence_evidence: "finite_rust_correspondence_tests_only", input_within_modeled_fragment: bool \| null, out_of_fragment_reasons: string[] }` |
| `stages.solver` | `{ subject, status, evidence_kind, solver_trusted, drat_checked_obligations, sat_witnesses_checked, semantics_replayed, rejected_obligations, assumptions[] }` | `evidence.rs` | Proof/witness strength (`solver_trusted` is always `false`; `evidence_kind`: `"unsat_drat_kernel_checked"` \| `"unsat_drat_kernel_rechecked"` \| `"sat_witness_cnf_checked"` \| `"sat_witness_cnf_and_semantics_replayed"` \| `"kernel_rejected"` \| `"none"`) |
| `stages.explicit_search` | `{ subject, status, evidence_kind, completed, explored_states, explicit_verdict, cutoff_reason, assumptions[] }` | `evidence.rs` | Explicit-state cross-check completeness (`status`: `"checked"` \| `"truncated"` \| `"failed"` \| `"not_run"` \| `"not_applicable"`) |
| `assumptions[]` | `string[]` | `evidence.rs` + Tier 1/2 hooks | Deduplicated trust assumptions preserved verbatim |
| `external_frontend` *(optional, Tier 1)* | `{ present, origins[], translation_validated: false, assumption: "external_frontend_lowering_unproved" }` | `meta_origin_impl.rs` | External single-path generator disclosure (unvalidated lowering) |
| `native_domain` *(optional, Tier 2)* | `{ present, domain, assurance, direct_tv, translation_validated, tv_obligations, shared_frontend: false, correlated_misreading_disclosed: true, assumption: "native_domain_correlated_misreading_risk" }` | `verified_domain_impl.rs`, `verified_domain_spec.rs:245–250` | Direct 2-path Tier 2 `VerifiedDomain` / Tier 2 plugin disclosure (`assurance`: `"native_domain+tv+explore"` \| `"native_domain+tv"` \| `"none"`) |
| `frontend_plugin` *(optional)* | `{ protocol: "xiryu-frontend/v1", mode: "tier1" \| "tier2", origin \| domain, sandboxed: false, distinct_commands? }` | `frontend_plugin_impl.rs`, `frontend_plugin_stdio.rs` | External unsandboxed stdio plugin metadata |
| `proof_bundle` *(optional)* | **Export** (`evidence.rs:1036–1055`): `{ schema, action: "export", bundle_dir, manifest_sha256, spec_sha256, dependency_count, obligation_count, steps }`. **Recheck** (`evidence.rs:1164–1223`): `{ schema, action: "recheck", bundle_dir, manifest_sha256, spec_sha256, spec_matched_live_input, obligation_count, obligations_checked, drat_checked_obligations, rejected_obligations, steps, rechecked_by_kernel_only: true, proves, does_not_prove[] }` | `evidence.rs` | Offline proof bundle export/recheck provenance (`does_not_prove`: `spec_to_cnf_translation_soundness`, `initial_state_non_vacuity`, `producer_authenticity`, `unbounded_property_satisfaction`) |
| `spec_sha256` | `string \| null` | `attach_bridge_metadata` | Content hash for staleness detection against spec file |
| `scope_kind` | `"unbounded_proof"` \| `"bounded_check"` \| `"single_trace"` \| `"no_verdict"` | `scope_kind_for` | Target claim scope classification |
| `bound_steps` | `number \| null` | `attach_bridge_metadata` | Horizon / bound depth (`0` for induction where applicable; `null` when absent) |
| `kernel_certified` | `boolean` | `is_kernel_certified` | Producer-computed kernel DRAT certification flag (see §2) |
| `code_refs[]` | `{ path, symbol, line, role, decl, id }[]` | `extract_code_refs` | Symbol-linkage **hints** extracted from non-URL `#: src:` annotations (`role`: `"action"` \| `"invariant"` \| `"guard"` \| raw `target_kind`) |

### 1.2 `xiryu-contract-evidence/v1` (`xiryu-forge-rs/src/cli/contract/mod.rs`)

Emitted by `xiryu contract check --evidence-out PATH`.

Top-level object:

- `schema`: `"xiryu-contract-evidence/v1"`
- `manifest`: manifest path string
- `base_ref`: `string | null` (git commit/ref passed via `--base-ref`)
- `records[]`: one object per `[[contract]]` entry

Per-record fields:

| `records[]` field | Type / values | Consumer mapping (target / verifier-agnostic) |
| --- | --- | --- |
| `contract` | `string` | Logical contract / boundary name |
| `spec` | `string` | Resolved spec file path (`cli/contract/manifest.rs:326–340`; relative or absolute depending on manifest path) |
| `domain` | `string \| null` | Domain template, schema path, or native Tier 2 domain name |
| `frontend_plugin` *(optional)* | `string` | External plugin manifest path (present only when configured) |
| `status` | `PASS` \| `FAIL` \| `ERROR` \| `INCONCLUSIVE` \| `REJECTED` \| `INVALID_TRACE` | Aggregate contract status derived from `exit_code` (`cli/contract/mod.rs:104–112`) |
| `exit_code` | `number` (`0`–`5`) | Maximum child check exit code (`cli/contract/mod.rs:2207–2220`) |
| `code_refs[]` | `string[]` | Merged author-declared manifest `code_refs` and non-URL `#: src:` hints |
| `diff_status` | `string \| null` | Behavioral diff status when `--base-ref` ran (includes `NEW_CONTRACT` exit `0` and `UNSUPPORTED_CORE_DIFF` exit `2`, `cli/contract/mod.rs:639–653`) |
| `judgment_status` | `string \| null` | Judgment / baseline tampering audit status |
| `trace_check_status` | `string \| null` | Mapped runtime log verification status |
| `meta_status` | `string \| null` | `[contract.meta]` mutation audit status |
| `conformance_status` | `string \| null` | `[contract.conformance]` stdio conformance status |
| `extracted_source_status` | `string \| null` | `[contract.extracted_source]` re-extraction diff status |
| `grounding` | `{ model_mutation_audited: bool, runtime_grounding: "both" \| "conformance" \| "trace_check" \| "none", extraction_verified: bool \| null }` | Grounding summary (`contract_grounding_spec.rs`); counts exit `0` checks only |
| `evidence` | `xiryu-evidence/v1` \| `null` | Verbatim nested `xiryu-evidence/v1` object (see §1.1) |

Note: individual `check`, `capability`, and `structure` statuses (including inner `check.status` such as `"VERIFIED"` and `check.mode`) live in `xiryu-contract-report/v1` (`--json` / `--json-out`), not as separate top-level keys in `xiryu-contract-evidence/v1` `records[]`.

### 1.3 `xiryu-diff/v1` (`xiryu-forge-rs/src/cli/diff.rs`)

Emitted by `xiryu diff --json`. Note that CLI argument/tool/parse errors on exit `2` emit diagnostics on `stderr` with **empty `stdout`** (no JSON); only structured dual-domain outcomes (`BOTH_REJECTED`, `TV_FAILED`, `INCOMPARABLE`) emit JSON on exit `2`.

Exit-code mapping: `0` (`MATCH`, `ALLOWED`), `1` (`REMOVED`, `ADDED`, `CHANGED`, `OLD_ONLY_ACCEPTED`, `NEW_ONLY_ACCEPTED`), `2` (`BOTH_REJECTED`, `TV_FAILED`, `INCOMPARABLE` on stdout; CLI/tool/parse errors on stderr with no JSON), `3` (`INCOMPLETE`), `4` (`REJECTED`).

| `xiryu-diff/v1` field | Type / values | Consumer mapping (target / verifier-agnostic) |
| --- | --- | --- |
| `schema` | `"xiryu-diff/v1"` | Envelope / parser dispatch tag |
| `status` | `MATCH` \| `ALLOWED` \| `REMOVED` \| `ADDED` \| `CHANGED` \| `OLD_ONLY_ACCEPTED` \| `NEW_ONLY_ACCEPTED` \| `BOTH_REJECTED` \| `TV_FAILED` \| `INCOMPARABLE` \| `INCOMPLETE` \| `REJECTED` | Change-audit verdict |
| `detail`, `scope`, `evidence` | `string` | Verbatim summary, bound/scope, and evidence disclosures |
| `changes[]` | `string[]` | Structural changes (requirements, assumptions, fairness, mode, horizon) — **never** approved by `--allow`. Empty `[]` on early exits where models were never compared (`cli/diff.rs:1978–2085, 2529–2543`), whereas later `INCOMPARABLE` / `TV_FAILED` / `REJECTED` paths after loading both models can preserve already-computed comparison fields (`cli/diff.rs:2087–2130, 2582–2622, 2685–2707`). |
| `step` | `number \| null` | First-divergence step index |
| `old_trace`, `new_trace` | `array \| null` | Replayable state/action witness traces |
| `bounds` | `{ complete, cutoff, checked_steps, depth_limit, max_states, explored_states }` | Exploration completeness (`complete: true` only when `cutoff == null` and `status` in `{"MATCH", "ALLOWED"}`) |
| `assumptions` | `{ old_count, new_count, changed, old[], new[] }` | Assumption diff. **Caveat:** when execution stops **before** loading/comparing both models (e.g., pre-alignment dual-domain exits such as `OLD_ONLY_ACCEPTED`, `NEW_ONLY_ACCEPTED`, `BOTH_REJECTED`, or pre-load `TV_FAILED` / `REJECTED`), `diff` emits `old_count: 0, new_count: 0, changed: false, old: [], new: []` because comparison never ran — never interpret that as confirmed equality. On later phases: (1) early `INCOMPARABLE` (`cli/diff.rs:2087–2130, 2533–2543`) preserves declaration `changes`/`assumptions` but sets `allowances: []` and leaves impact lists empty; (2) post-load `INCOMPARABLE` (`cli/diff.rs:2626–2639`) and post-load `TV_FAILED` (`cli/diff.rs:2582–2596, 2610–2622, 2685–2698`) can preserve already-bound `allowances` alongside computed `changes`/`assumptions`; (3) post-search `REJECTED` (`cli/diff.rs:2705–2707, 2753–2756`) runs normal impact extraction, so `affected_*` can be populated. |
| `kernel_proof` | `{ status: "ACCEPTED" \| "REJECTED" \| "NOT_RUN", kind, checked_steps, obligations, detail }` | DRAT certification for `--allow` out-of-scope difference checks |
| `allowances[]` | `{ id, direction, action, pre, pre_version, post, post_version, reason, matched }[]` (`cli/diff.rs:1194–1207`) | Declared `xiryu-diff-allow/v1` entries (`pre_version: "common"`, `post_version`: `"old"` \| `"new"`, `matched`: match count). Empty `[]` on pre-load early exits (preserved if failure occurred after allowance binding). |
| `unused_allowances[]` | `string[]` | Allowance IDs with `matched == 0` |
| `old_spec_sha256`, `new_spec_sha256` | `string \| null` | Content hashes for both versions (`null` on early exits without loaded specs) |
| `affected_actions[]`, `affected_vars[]`, `affected_properties[]` | `string[]` | Impacted declarations (includes `<sequence>.pc` and lowered written vars when `modified` is empty; empty `[]` on early exits) |
| `code_refs[]` | `{ path, symbol, line, role, decl, id }[]` | Merged, sorted, deduplicated non-URL `#: src:` hints from both sides |
| `domain_comparison` *(optional)* | `{ old_domain, new_domain, old_schema_name, new_schema_name, spec, old_status, new_status, old_error, new_error, comparable }` (`cli/diff.rs:132–165`) | Dual-domain metadata (`old_status`/`new_status`: `"accepted"` \| `"rejected"` \| `"tv_failed"` \| `"tv_rejected"` \| `"error"`; `comparable`: `true` \| `false` \| `null`) |
| `frontend_origins[]`, `domain`, `assurance`, `unmodeled` *(optional)* | `string[]`, `string` | Tier 1 (`frontend_origins`, `unmodeled`) or Tier 2 (`assurance: "native_domain+tv"`, `domain`, `unmodeled`) disclosures |

## 2. Fail-Closed Rules (Mandatory for Consumers)

Consumers ingesting these schemas must preserve every rule below without upgrading strength:

1. **`is_kernel_certified` (`xiryu-forge-rs/src/evidence.rs:110–152`)** — `kernel_certified` inside `xiryu-evidence/v1` is **producer-computed** using the enclosing check `status` (not present inside `xiryu-evidence/v1` itself). A producer sets `true` **only** when all of the following hold simultaneously:
   - enclosing check `status == "VERIFIED"` (`VIOLATION`, `VACUOUS`, `INCONCLUSIVE`, `REJECTED`, `ERROR` always yield `false`),
   - `stages.solver.status == "checked"`,
   - `stages.solver.evidence_kind` is `"unsat_drat_kernel_checked"` or `"unsat_drat_kernel_rechecked"`,
   - `stages.solver.drat_checked_obligations > 0`,
   - `stages.solver.rejected_obligations == 0`,
   - for `surface == "declarative_dsfl"`: `stages.dsfl_translation.status` is `"checked"` or `"not_applicable"`,
   - for `surface == "native_verified_domain"`: `stages.dsfl_translation.status == "checked"`.

   **Independently reproducible consumer check:** without the enclosing `check` `status` (for instance, when reading `xiryu-contract-evidence/v1` alone), consumers can independently re-verify the stage predicates (`stages.solver.*` and `stages.dsfl_translation.status`) and reject any `kernel_certified: true` that violates them, or cross-check against `xiryu-contract-report/v1` / re-run `xiryu check --recheck-bundle` on an exported proof bundle.
2. **`scope_kind` and `bound_steps`** (computed from the enclosing `status` and `mode`):
   - `("VERIFIED", "induction" | "ltl_complete")` → `"unbounded_proof"`
   - `("VERIFIED", "bmc" | "ltl")` → `"bounded_check"` (must **never** be promoted to unbounded proof)
   - `("VIOLATION", _)` → `"single_trace"`
   - anything else (`VACUOUS`, `INCONCLUSIVE`, `REJECTED`, `ERROR`, missing `mode`) → `"no_verdict"`
   - Always retain `bound_steps` verbatim alongside `scope_kind`.
3. **`TierConflict` fails closed (exit `2`)**: Tier 1 `external_frontend` (`x.frontend.origin`) and Tier 2 `native_verified_domain` cannot be combined in the same evidence record (`check_tier2_evidence_no_tier1_conflict`).
4. **Frontend trust gaps remain disclosed**:
   - On `declarative_dsfl`, `shared_frontend` (`xiryu-decl-ir`) is **not** checked by 1-step TV (`checked_by_tv: false`, assumption `shared_declarative_frontend_unproved`).
   - On `native_verified_domain`, Path A and Path B share the same source language specification (`native_domain_correlated_misreading_risk`).
   - On Tier 1 `external_frontend`, lowering from the generator origin to `.dsl` is unvalidated (`external_frontend_lowering_unproved`).
   - `lean_model_reference.proves_rust_binary` is always `false`.
5. **`code_refs` are author-declared hints**: non-URL `#: src:` annotations and manifest `code_refs` aid symbol lookup and drift triage; they do **not** prove the implementation matches the model.
6. **`ReviewStatus::Unreviewed` preserved on ingestion**: ingesting `xiryu` JSON into an external graph/store must keep records marked unreviewed (`unreviewed`) until reviewed by a human or separate verification gate.
7. **`grounding` counts exit `0` only**: failed, errored, inconclusive, rejected, invalid, or skipped checks never set `model_mutation_audited = true`, never contribute to `runtime_grounding`, and never set `extraction_verified = true`.
   - **`model_mutation_audited: true`** establishes `[contract.meta]` **gate acceptance under configured policy** (including when all `SURVIVED` labels are waived via `allow_survived`, `contract_grounding_impl.rs:437–515, 603`), **not** zero surviving mutants.
   - When `runtime_grounding == "none"`, treat the contract as model-only (`model-only; unmodeled: whether the implementation can take this run`).
8. **Diff closure and execution-phase caveats**: treat `xiryu-diff/v1` as complete only when `bounds.complete == true` (and with `--allow`, `kernel_proof.status == "ACCEPTED"`). Do **not** infer confirmed absence of change from empty `changes[]`, `assumptions.changed == false`, or empty `allowances[]`/`affected_*[]` when execution halted before that phase ran (distinguish pre-load early exits from post-load `TV_FAILED`, post-search `REJECTED`, and `INCOMPARABLE` paths — check `domain_comparison` and `scope` alongside `status`). Post-allowance continuations and `changes[]` remain unchecked.

## 3. Live `codegraphen 0.17.0` Compatibility Verification

Verified against `codegraphen 0.17.0` (built at `/home/rizumita/.cargo/bin/codegraphen`).

### Procedure

```sh
# 1. Generate contract evidence envelope from xiryu
xiryu-forge-rs/target/release/xiryu contract check \
  --evidence-out /tmp/xiryu-366-ev.json \
  xiryu-contract.toml

# 2. Initialize the codegraphen store with `sync` FIRST, then ingest `xiryu` evidence
codegraphen sync scripts/api_audit --db /tmp/xiryu-366-cg.db
codegraphen evidence --action ingest --format xiryu \
  --path /tmp/xiryu-366-ev.json \
  --db /tmp/xiryu-366-cg.db

# 3. Summary output (symbol assurance tiers; does NOT include `review_status`)
codegraphen evidence --action summary --json --db /tmp/xiryu-366-cg.db

# 4. Witness & `review_status` inspection (stored in `hg_evidence`, NOT in `summary`)
python3 -B -c 'import sqlite3, json
c = sqlite3.connect("/tmp/xiryu-366-cg.db")
rows = c.execute("SELECT review_status, witness_json FROM hg_evidence").fetchall()
print("rows:", len(rows), "review_statuses:", sorted({r[0] for r in rows}))
keys = sorted({k for r in rows for k in json.loads(r[1]).keys()})
print("witness_keys:", keys)'
```

### Observed behavior

- Calling `evidence --action ingest --format xiryu` on a fresh DB **without** running `sync` first exits `1`:
  `codegraphen error: higher-graphen error: malformed_field: malformed field "space_id": identifier space:codegraphen does not exist in the store`
- After `codegraphen sync scripts/api_audit --db /tmp/xiryu-366-cg.db`, `evidence --action ingest --format xiryu` exits `0`:
  `[evidence:ingest] records=11 distinct_symbols=8 | xiryu=11`
- `evidence --action summary --json --db /tmp/xiryu-366-cg.db` promotes `scripts/api_audit/evidence.py::{classify,decide,facts}` to `tier: "unbounded_proof"` with `evidence_kinds: ["xiryu"]`. (`SymbolAssurance` in `codegraphen v0.17.0` does **not** carry `review_status`.)
- Inspecting `hg_evidence` directly shows `rows: 11`, `review_statuses: ["unreviewed"]`, and the exact `witness_json` key set:
  `['bound_steps', 'code_refs', 'contract', 'domain', 'kernel_certified', 'matched_ref', 'review_status', 'schema', 'scope_kind', 'spec', 'spec_sha256', 'status', 'surface', 'target_code_sha256', 'target_file_norm_sha256', 'target_symbol_sha256']`.

### Known consumer limitations in `codegraphen 0.17.0`

> **`codegraphen 0.17.0` accepts `xiryu-contract-evidence/v1` without error (exit `0`), but silently drops `grounding` and several bridge fields from `hg_evidence.witness_json`.**

Observed comparison on `hg_evidence.witness_json` (11/11 rows verified, plus `codegraphen v0.17.0` serializer `src/xiryu_contract.rs:55–135`, `src/xiryu.rs:60–115`):

- **Retained:** `schema`, `surface`, `domain`, `spec`, `status` (normalized via `merge_worst_contract_status`), `spec_sha256`, `scope_kind`, `bound_steps`, `kernel_certified`, `code_refs`, `matched_ref`, `contract`, `review_status`, plus consumer-computed `target_code_sha256`, `target_file_norm_sha256`, `target_symbol_sha256`.
- **Retained only when non-null strings** (omitted from serialized JSON when absent or `null`, hence absent from the 11-row root run without `--base-ref` or `trace_check`): `diff_status`, `judgment_status`, `trace_check_status`.
- **Silently dropped (absent from `witness_json` even when populated in input):** `grounding` (`model_mutation_audited`, `runtime_grounding`, `extraction_verified`), `exit_code`, `meta_status`, `conformance_status`, `extracted_source_status`, `frontend_plugin` / `external_frontend` / `native_domain` / `proof_bundle` metadata, `shared_frontend`, `stages`, and `assumptions[]`.

Consumers that require `grounding`, stage provenance, plugin metadata, or trust assumptions **must retain the original `xiryu-contract-evidence/v1` (or `xiryu-evidence/v1`) envelope** alongside the store. External persistence and verifier-agnostic promotion are tracked in `CAPHTECH/codegraphen#1`.

### Follow-up with codegraphen 0.20.0

The [payment replay](../research/evidence-retention/README.md) compares contract
reports and envelopes from xiryu 0.15.0 with the stored witness for one function.
The model-only pass and the pass with live conformance produced identical
`witness_json` objects. A failed implementation check yielded `VIOLATION` with
`kernel_certified=true` and `scope_kind=unbounded_proof` still present. Those
fields describe the model proof. The failing replay covers a finite Plan.

Keep the report, original envelope and Plan for the same revision. Read individual
check statuses and assumptions there. In this run, omitting execution permission
exited 2 before producing an envelope. A spec-only edit triggered `stale_verification_evidence`. Both an implementation-only change to the retry limit and a harmless
parenthesis edit triggered `asymmetric_contract_drift`. Use the warning to select
a check, then replay the current implementation to decide the case.

## 4. Root `xiryu-contract.toml` `[contract.meta]` Dogfooding Status

`[contract.meta]` is enabled **without waivers** only on the two root contracts that currently pass `xiryu meta` cleanly with exit `0`:

| Contract | Surface | `[contract.meta]` in root manifest | Observed `xiryu meta` result |
| --- | --- | --- | --- |
| `api_audit_evidence` | `workflow` | Enabled (no waivers) | exit `0` (`caught=13, survived=0, vacuous=0, inconclusive=0`) |
| `selftest_v014_sql_migration_safe` | `sql_migration` (Tier 2 native) | Enabled (no waivers) | exit `0` (`KILLED=2`: `drop_concurrently_L30`, `drop_not_valid_L35`) |
| `api_audit_arguments` | `workflow` | Not enabled yet | exit `1` (`caught=4, survived=6`: `form_unknown` ×3, `value_unknown` ×3) |
| `selftest_v014_pipeline_sequence` | `pipeline_sequence.toml` | Not enabled yet | exit `1` (`caught=0, survived=29, inconclusive=6`, filtered `synthetic=2`) |
| `selftest_v014_tier2_plugin_contract` | `tier2_plugin_contract.toml` | Not enabled yet | exit `1` (`caught=0, survived=12`) |
| `selftest_v014_vspec_plugin_tier2` | `tier2.toml` (Tier 2 plugin) | Not enabled yet | exit `1` (`SURVIVED=5`: `act_ok`, `act_fail`, `act_bad_proof`, `act_truncated`, `act_mismatch`) |

No blanket `allow_survived` waivers were added to the remaining four contracts; they remain pending spec tightening or explicit per-label review.
