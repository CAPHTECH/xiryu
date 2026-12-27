---
name: xiryu
description: "Review code, tests and DSFL for missing cases, observations or requirements (レビューして、見落としはない？、テストは十分？、要求仕様に不足はない？、不具合の検出力を改善して). Check whether a PR, rollout/deploy plan, Terraform/K8s/Docker Compose config, SQL migration, RBAC/auth policy, approval workflow, payment/retry/saga/state machine, or spec change is safe for production — catching race conditions, interleavings, deadlocks, livelocks, privilege bypass, quorum loss, split security groups, double execution, or zero-downtime DB migration locks before merging (「このPR・マイグレーション・Terraform・K8s設定が本番で壊れないか確認して」「デッドロック・競合・抜け道・エッジケースがないか検証して」「仕様変更の影響を調べて」). Powered by xiryu (犀龍) formal verification and theorem proving: bmc/k-induction, ltl/ltl_complete, structure, refine, diff, capability, ambiguity, judgment, distinguish, conformance, meta, guard, prove, domain extract, sql_migration / domain sql-extract, DSFLs, and interpreting VERIFIED/VIOLATION/Assurance without overclaiming."
---

# xiryu (犀龍)

Start with the **standard workflows** ([requirements-first small DSFLs](references/requirements-first.md), `guard`, and `trace check --domain` / fixed `conformance --plan` / existing-oracle differential checks) grounded in the [adoption guidance](../../docs/dsfl-adoption.ja.md). Keep exploratory test/spec adequacy reviews ([adequacy-review.md](references/adequacy-review.md)) and research-derived `xiryu test *` commands ([test-plans.md](references/test-plans.md)) optional rather than default CI gates. For quality reviews of xiryu itself, use [xiryu-qa](../xiryu-qa/SKILL.md) to compare revisions and assess release readiness.

When someone is new to xiryu or asks how to read a model or a result, point them to the website ([English](https://caphtech.github.io/xiryu/), [日本語](https://caphtech.github.io/xiryu/ja/)). It explains, line by line, a rolling deploy and a double charge (`check --domain cluster` / `workflow`: `VIOLATION` exit 1 before the fix, `VERIFIED` exit 0 after it) and a published database port (`guard compose`: `FAIL` exit 1). For security workflows, layer-by-layer tool division, OAuth Mix-up, multi-hop AWS IAM, OpenAPI auth overrides, auditability, and the 18-case evaluation (including blind spots), point them to the dedicated security pages ([English](https://caphtech.github.io/xiryu/security/), [日本語](https://caphtech.github.io/xiryu/ja/security/)). The outputs there are recorded runs of the release named on the page. They say nothing about the user's own design: run the check on that and quote its `Scope:` line.

xiryu unifies **five language surfaces** around two minimal, zero-dependency Rust TCB kernels (`xiryu-kernel`, watched RUP/DRAT checker, and `xiryu-tt`, dependent-type checker):
1. **Core `.xry`**: narrow-waist finite-state transition IR and direct spec language (`bmc`, `induction`, `ltl`, `ltl_complete`), solved by CaDiCaL with every UNSAT proof certified by `xiryu-kernel` (audited with `check`, `meta`, and `structure`).
2. **Declarative DSFLs (`.toml` + `.dsl` — Standard Recommended)**: zero-Python high-level domain layer (`workflow`, `state_machine`, `protocol`, `security_protocol`, `cluster`, `config_policy`, `db_migration`, or custom `.toml`), parsed by `xiryu-decl-ir` and lowered independently by `xiryu-decl-xry` and `xiryu-decl-semantics`. Supports opt-in named `sequence <name> { step <label>: ... }` blocks (`[features] sequences = true`) with step-name `enum` PCs (`<name>.pc`), reusable `[steps.<macro>]` multi-step expansion macros (`apply <call_label>: <macro>(<args>)`, `domain check` `VERIFIED <-> VIOLATION` observability gate, `meta` `step_macro:<seq>:<call_label>` grouping + `--include-synthetic` filtering, and sequence-step reachability), independent Path A/B 1-step DRAT TV, and fail-closed syntax/limit checks (see [references/domain-dsl.md](references/domain-dsl.md)). The native engine checks one-step equivalence with DRAT and cross-checks the result with explicit search. For security modeling (Fail-Open, TTL replay, post-compromise revocation, explicit vs. implicit info-flow limits, and threat checklist), read [references/security-modeling.md](references/security-modeling.md).
3. **Custom Python DSFLs (`domains/<name>/`, `domain_engine.py` — Canonical Reference / Escape Hatch)**: free-form domain syntax (shipped: `domains/approval_flow/` `.aflow` and `domains/sql_migration/` `.sqlm` paired with `domain sql-extract` for real PostgreSQL/MySQL `migrations/*.sql`, showcase specs in `examples/db/` and `examples/approval_flow/`) backed by an independent `reference.py` (`evaluate()` + `semantics()`) + 1-step DRAT TV; prefer declarative `workflow` / `.toml` DSFLs for standard project workflows.
4. **Refinement (`map.txt` / `refine`)**: stuttering safety simulation between two `.xry` or declarative `.dsl` (`--domain` / `--design-domain` / `--req-domain`) specs, certified via DRAT by `xiryu-kernel` (e.g. `examples/api/payment_v2_design.dsl` -> `examples/api/payment_v1_req.dsl`).
5. **Dependent-Type `.xrytt` (`prove`)**: standalone unbounded $\forall n \in \mathbb{N}$ inductive proofs (`NatRec`, `EqRec`, e.g. `examples/tt_universal/universal_invariants.xrytt`) **and** an active proof bridge (`prove --equiv` / `--implies [--nat-var NAME=LO..HI ...] [--domain ...] [--name ...] [-o OUT.xrytt]` via `xiryu-forge-rs/src/tt_bridge.rs`, plus `examples/poc_tt_bridge/macro_laws.xrytt`) machine-checking propositional boolean, bounded-`Nat` arithmetic under explicit `LO <= x <= HI` range premises, and declarative macro laws in `xiryu-tt`.

For patch impact, update ordering, simulated incident replay, cross-domain safety,
contract reuse or fair recovery, read [Patch analysis and composition](references/patch-analysis.md).
These Rust examples require a checkout. Report their individual verdicts separately from CLI results.

Use xiryu to find counterexamples and back claims with a mechanical checker result instead of your own reasoning.

## Positioning & when NOT to use xiryu

xiryu complements — rather than replaces — language-integrated verification, independent spec/policy languages, and existing linters. See [adoption guidance](../../docs/dsfl-adoption.ja.md) and the repository README for the single source of truth and empirical evidence:

- **vs. language-integrated verification (e.g., Blood, Rattle, Verus):** xiryu decouples formal checks from runtime choice (V8 / Swift / JVM / Python / Go / DB / infra). Leave memory safety, bounds checks, ownership, and single-function pure logic to the language and unit tests; invoke xiryu outside the language (infra/DB/ops) and at multi-runtime contract boundaries.
- **vs. independent spec / policy languages (e.g., Quint, FizzBee, P 3.0, Cedar):** dedicated ecosystems excel at protocol simulation or runtime policy evaluation. xiryu combines zero-dependency minimal proof kernels (`xiryu-kernel` DRAT / `xiryu-tt`), two-path 1-step translation validation on declarative DSFLs, mandatory `Scope` / `unmodeled` disclosure, a spec-health & change-audit suite (`ambiguity`, `capability`, `judgment`, `diff`, `structure`, `meta`), and an optional loose `codegraphen` bridge ([diff.md](references/diff.md)).
- **vs. existing linters / scanners (e.g., Checkov, Trivy, OPA, Squawk):** `xiryu guard` does not compete on single-resource syntax lint rule counts or CVE coverage; it checks multi-resource composition (e.g., split SG CIDR unions) and concurrent rollout interaction bugs (e.g., zero-downtime SQL migrations), reporting unmodeled/unread inputs fail-closed.

Do **not** recommend DSFL modeling for plain calculations/conversions, stateless transforms, cases with an existing reference oracle, memory-safety/bounds checks, broad single-resource lint/CVE scanning, or runtime authz evaluation — and never claim DSFL catches more defects than a careful plain-text checklist on a single prose spec (two blind comparisons reached the ceiling with no established difference) or replaces tests and independent review. For security tasks, the reproducible 18-case evaluation ([`research/security-eval/README.md`](../../research/security-eval/README.md)) confirmed `9/9` defect detection, `2/2` fail-closed refusals, and `0/4` benign false alarms across M1–M3, while explicitly demonstrating `3/3` blind spots (`exit 0`): implicit timing/error side channels, SAST/taint strings (delegate SQLi/XSS/secrets to CodeQL/Semgrep), and unlogged bypasses (pair with WORM logs, mandatory proxies, and `trace attest`).

## When to trigger automatically (plain-language requests)

Users do not need to mention xiryu, SAT, LTL, or CLI flags. When someone asks any of the questions below, run the matching check behind the scenes and report the verified result, counterexample, and exact scope:

### Standard workflows (recommended first)

| Plain-language request | What to run |
| :--- | :--- |
| "Pin down the requirements before we build this" / 「作る前に要求を固めたい」「実装前に決めておくことはない？」「この機能を設計して実装して」 | For changes with state, operation order, permissions, retries or interruption, [settle requirements first](references/requirements-first.md). List the cases, model only the documented promises, ask the user about open outcomes, then implement. Skip modeling for plain calculations, stateless logic, or when an existing implementation is the oracle. |
| "Is this Terraform plan / K8s manifest / K8s RBAC / AWS IAM / Docker Compose / OpenAPI spec safe for prod?" / 「この Terraform・K8s・RBAC・IAM・Compose・OpenAPI 設定で公開事故・多段権限昇格・認証漏れ・設定ミスない？」 | `guard terraform\|k8s\|k8s_rbac\|aws_iam\|compose\|openapi` (or `domain extract` + `check --domain config_policy`) |
| "Is this PostgreSQL / MySQL migration safe for zero-downtime deploy?" / 「この DB マイグレーション、本番でロック事故起きない？」 | `guard postgres\|mysql`, `domain sql-extract` + `check --domain sql_migration`, or `check --domain db_migration` (design-level expand-contract models without `.sql` files) |
| "Can this rolling deploy / approval flow / saga / retry logic lose quorum, double-execute, bypass permissions, or deadlock?" / 「このフロー・デプロイ・権限設計に抜け道や競合・デッドロックない？」 | `check --domain cluster\|workflow\|protocol\|state_machine` + `meta` + `structure` (and `refine` to check a design against high-level requirements) |
| "What behavior changed between v1 and v2 of this spec or policy?" / 「v1 と v2 の仕様変更で意図しない挙動差はない？」 | `diff` + `judgment` |
| "Are there ambiguous edge cases or conflicting requirements?" / 「この要件に曖昧な箇所やエッジケースない？」 | `ambiguity` + `capability` |
| "Does our actual implementation match the spec or an existing implementation?" / 「実装がこの仕様どおり動くか確かめて」「旧版や標準ライブラリと同じ結果になるか」 | `trace check --domain`, fixed `conformance --plan`, or [differential comparison against an existing implementation](references/adequacy-review.md#compare-with-an-existing-implementation) |
| "Check AI agent tool permissions, human approval, retry bounds, or tool-call audit logs" / 「AI エージェントのツール権限・人間承認・リトライ・監査ログを検証して」 | `check --domain workflow\|state_machine`, `capability`, `structure`, and `trace check --map` — see [AI agent operations pack](references/trace-check.md#ai-agent-operations-pack-examplesagent_ops) (does **not** prevent natural-language prompt injection) |
| "Gate this PR on spec health, behavioral drift, judgment baselines, and runtime logs" / 「仕様・変更ドリフト・判断台帳・ログをまとめて PR ゲートで検査したい」 | `contract check` ([contract-gate.md](references/contract-gate.md)) and `contract/action.yml` (catches judgment/spec/log drift; code-only edits outside logs need `codegraphen` or tests — see `#381` eval) |
| "Check code-level BOLA/IDOR, parallel TOCTOU races, or mock-trap unexecuted guards" / 「実装コードの認可抜け（BOLA/IDOR）・並行 TOCTOU・未実行ガードを検証したい」 | `conformance`, `trace check --map --require-action`, `trace attest --lcov --src-root`, and `contract check` ([security-modeling.md](references/security-modeling.md#code-level-logical-security-examplessecuritycode_logic), `examples/security/code_logic/`) |
| "Check multi-vendor Webhook order, OAuth Mix-up, Fail-Open, zombie PII, or key-rotation drift" / 「複数社 API 連携（Webhook 順序・OAuth Mix-up・Fail-Open・退会データ復活・鍵移行）を検証したい」 | `check`, `ambiguity`, `capability`, `compose`, `diff --allow`, and `judgment --baseline` ([security-modeling.md](references/security-modeling.md#multi-vendor-api-security-examplessecuritymulti_vendor), `examples/security/multi_vendor/`) |
| "Audit Break-glass ops, CI/CD release governance, policy tampering, or export a solver-free proof bundle" / 「Break-glass・CI/CD リリース統制・ポリシー改ざん防止・第三者監査向け Proof Bundle を用意したい」 | `contract check --evidence-out`, `judgment --baseline`, `trace check --map`, and `check --proof-bundle` / `--recheck-bundle` ([contract-gate.md](references/contract-gate.md#governance-policy-tampering-defense--proof-bundle-audit-examplessecuritygovernance), `examples/security/governance/`) |
| "Prove this algebraic / invariant law for all `n`" / 「この不変条件・法則を全ケースで証明して」 | `prove` |

### Exploratory / adequacy-review workflows (optional — not default CI gates)

Per the [adoption guidance](../../docs/dsfl-adoption.ja.md), do **not** write a DSFL model for plain calculations/conversions, stateless transforms, or when an existing reference implementation already serves as the oracle. Condition lists, reach checks, self-written models from the same prose document, and auto-inferred observation relations showed no established detection gain over ordinary tests — treat outputs from optional `xiryu test *` workflows strictly as hypotheses requiring replay and human confirmation, never as automatic pass/fail gates.

| Plain-language request | Reference guide |
| :--- | :--- |
| "Review this change for missed cases, incomplete requirements or weak tests" / 「レビューして」「見落としはない？」「テストは十分？」「要求仕様に不足はない？」 | [Adequacy review workflow](references/adequacy-review.md) — start with the affected contract and separate test, observation, and requirement gaps from defects. |
| "Compare reach, observations, ignored values, or overlapping cases" / 「到達情報」「検査していない値」「観測の食い違い」「組み合わせ検査」 | [Adequacy review sections](references/adequacy-review.md#compare-reach-and-detection) (also covers adapter evidence, failure reasons, ignored values, interacting requirements, and frozen probes). |
| "Inspect source gaps, mutation survivors, or PBT triage in depth" / 「ソース解析」「変異テスト」「PBT の反例収集」 | [Test plans and optional `xiryu test` tools](references/test-plans.md) (`test plan guide/compare/reduce`, `test source`, `test diagnose`, `test rank`, `test triage`, `test mutate`) and [recovery replay](references/recovery.md). |

## 0. Locate and prepare the install (do this first)

### Fast path: already installed (preferred — zero setup)

First check whether `xiryu` is already available on `PATH` or at `~/.local/bin/xiryu`:

```bash
command -v xiryu && xiryu --version
# Or, if ~/.local/bin is not yet on PATH:
test -x "$HOME/.local/bin/xiryu" && "$HOME/.local/bin/xiryu" --version
```

When `xiryu` is found, invoke `xiryu ...` directly — no `git clone`, no `cargo build`, and no separate CaDiCaL installation are needed. Since v0.9.0, every install (`install.sh`, `mise`, `install.ps1`) also carries the Python sources of the delegated commands (`domain check sql_migration` / `domain verify sql_migration`, `check --domain approval_flow`, `trace refine`, `trace attest`, `test source` / `mutate`, and the source review of `test rank`; `check --domain sql_migration` runs natively since Issue #425): they need Python 3.11+ but no checkout, and exit `2` naming Python when it is missing. Native `xiryu guard` runs config packs (`compose`, `k8s`, `terraform`, and since `v0.13.0` also `k8s_rbac`, `aws_iam`, `openapi`) with no Python required, and since `v0.12.0` also runs SQL packs (`postgres`, `mysql`, custom `sql_migration`) with no Python required (`v0.11.0` and earlier delegate SQL `guard` packs to Python 3.11+). With v0.8.1 and earlier, only `install.sh` sets up delegated commands (it clones the repository); elsewhere they exit `2` reporting that no checkout was found, so set `XIRYU_HOME` or reinstall. An install does not include the repository's `examples/`, `research/` or `selftest/`: the example blocks below that use them need a checkout.

### One-line bootstrap (if `xiryu` is not installed yet)

Only run a network installer if your environment allows network access and the user approves; otherwise ask the user to run the one-liner once:

- **Linux / macOS (Apple Silicon) — full native + delegated commands (incl. `sql_migration`) + skill:**
  `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --install-skill`
- **Binaries and Python sources without the skill setup (Linux, Apple Silicon macOS, Windows):**
  `mise use -g github:CAPHTECH/xiryu`
- **Native Windows:** `install.ps1 -Prebuilt -InstallSkill` (v0.8.1 and earlier: without `-InstallSkill`, then `gh skill install CAPHTECH/xiryu xiryu`)

On macOS, xiryu supports only Apple Silicon; run `install.sh` in a native arm64 shell to select the `darwin-aarch64` archive.

### Contributor / local checkout fallback

If working from a repository checkout (or when no prebuilt binary is installed), use `XIRYU_HOME` (the directory containing `xiryu-forge/delegate.py`). The native `xiryu` binary uses `$XIRYU_HOME` as the checkout when it contains `xiryu-forge/delegate.py` (otherwise `share/xiryu` next to the binary, then the nearest directory above the binary that does) for `domains/`, the declarative templates and the commands it delegates to `xiryu-forge/delegate.py`. Ask the user for the path if it is not set and `xiryu` is not on `PATH`.

```bash
# expect-exit: 0
# expect-stdout: [xiryu] Result: VERIFIED
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"   # the dir that contains xiryu-forge/delegate.py
(cd "$XIRYU/xiryu-kernel" && cargo build --release -q)         # builds target/release/ (debug builds also work)
(cd "$XIRYU/xiryu-forge-rs" && cargo build --release -q)       # the Rust forge: xiryu-forge/delegate.py requires it (no Python fallback)
[ -n "${XIRYU_CADICAL:-}" ] || command -v cadical              # CaDiCaL: $XIRYU_CADICAL, else `cadical` on PATH
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check "$XIRYU/examples/poc_approval/approval.xry"   # spec paths are relative to YOUR cwd
```

Shell variables do not carry over between separate shells (for example separate Bash tool calls), so every
example block below starts with the same `XIRYU=...` line and runs on its own with only `XIRYU_HOME` set; in a
command from the tables, `$XIRYU` means this checkout too.

`xiryu-forge/delegate.py` checks `XIRYU_KERNEL` / `XIRYU_TT` first, then selects the newer executable between `xiryu-kernel/target/release/` and `target/debug/` (the native `xiryu` binary from a release archive first uses the kernels next to itself; full order: README "Install → From source"). It also needs the Rust forge (`XIRYU_FORGE`, else the newer of `xiryu-forge-rs/target/release/xiryu-forge` and `target/debug/`); the Rust implementation is canonical and there is no pure-Python fallback. Missing tools give one line
`[xiryu] ERROR: ...` and exit 2 — see `references/troubleshooting.md`.

In the command tables below, `"$XIRYU/xiryu-forge-rs/target/release/xiryu"` denotes the `xiryu` binary; when `xiryu` is already on `PATH` (or at `~/.local/bin/xiryu`), invoke `xiryu` directly with the exact same arguments.

## Agent quick contract (compact output, exit codes, self-correction loop)

This block is checked against the implementation in CI (`tests/test_skill_contract.py`).

<!-- skill-contract:begin -->
Prioritize standard workflows first: small declarative DSFLs for requirements before implementing (`check`, `ambiguity`, `capability`, `judgment`, `diff`; [requirements-first.md](references/requirements-first.md)), CI `guard` packs, and implementation checks (`trace check --domain`, fixed `conformance --plan`, or differential comparison against an existing oracle). Skip DSFL modeling for plain calculations, stateless transforms, or when an existing reference implementation already serves as the oracle ([adoption guidance](../../docs/dsfl-adoption.ja.md)).

Exploratory `xiryu test` tools (`test plan guide/compare/reduce`, `test source`, `test diagnose`, `test rank`, `test triage`, `test mutate`), [`adequacy-review.md`](references/adequacy-review.md), and [`recovery.md`](references/recovery.md) are **optional** (not default CI gates). Read those reference guides only when explicitly auditing test or requirement gaps. Never auto-adopt generated requirements, never treat exit `3` holds or hypotheses as defects without replay and human review, and report remaining uncertainty and unknown denominators explicitly.

Pick the command by input. Native `xiryu` runs `trace check`, core and declarative `check`, and native Tier 2 `sql_migration` (`check --domain sql_migration`, Issue #425), including `--json` and `--json-out`, without Python. All `guard` packs (configuration `compose` / `k8s` / `terraform`, security packs `k8s_rbac` / `aws_iam` / `openapi` since `v0.13.0`, and SQL `postgres` / `mysql` / custom `sql_migration` since `v0.12.0`; `v0.11.0` and earlier need Python 3.11+ for SQL packs), `conformance`, `distinguish`, `test plan`, `test triage` and `test diagnose` run natively too. `test rank` is native but reviews the source with Python. Python DSFLs (`check --domain approval_flow`, `domain check`/`verify` for `sql_migration` and `approval_flow`), `test source`, `test mutate` and other `trace` subcommands use `xiryu-forge/delegate.py` and require Python 3.11+ (v0.8.1 and earlier: also a checkout in `XIRYU_HOME`). Without it they exit 2 and print no JSON.

| Input | Command |
| :--- | :--- |
| core `.xry` spec | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check [--json] [--json-out PATH] [--evidence] [--full-trace] SPEC.xry` |
| core `.xry` BMC proof bundle export | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --proof-bundle DIR [--json] [--json-out PATH] [--evidence] [--full-trace] SPEC.xry` |
| saved BMC proof bundle (solver-free kernel recheck) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --recheck-bundle --manifest-sha256 HEX [--kernel PATH] [--json] [--json-out PATH] [--evidence] BUNDLE_DIR [SPEC.xry]` |
| `.dsl` / `.sqlm` / `.aflow` + DSFL | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --domain NAME_OR_TOML [--json] [--json-out PATH] [--evidence] [--full-trace] SPEC` |
| interacting declarative DSFLs or Boolean components | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" compose [--depth N] [--max-tuples N] [--json] [--graph] [OLD] MODEL` |
| two versions of one declarative DSFL (or one SPEC under old vs new DSFL schemas) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" diff (--domain NAME_OR_TOML OLD NEW \| --old-domain OLD_D --new-domain NEW_D SPEC) [--allow FILE] [--depth N] [--max-states N] [--json]` |
| standalone positive capabilities & conditional enabledness on a declarative DSFL | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" capability (--domain NAME_OR_TOML \| --frontend-plugin MANIFEST) [--req FILE] [--capability SPEC] [--must-enable SPEC] [--depth N] [--max-states N] [--test-paths] [--json] SPEC` |
| single safety model (requirement ambiguity search) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" ambiguity [--domain NAME_OR_TOML] [--input-actions A,...] [--env-actions E,...] [--internal-actions I,...] --observe V,... [--compare-when EXPR] [--inputs A,... \| --depth N] [--max-internal-steps N] [--max-states N] [--max-findings N] [--json] SPEC` |
| saved human judgments on concrete examples (store, present, re-check, baseline tampering audit) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" judgment [--domain NAME_OR_TOML] --store FILE [--from-ambiguity FILE \| --from-diff FILE \| --present \| --decide ID] [--baseline FILE_OR_REF] [--allow-judgment-change] [--json] [SPEC]` |
| two deterministic models (or a `#4` `meta` mutant) under `obs.toml` + optional `#29` stdio replay | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" distinguish [--domain NAME_OR_TOML] (--compare OTHER \| --mutant ID \| --list-mutants) [--cmd CMD] [--json] SPEC [OBS]` |
| runtime trace or a `check` counterexample ([full states](references/trace-check.md)) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" trace check [--domain NAME_OR_TOML] [--json] [--map PATH] [--require-action ACTION] [--jsonl \| --from-cex] SPEC TRACE` |
| Compose / Kubernetes / K8s RBAC / AWS IAM / OpenAPI 3.x / Terraform plan JSON / SQL migrations in CI, with a data-only pack (`compose`, `k8s`, `k8s_rbac`, `aws_iam`, `openapi`, `terraform`, `postgres`, `mysql` or a `.toml`) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" guard [--json] [--json-out PATH] [--sarif PATH] [--waivers FILE] [--checks IDS] [--include GLOB] [--exclude GLOB] PACK [TARGET ...]` |
| PR contract gate (`xiryu-contract.toml`, schema `xiryu-contract/v1`: spec health + `diff` + `judgment --baseline` + mapped `trace check`) | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" contract check [--base-ref REF] [--json] [--json-out PATH] [--evidence-out PATH] [--sarif-out PATH] [--markdown-out PATH] [PATH]` |

Exit codes (quote the status, not just the code):

| Exit | `check` | `check --domain` | `trace check` | `guard` |
| :---: | :--- | :--- | :--- | :--- |
| 0 | `VERIFIED` | `VERIFIED` | `CONFORMS` | `PASS` |
| 1 | `VIOLATION` | `VIOLATION` | `PROPERTY_VIOLATED` | `FAIL` |
| 2 | `SPEC ERROR` / `ERROR` | `SPEC ERROR` / `ERROR` / `DOMAIN MISMATCH` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `ERROR` |
| 3 | `INCONCLUSIVE` / `VACUOUS` | `INCONCLUSIVE` / `VACUOUS` | - | `INCONCLUSIVE` |
| 4 | `REJECTED` | `REJECTED` | - | `REJECTED` |
| 5 | - | - | `INVALID_TRACE` | - |

`guard` exits with the maximum over its (unit, check) results; its column is the `[guard] Result:` line (a waived `VIOLATION` is 0, an expired waiver 1, `VACUOUS` 3, a selected file that was not read or a run that checked nothing 2).

Output contract:
- `domain sql-extract` rejects backfills that assign SQL `NULL` or the target column itself (exit 2), including nested parentheses and supported casts. See [SQL backfills](references/domain-dsl.md#sql-backfills) for the distinction between `NULL` and `'NULL'`.
- Native Tier 2 `VerifiedDomain` plugins (`xiryu-forge-rs/src/verified_domain_spec.rs`, `verified_domain_registry.rs`, Issue #423) lower raw domain source directly to `DeclarativeSpec`/.xry (Path A) and independently to `BSemantics` (Path B) and pass direct 1-step DRAT TV across `check`, `meta`, `refine`, `diff`, `structure`, `capability`, `ambiguity`, and `conformance`. `prove --domain <native>` rejects cleanly with exit 2 (`xiryu-tt` is not extended for domains). Tier 2 prints `native_domain+tv+explore`, `native_domain+tv`, or `none` (`INCONCLUSIVE`, exit 3: `bounded_ltl_beyond_bound` when explicit search finds a counterexample past `steps` in bounded `mode ltl`, or `explicit_budget` when explicit search truncates under `--require-reference`), sets `evidence.surface: "native_verified_domain"` and `evidence.native_domain`, never emits Tier 1 `external_frontend` (mixing Tier 1 and Tier 2 fails closed with `TIER CONFLICT`, exit 2), preserves `kernel_certified` (requiring `dsfl_translation.status == "checked"`), emits translator-side pipeline traces under `translator_trace` (without `-v` when `witness` is null, with no synthetic `step` counter, and never under `reference_witness`), writes `--emit-xry` only on `VERIFIED` / `VIOLATION`, and discloses residual Path A/B correlated-misreading risk in `unmodeled` (`native_domain_correlated_misreading_risk`). Built-in `sql_migration` (`.sqlm`) is registered in `default_verified_domain_registry()` (Issue #425) with zero Python required across all 8 commands (`domain check sql_migration` and `domain verify sql_migration` remain delegated to `domains/sql_migration/`).
- External stdio plugins (`--frontend-plugin MANIFEST.toml`, protocol `xiryu-frontend/v1`, zero external deps, Issue #426) let custom syntax run through `check`, `meta`, `refine`, `diff`, `structure`, `capability`, and `ambiguity` (`prove --frontend-plugin` rejects exit 2 without spawning). Plugins run **unsandboxed** and emit `[xiryu] WARNING: unsandboxed external stdio plugin execution (<role>): ...` on stderr before every spawn; isolate untrusted plugins externally (e.g., OS sandbox or external Wasm host wrapper). Tier 1 (`mode = "tier1"`, single `command`) discloses `external_frontend` and `frontend_plugin` (`lowering unproved`). Tier 2 (`mode = "tier2"`, distinct `translator` and `reference` executables) runs direct 1-step DRAT TV with zero single-path fallback, sets `surface: "native_verified_domain"` and `frontend_plugin.separate_executables: true`, emits translator-side pipeline traces under `translator_trace` (without `-v` when `witness` is null, and with no synthetic `step` counter), and fails closed with `DOMAIN MISMATCH` (exit 2) on Path A/B disagreement or limit/timeout/JSON/protocol violations (`4` on kernel rejection). `meta --frontend-plugin` returns exit `3` (`VACUOUS`/`INCONCLUSIVE`) or `4` (`REJECTED`) on non-`VERIFIED` base specs (matching `--domain`), and in Tier 2 rejects `--verify-mutants-tv`, `--auto-steps`, `--strict`, `--no-reachability`, and `--include-synthetic` (exit 2). See [`docs/frontend-plugin.en.md`](../../docs/frontend-plugin.en.md).
- Generated declarative `.dsl` specs may carry `#: x.meta.role: user|synthetic`, `#: x.meta.group: <token>`, and `#: x.frontend.origin: <token>` (`[A-Za-z0-9][A-Za-z0-9._:/-]*`; invalid values or duplicates fail closed with `ANNOTATION ERROR`, exit 2, on both `check --domain` and `meta --domain`). `meta --domain` excludes `synthetic` targets by default across weakening, property-strengthening, and liveness-support audits (pass `--include-synthetic` to include them), groups by `x.meta.group` with `#: src:` locations, and preserves `frontend_origins` even when all targets are synthetic. Any `x.frontend.origin` discloses a Tier 1 trusted boundary in `[xiryu] Assurance:`, `unmodeled`, optional `frontend_origins`, and `evidence.external_frontend` (`translation_validated: false`, assumption `"external_frontend_lowering_unproved"`) without altering `kernel_certified`. Handwritten `.dsl` specs without these keys are unaffected. See [Generated `.dsl` origin annotations](references/domain-dsl.md#generated-dsl-origin-and-synthetic-annotations).
- Every `check` verdict (core and `--domain`) ends with exactly one `[xiryu] Scope: <scope>; unmodeled: <unmodeled>` line. Quote it: the scope states the bound actually checked (`bounded: runs of <= N steps ...`, `unbounded: ...`, `one N-step run ...`) or starts with `not a proof` (INCONCLUSIVE / VACUOUS / REJECTED / no-verdict results / errors). With `--domain` a verdict's scope adds `evidence: ...` (translation-validated and/or cross-checked, matching the `[xiryu] Assurance:` line, which is unchanged) and `unmodeled` names the mistake that evidence cannot catch. `trace check` says `not a proof` in its Detail line and JSON `scope`.
- Counterexamples are diff-compressed by default: the trace title ends with `[diff: ...]`, Step 0 is the full state, later steps list only changed variables (`v` = became true, `!v` = became false, `v==x` = set, `(no change)` = stutter step). `--full-trace` prints every step in full. `trace check --from-cex` accepts both forms, and those of `check --domain` with the same `--domain`. `--domain` witnesses (domain terms) do the same with `field=value`: later steps show the transition and only the changed fields.
- `--json` prints one compact JSON line and nothing else on stdout. `check` (schema `xiryu-check/v1`): top-level keys `schema, exit_code, results`; every result has exactly the keys `spec, status, exit_code, mode, steps, phase, detail, scope, unmodeled, trace, violated, hint, error`. `trace` is null, `{kind, format, loop_start, initial, changes}` (`format` `diff`: apply each `changes` entry to the previous state) or `{kind, format, loop_start, states}` (`--full-trace`); `violated` lists the violated properties with their `#:` annotations (`id`, `doc_label` from `#: label:`, `ref`, `src`) or is null when not attributed; `hint` is a one-line next step. `trace check --json` (schema `xiryu-trace-check/v1`) is the same report as `--json-out` on one line; both end with the keys `scope, unmodeled`. `earlier_violation` is null or the property that an `INVALID_TRACE` broke before its invalid step (`first_bad_step, violated_properties`); with `--domain` the report also has `spec_domain` and `tv_obligations_checked`. `check --domain --json` (schema `xiryu-domain-check/v1`): top-level keys `schema, exit_code, domain, results`; every result has exactly the keys `spec, status, exit_code, mode, steps, phase, detail, assurance, scope, unmodeled, witness, translator_trace, hint, error`. `assurance` is the level of the `[xiryu] Assurance:` line; `witness` is null, `{title, format, loop_start, initial, changes}` (`diff`: each `changes` entry has the step fields and `set`, the changed state fields) or `{title, format, loop_start, steps}`; in a declarative DSFL an int or enum named like a step field (`step`, `transition`, `role`, `user`, `loop_start`, `action`) or `variables` is not a key of its own but stands in the state field `variables`, an object that `set` repeats whole when one of them changes; `translator_trace` (unconfirmed `.xry` trace, `trace` form, with no synthetic `step` counter) is null unless `-v` for `--domain` declarative/Python runs, or emitted without `-v` when `witness` is null (e.g., native Tier 2 `VerifiedDomain` and Tier 2 `--frontend-plugin` runs, which never populate `witness` from translator-side pipeline traces); in bounded `mode ltl`, when explicit search finds an infinite fair counterexample past `steps`, `status` is `INCONCLUSIVE` (`phase: "bounded_ltl_beyond_bound"`, `exit_code: 3`, `assurance: "none"`, evidence assumption `bounded_ltl_counterexample_beyond_bound`). `check --json-out PATH` writes the JSON and keeps the human output; if argparse refuses the command line (exit 2), a `check` report at PATH is removed so that no earlier report is left there. With `--evidence` (native `check` for core `.xry` and declarative `.toml` DSFLs only; requires `--json` or `--json-out`; Python DSFLs exit 2), each result adds `evidence` (schema `xiryu-evidence/v1`) distinguishing per-stage executed/checked evidence (`parsing`, `dsfl_translation`, `cnf_encoding`, `solver`, `explicit_search`) from unproved components, `shared_frontend` (`xiryu-decl-ir`), and Lean model theorem boundaries (`proves_rust_binary: false`), plus backward-compatible bridge metadata (`spec_sha256`, `scope_kind` in `unbounded_proof`/`bounded_check`/`single_trace`/`no_verdict`, `bound_steps`, fail-closed `kernel_certified`, and `code_refs` parsed from non-URL `#: src:` annotations as author-declared references rather than proof of code match; `scope` and `unmodeled` remain authoritative). Within `/v1` keys are only added, never removed or renamed. With `--proof-bundle DIR` on a native core `.xry` `mode bmc` `VERIFIED` run, `xiryu` exports exact spec/include bytes, every `bmc@0..=bmc@steps` CNF + DRAT pair, SHA-256 digests, and an atomic `manifest.json` (`schema: "xiryu-proof-bundle/v1"`), and under `--json` / `--json-out` adds `proof_bundle` (`schema, action, bundle_dir, manifest_sha256, spec_sha256, dependency_count, obligation_count, steps`, mirrored at `evidence.proof_bundle` under `--evidence`); normal `check` writes no bundle and non-`VERIFIED` runs leave no `manifest.json`. With `--recheck-bundle --manifest-sha256 HEX [--kernel PATH] BUNDLE_DIR [SPEC.xry]`, `xiryu` verifies the pinned manifest SHA-256, exact on-disk file inventory/completeness/digests (and optional live `SPEC.xry` + resolved `include`s), and re-checks every saved `(cnf, drat)` pair with `xiryu-kernel` only (without CaDiCaL: `0` `VERIFIED`, `4` `REJECTED`, `2` `ERROR`), adding `proof_bundle` (`schema, action, bundle_dir, manifest_sha256, spec_sha256, spec_matched_live_input, obligation_count, obligations_checked, drat_checked_obligations, rejected_obligations, steps, rechecked_by_kernel_only`) on verdict records and emitting `surface: "core_xry_proof_bundle"` (`cnf_encoding.status: "not_run"`) under `--evidence`; this establishes ONLY UNSAT of the saved CNF formulas under the pinned digest, not spec-to-CNF translation soundness, initial-state non-vacuity (`sanity` SAT check), or producer authenticity.
- `guard` prints one cause line and one `hint:` line per finding (no witness, so no `--full-trace`), then one `[xiryu] Scope:` line. Its verdict is per unit and per check, bounded, on the facts the pack's extractor read, under the pack's checks; the scope counts the selected units with a verdict on every applicable check and states every unit or file that has none (`no verdict: N unit(s) (...)`, `not applicable` units and files, `skipped`, `excluded`) and every waived violation; it starts with `not a proof` when no unit has a verdict. The built-in `k8s` pack enables `skip_unmodeled_kinds = true` (skipping `DaemonSet`, `Job`, `CronJob`, `Pod`, `HorizontalPodAutoscaler`, CRDs, etc. in mixed directories while always reporting them in `[guard] NOTE`, `Scope`, and `unmodeled`; unmodeled-only runs still exit 2 `nothing was checked`, and `domain extract k8s` remains fail-closed by default) and runs multi-resource interaction checks (`k8s.rolling-update-pdb`, `k8s.pdb-allows-disruption`, `k8s.ingress-service-backend`, `k8s.exposed-netpol-allow`, plus `k8s.no-nodeport`, `k8s.default-deny-ingress`, `k8s.pdb`). `guard --json` (schema `xiryu-guard/v1`): top-level keys `schema, exit_code, result, pack, scope, unmodeled, summary, waivers, notes, units, skipped, results, error`; every result has exactly the keys `unit, check, entity, status, exit_code, message, hint, location, waiver, expired_waiver`; every unit has exactly the keys `unit, files, files_not_applicable, files_skipped, outcome, exit_code` (`outcome`: `verdict`, `no_verdict` or `not_applicable`; `files_not_applicable`: files of the unit the extractor did not read; `files_skipped`: selected files in a directory unit's directory that were not read, which makes the unit `no_verdict`). `results` holds every (unit, check) result, `VERIFIED` and `NOT_APPLICABLE` included; `skipped` lists the selected files that were not read. `guard --json-out PATH` writes the JSON and keeps the human output. In GitHub Actions, `action.yml` also exposes optional newline-separated `include` (replaces pack default includes, e.g. `**/*.sql` for non-`migrations/` SQL layouts) and `exclude` inputs, rejecting any glob starting with `-` with exit 2.
- An output path that leads to a file the command reads is refused with exit 2 before anything is written (`check`, `meta`, `trace`, `guard`, `conformance`, `distinguish`, `forge`, `domain verify` / `extract` / `sql-extract`). This covers files named by `include` (also in a specification with errors) or by a domain's `extends`, and the files that `guard` or `sql-extract` finds in a directory. Any other existing file is replaced, and so is an earlier `guard` report. The files of a Python domain are not checked.
- Exit 2 with empty stdout is a CLI or input error: read the one `[xiryu] ... ERROR: ...` line on stderr. With `--json`, stdout still carries the JSON document (the failed spec's result has `status` `SPEC ERROR`/`ERROR` and a non-null `error`) and the stderr line is kept. `guard --json` differs: a unit that cannot be read or checked is a result in its JSON, but an invalid pack, waivers file or argument, a missing target or no selected input exits 2 with empty stdout (`--json-out PATH` then holds an error document with `result` `ERROR` and a non-null `error`).

Self-correction loop:
1. Run `check --json`; read `status`, `scope`, `hint`.
2. `VIOLATION`: read `violated` (`id`, `expr`) and the last `trace` step (`--domain`: the last `witness` step); decide whether the model or the requirement is wrong (never add `rule` / `assume` to hide it); fix; rerun with the same property. A `VERIFIED` from `mode ltl` / `ltl_complete` does not recheck a safety property (`forbid`, `invariant`, `quorum_ready`): those modes refuse it, so check it in a `bmc` / `induction` spec with the same actions. To test the implementation, replay the run there and feed the trace to `trace check` (`--domain` for a `.dsl`; exit 1 = still violated, 5 = not a run of the spec).
3. `INCONCLUSIVE`: induction: add a helper `invariant` that excludes the CTI's Step 0, or `--auto-steps`; ltl_complete: raise `steps`.
4. `VACUOUS`: fix the contradictory `init` / `rule` / `assume` or fairness; nothing was verified.
5. `VERIFIED`: report `scope` and `unmodeled` verbatim (a `bounded:` scope is "up to N steps", not a proof).
6. `DOMAIN MISMATCH` (exit 2, `--domain`): the DSFL's two implementations disagree; report it, there is no verdict either way.
7. After 3 failed fixes of the same property, stop and report the remaining counterexample instead of weakening the spec.
8. `guard`: read `result` and `scope`, then each `results` entry whose `status` is not `VERIFIED` / `NOT_APPLICABLE` (`message`, `hint`, `location`). Fix the input or narrow the targets; never waive an `ERROR` (only a `VIOLATION` can be waived, with a reason). Report `scope` verbatim: `PASS` covers only the units it counts as having a verdict.

```bash
# expect-exit: 1
# expect-stdout: [xiryu] Scope: one fair 4-step lasso in the model
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check "$XIRYU/examples/poc_ltl/liveness_approval.xry"
```

```bash
# expect-exit: 0
# expect-stdout: [xiryu] Scope: bounded: runs of <= 3 steps from init
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check "$XIRYU/examples/poc_approval/approval.xry"
```

```bash
# expect-exit: 1
# expect-json: xiryu-check/v1
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --json "$XIRYU/examples/poc_ltl/liveness_approval.xry"
```

```bash
# expect-exit: 1
# expect-stdout: evidence: the lowered .xry passed 1-step translation validation
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --domain "$XIRYU/examples/declarative/order_flow.toml" "$XIRYU/examples/declarative/order_unsafe.dsl"
```

```bash
# expect-exit: 1
# expect-json: xiryu-domain-check/v1
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --json --domain "$XIRYU/examples/declarative/order_flow.toml" "$XIRYU/examples/declarative/order_unsafe.dsl"
```

```bash
# expect-exit: 0
# expect-json: xiryu-domain-check/v1
# expect-stdout: "xiryu-evidence/v1"
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --json --evidence --domain "$XIRYU/examples/declarative/order_flow.toml" "$XIRYU/examples/declarative/order_safe.dsl"
```

```bash
# expect-exit: 0
# expect-json: xiryu-check/v1
# expect-stdout: "unsat_drat_kernel_rechecked"
set -e
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check --proof-bundle "$tmp/bundle" "$XIRYU/examples/poc_approval/approval.xry" > /dev/null
sha=$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$tmp/bundle/manifest.json")
(cd "$tmp" && PATH="" XIRYU_CADICAL=/nonexistent "$XIRYU/xiryu-forge-rs/target/release/xiryu" check --recheck-bundle --manifest-sha256 "$sha" --kernel "$XIRYU/xiryu-kernel/target/release/xiryu-kernel" --json --evidence "$tmp/bundle")
```

```bash
# expect-exit: 1
# expect-stdout: [xiryu] Scope: guard pack compose (2 check(s)), per unit, each check bounded at steps 0 (bmc)
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" guard compose "$XIRYU/examples/guard/compose_unsafe" "$XIRYU/examples/guard/compose_safe"
```

```bash
# expect-exit: 1
# expect-json: xiryu-guard/v1
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" guard --json compose "$XIRYU/examples/guard/compose_unsafe"
```

```bash
# expect-exit: 1
# expect-json: xiryu-trace-check/v1
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" check "$XIRYU/examples/poc_ltl/liveness_approval.xry" > cex.txt
"$XIRYU/xiryu-forge-rs/target/release/xiryu" trace check --json --from-cex "$XIRYU/examples/poc_ltl/liveness_approval.xry" cex.txt
```

```bash
# expect-exit: 5
# expect-stdout: action `pay` guard is false at step 2
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" trace check --domain state_machine --jsonl "$XIRYU/examples/trace_refine/approval.dsl" "$XIRYU/examples/trace_check/approval_not_audited.jsonl"
```
For cross-component rules use [composition](references/composition.md). Combine declarative safety DSFLs (scalars plus finite `struct` / `map` / `rel` / `set` / `pool` cells and bounded nondeterministic actions up to 256 branches/step; `queue`/`bag` rejected) with TOML or JSON, with optional `external = ["owner.op", ...]` classification for partner/environment actions (omitted keeps `xiryu-compose/v1` unchanged). Inspect `delta.impact.first_divergence` for each regression. With one SAFE product use `--json --graph` to export reachable steps or `test plan generate --compose MODEL [--depth N] [--max-tuples N] --out DIR` to generate strict probes. Replay with protocol conformance before making implementation claims. `compose MODEL` checks one product and `compose OLD MODEL` compares two. Read both safety summaries and the delta in `xiryu-compose/v1`. State columns, integer ranges and enum labels must match before exploration. Generated probes preserve declared domains, including unreachable values. Read the plain verdict on the Result line and the explicit search scope separately. Exit 0 requires SAFE or MATCH, 1 signals CHANGED, BLOCKED or VIOLATION, 2 an error (incl. local import budgets: 4096 states, 100000 pairs, 4096 bad valuations, 256 branches/step), 3 incomplete search. Never infer liveness, DRAT product proof, or implementation conformance.

For `diff`, read [Version comparison and payment replay](references/diff.md).
Exit 0 gives `MATCH` (no finite execution difference) or `ALLOWED` (with `--allow FILE`:
only declared first-divergence changes matched, and `xiryu-kernel` accepted the DRAT proof
for out-of-scope differences). Exit 1 gives a shortest disallowed `REMOVED`, `ADDED` or
`CHANGED` witness (or in dual-domain mode `--old-domain OLD_D --new-domain NEW_D SPEC`,
`OLD_ONLY_ACCEPTED` / `NEW_ONLY_ACCEPTED` when only one schema accepts `SPEC`). Exit 2 means
error, unsupported input, `BOTH_REJECTED`, `TV_FAILED`, or `INCOMPARABLE` (never `MATCH`),
3 (`INCOMPLETE`) means a depth or state-budget cutoff stopped exploration, and 4 (`REJECTED`)
means `xiryu-kernel` refused a DRAT proof. Continuations after an allowed divergence, declaration
changes (`changes`), and properties/fairness are unchecked and never approved by `--allow`.
Check `unused_allowances` and never auto-widen allowances to make a check pass. `--json` emits
`xiryu-diff/v1` (with `old_spec_sha256`, `new_spec_sha256`, `affected_actions`,
`affected_vars`, `affected_properties`, and author-declared `code_refs` from
non-URL `#: src:` annotations for drift checks; adding `domain_comparison` in
dual-domain mode).
Translation validation checks each side's transitions even at `steps 0`. Use unambiguous
names for trace replay (see the guide above).

```bash
# expect-exit: 1
# expect-json: xiryu-diff/v1
set -e
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
old="$XIRYU/examples/api/payment_v2_design.dsl"
new=$(mktemp)
trap 'rm -f "$new"' EXIT
sed 's/auth_retries < 2/auth_retries < 1/' "$old" > "$new"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" diff --domain workflow --json "$old" "$new"
```

```bash
# expect-exit: 1
# expect-json: xiryu-diff/v1
# expect-stdout: "domain_comparison"
set -e
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
printf '[domain]\nname = "d_old"\nextends = "protocol"\n[exprs.step_ok]\nexpr = "n < 2"\n' > "$tmp/old.toml"
printf '[domain]\nname = "d_new"\nextends = "protocol"\n[exprs.step_ok]\nexpr = "n < 1"\n' > "$tmp/new.toml"
printf 'mode bmc\nsteps 2\nint n 0..3\ninit n == 0\naction inc: step_ok => next.n == n + 1\nforbid false\n' > "$tmp/spec.dsl"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" diff --old-domain "$tmp/old.toml" --new-domain "$tmp/new.toml" --json "$tmp/spec.dsl"
```

```bash
# expect-exit: 0
# expect-json: xiryu-diff/v1
set -e
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
old="$XIRYU/examples/api/payment_v2_design.dsl"
new=$(mktemp)
trap 'rm -f "$new"' EXIT
sed -e 's/auth_retries < 2/auth_retries < 1/' -e 's/auth_retries > 2/auth_retries > 1/' "$old" > "$new"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" diff --domain workflow --allow "$XIRYU/examples/api/payment_diff_allow.toml" --json "$old" "$new"
```

For `capability` and `must_enable`, read [Capability and conditional enabledness](references/capability.md).
Fix positive requirements independently of design guards/limits (never regenerate them from the design).
Exit 0 (`SATISFIED`) reports concrete replayed witnesses; exit 1 (`UNSATISFIED`) reports DRAT-certified
grounds / counterexamples; exit 2 is error/unsupported; exit 3 (`UNREACHABLE` / `INCOMPLETE`) explicitly
flags unreachable conditions or search cutoffs (never reported as impossible); exit 4 (`REJECTED`) means
`xiryu-kernel` refused a proof. `--json` emits `xiryu-capability/v1`. Model-level only: sequence existence
does not guarantee completion regardless of environment, and `trace refine` checks external runtime traces.

```bash
# expect-exit: 0
# expect-json: xiryu-capability/v1
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" capability --domain workflow --req "$XIRYU/examples/api/payment_v2_capabilities.txt" --json "$XIRYU/examples/api/payment_v2_design.dsl"
```

If two API paths promise the same effect, [compare their observations](references/ambiguity.md#compare-equivalent-api-paths) on fresh instances. Check whether a direct oracle also detects the difference on the same path.

For `ambiguity`, read [Requirement ambiguity pair search](references/ambiguity.md). Keep permission to run a sequence separate from external expectations for its effects. Record unchecked effects even when every modeled input has been visited. When effects agree but counts differ, try [paired continuations](references/ambiguity.md#follow-up-on-residual-counts). For synchronous callback APIs, compare [insertion timing](references/ambiguity.md#compare-insertion-timing) and inspect effects after the outer call returns. For [untested combinations](references/ambiguity.md#check-untested-combinations), check whether separately tested conditions can occur together. For [missing scenarios](references/ambiguity.md#review-missing-scenarios), distinguish absent actions, absent observations and unexecuted sequences. After adding a safety requirement, run `check` on the changed model and recheck independent positive capabilities. A violating execution can disappear from the ambiguity search while remaining reachable. [Check what observations distinguish](references/ambiguity.md#check-what-the-observations-distinguish) before treating equal totals as evidence about individual objects.
Exit 0 (`NO_DIVERGENCE`) covers only finite safety-satisfying executions within the checked external horizon or fixed `--inputs` (not uniqueness beyond the horizon or outside the model). Exit 1 (`DIVERGENT`) reports two replayed safety-satisfying executions with identical initial state and external inputs that diverge on `--observe` at aligned comparison points: **present this as decision material for humans, not automatically as a defect, and never silently constrain intentional nondeterminism**. Exit 2 means error or unsupported input, 3 (`UNEXECUTABLE` / `INCOMPLETE`) means no executable comparison-reaching run or a budget/internal-step cutoff. `--json` emits `xiryu-ambiguity/v1`.

```bash
# expect-exit: 1
# expect-json: xiryu-ambiguity/v1
set -e
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" ambiguity --domain workflow \
  --input-actions recv_payment_ok --internal-actions ship_order,dedup_ignore \
  --observe shipments --json "$XIRYU/examples/api/payment_webhook_ambiguity.dsl"
```

For `judgment`, read [Saving and re-checking explicit human judgments](references/judgment.md).
Present `diff` / `ambiguity` examples as stakeholder questions, save confirmed decisions in a version-controlled `xiryu-judgments/v1` store, and re-check them against future spec versions (with `--baseline` to catch simultaneous deletion/relaxation tampering). **`undecided` entries are NEVER treated as approved (exit 3 `UNDECIDED`)**; never generalize from a single example unless a human explicitly sets `--generalize all_states --when ...`; missing actions/fields/annotations (`STALE_REFERENCE`, exit 1) and unreachable preconditions (`UNREACHABLE`, exit 3) fail explicitly. `--json` emits `xiryu-judgment/v1`.

```bash
# expect-exit: 0
# expect-json: xiryu-judgment/v1
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" judgment --domain workflow \
  --store "$XIRYU/examples/api/payment_v2.judgments.json" --json "$XIRYU/examples/api/payment_v2_design.dsl"
```

For **implementation checks** (standard): replay fixed serial plans with `conformance --domain workflow SPEC OBS --plan FILE --cmd CMD --check-properties --json` (exit `0` covers driven observations only, `1` violation incl. `ENABLED_REJECTED` under `--require-enabled`, `2` error, `3` incomplete or missing `--require-action-coverage`, `5` invalid projection; keep refusal cases in a separate plan). Use `--pbt DIR --seed S --episodes N --depth K` for stateful random exploration (pass `0` covers sampled observations only; replay confirmed `regression.json` with `--plan`). Framework SDKs exist for pytest, Vitest, Jest, cargo test, Swift Testing, JUnit 5 and Go ([SDK guide](references/test-plans.md#framework-sdks)).

For **optional / exploratory analysis** (not default CI gates): use [`meta --obs obs.toml --json-out report.json`](references/distinguish.md#classify-meta-survivors) to classify weakening survivors, [`xiryu test plan / source / diagnose / rank / triage / mutate`](references/test-plans.md) for gap/mutation/PBT workflows, and [`adequacy-review.md`](references/adequacy-review.md) for structured review loops. For xiryu self-tests in a checkout, run `python3 -B tests/run_tests.py -p 'test_selftest*.py'`. Treat suggestions as hypotheses requiring replay and human review.

For `distinguish` and declarative `conformance --domain`, read [Observational distinguishing sequences and stdio replay](references/distinguish.md).
Exit 0 (`DISTINGUISHED` / `MUTANTS_LISTED`) reports a shortest distinguishing sequence (and with `--cmd`, `MATCHES_LEFT` or `MATCHES_RIGHT`), exit 1 (`REPLAY_MISMATCH`) means the implementation disagreed with both models, exit 2 means input/model/TV/protocol error, exit 3 (`NO_DIFFERENCE` / `INCOMPLETE`) means no difference within horizon or current `obs.toml` / drivable actions (never full equivalence; includes `PROPERTY_ONLY_MUTATION`, `HIDDEN_ONLY_DIFFERENCE`, `UNDRIVEN_ENV_ONLY`), and exit 5 (`INVALID_TRACE`) means an `obs.toml` projection failure. `--json` emits `xiryu-distinguish/v1`, separating `model`, `replay.measured`, `exact_observation` (`REJECTION_GUARD_TRUE`, matching serial `trace refine`), and `conformance_semantics` (per-step rejection with unchanged state allowed + `NEVER_APPLIED`).

```bash
# expect-exit: 0
# expect-json: xiryu-distinguish/v1
set -e
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" distinguish --json --mutant M1 \
  --cmd "python3 $XIRYU/examples/conformance/booking_impl.py correct" \
  "$XIRYU/examples/conformance/booking.xry" "$XIRYU/examples/conformance/obs.toml"
```

<!-- skill-contract:end -->

## 1. Commands

| Command | Purpose |
| :--- | :--- |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check [--auto-steps [MAX]] [--domain NAME_OR_TOML] [--frontend-plugin MANIFEST] [--emit-xry PATH] [-v\|--verbose] [--no-cache] [--full-trace] [--json] [--json-out PATH] [--evidence] [--proof-bundle DIR] [--recheck-bundle] [--manifest-sha256 HEX] [--kernel PATH] [--reference-timeout S] [--reference-memory MiB] [--require-reference] <spec> [more ...]` | Verify specs (`.xry` directly, or via a Python DSFL under `domains/<name>/`, a declarative `.toml` schema path, `domains/<name>/domain.toml`, or built-in template `workflow` / `state_machine` / `protocol` / `cluster` / `config_policy` / `db_migration`). Python DSFLs run the acceptance gate (live or HMAC-cached unless `--no-cache`), check each spec with both the translator pipeline and `reference.py`, and prove the `.xry` 1-step equivalent to `semantics()`; gate failure or `DOMAIN MISMATCH` exits 2; reference over budget gives only a labelled 2-implementation verdict (`translator+semantics`), and only if TV passed and the spec is within the gate's size envelope (else `INCONCLUSIVE` exit 3, or exit 2 without TV); `--require-reference` refuses TV-only verdicts. Declarative `.toml` DSFLs lower through Path A (`.xry`) + Path B (`BSemantics`), run 1-step DRAT TV + explicit search across `bmc`/`induction`/`ltl`/`ltl_complete`. `--auto-steps` applies only to `induction` / `ltl_complete` (exit 2 on `mode bmc` domains such as `approval_flow` and `sql_migration`). `--full-trace` / `--json` / `--json-out` (see the agent contract above) also work with `--domain` (schema `xiryu-domain-check/v1`). Adding `--evidence` (requires `--json` or `--json-out`; native core `.xry` and declarative `.toml` only, Python DSFLs exit 2) attaches per-stage `xiryu-evidence/v1` trust assumptions and runtime evidence (plus `spec_sha256`, `scope_kind`, `bound_steps`, fail-closed `kernel_certified`, and author-declared `code_refs` from non-URL `#: src:` annotations) without changing verdicts or exit codes. Adding `--proof-bundle DIR` on a single core `.xry` `mode bmc` `VERIFIED` run exports exact spec/include bytes, every `bmc@0..=bmc@steps` CNF + DRAT pair, SHA-256 digests, and an atomic `manifest.json` (`xiryu-proof-bundle/v1`; non-`VERIFIED` runs leave no `manifest.json`). `--recheck-bundle --manifest-sha256 HEX [--kernel PATH] BUNDLE_DIR [SPEC.xry]` re-verifies a saved bundle's integrity and saved CNF/DRAT pairs with `xiryu-kernel` only (without CaDiCaL; `0` `VERIFIED`, `4` `REJECTED`, `2` `ERROR`), establishing only UNSAT of those saved CNFs under the pinned manifest digest |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" domain list / init / check / verify / new / extract / sql-extract` | Manage DSFLs: list domains & declarative templates, scaffold declarative `.toml` schemas (`domain init --template workflow\|state_machine\|protocol\|db_migration`), run acceptance/example gates (`domain check`), verify specs (`domain verify`), LLM-synthesize (`domain new`, or `domain new --declarative` for pure TOML), extract Compose/K8s/K8s RBAC/AWS IAM/OpenAPI/Terraform configs into `.dsl` (`domain extract`), or extract PostgreSQL/MySQL `migrations/*.sql` + optional `releases.toml`/`.json` into `.sqlm` (`domain sql-extract`) — see `references/domain-dsl.md` |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" meta [--depth N] <spec.xry>` or `"$XIRYU/xiryu-forge-rs/target/release/xiryu" meta --domain NAME_OR_TOML [--depth N \| --auto-steps [MAX]] [--jobs N] [--strict] [--verify-mutants-tv] [--no-reachability] [--include-synthetic] <spec.dsl>`; both forms also take `[--frontend-plugin MANIFEST] [--check-properties] [--traceability] [--json-out PATH] [--obs PATH] [--obs-depth N] [--obs-max-states N] [--check-liveness-support] [--check-reachability]` | With `--json-out`, use [`--obs obs.toml`](references/distinguish.md#classify-meta-survivors) to classify weakening survivors without changing the audit score or exit. Only closed searches establish observational equivalence for the chosen inputs and observations. Optional checks (both forms): `--check-properties` (alias `--strengthen-properties`) checks that each property is not trivial by strengthening it and checking that its antecedent is reachable (`# meta:allow-stronger` exempts a property); `--traceability` prints Constraint <-> Requirement traceability tables; `--json-out PATH` (alias `--traceability-json`) writes the meta and traceability report as JSON; `--check-liveness-support` (`ltl` / `ltl_complete` only, otherwise `ERROR` exit 2) disables each action guard in turn to check that it supports liveness; `--check-reachability` runs a DRAT-certified bounded action reachability check on `.xry` (with `--domain` the reachability pass runs by default, and combining it with `--no-reachability` is an `ERROR`). Mutation test: on `.xry`, delete each `rule`/`assume`/`trans`/fairness line and replace each `action` guard with `true` unless it is already the literal `true` (`--depth N`: BMC re-check on induction `INCONCLUSIVE`). With `--domain` (declarative `.toml` DSFLs and native Tier 2 `sql_migration`; `--frontend-plugin` also supported), runs Base Verification Gate (1-step DRAT TV + explicit cross-check; `--depth`/`--auto-steps` ignored in fixed-bound `bmc`/`ltl`), pre-mutation BFS reachability sanity pass (`DEAD STATE (within <steps> steps)` / `DEAD ACTION (within <steps> steps)` in `bmc`, `is unreachable` / `can never fire` otherwise; skip with `--no-reachability`), and parallel pre-expansion domain mutations respecting `[keywords]` and trailing `#` comments (`when`/`=>` guard drop & conjunct drops, `apply` effect invocations, `deny`/`assume`/`rule`/`fair*`/`kind="assume"` macro removal, extracted config flag flips & `cfg_*_replicas` decrement); excludes `#: x.meta.role: synthetic` targets by default unless `--include-synthetic` is passed, groups by `#: x.meta.group`, surfaces `#: src:`, and discloses `#: x.frontend.origin` Tier 1 trust boundaries |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" structure [--domain D] [--frontend-plugin MANIFEST] [--checks LIST] [--terminal EXPR] [--conserve INT_EXPR] [--monotone EXPR] [--symmetry V1:W1,...] [--actions ACT1,ACT2,...] [--max-states N] [--strict] <spec>` | Mathematical structural content auditor (`xiryu-forge-rs/src/cli/structure_audit.rs`, native only; `.xry`, declarative `.toml` DSFLs, native Tier 2 `sql_migration` (`.sqlm`), and `--frontend-plugin` with 1-step DRAT TV; other Python DSFLs such as `approval_flow` exit `2`: audit the `.xry` that `check --domain NAME --emit-xry out.xry SPEC` writes (after the gate and 1-step DRAT TV) with `structure out.xry`; plus DRAT vacuity check): DRAT-certifies 6 pillars — `coverage` (1-state guard partition + reachable BFS deadlocks over expanded states excluding `--terminal`), `determinism` (3-state intra-action + pairwise `DISJOINT`/`CONFLUENT OVERLAP`/`CONFLICT`), `idempotence` (`stutter: {action}({action}(s)) == {action}(s)` vs `dedup-guarded` vs `mixed stutter/dedup-guarded` vs `NON-IDEMPOTENT`), `commutativity` (5-state DRAT diamond + enablement symmetry: `COMMUTES (diamond + universal enablement, DRAT-certified)`, `COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)`, or `COMMUTES (DRAT diamond + reachable enablement)` vs `DIAMOND-SAFE (order-dependent enablement: ...)` — note symbolic `universal enablement` checks all states satisfying static `assume`/`rule` constraints including `[unreachable from init]` states (`invariant`/`forbid` do not constrain `structure`'s state space), so an unreachable order-dependent witness yields `DIAMOND-SAFE` and exits `1` under `--strict` unless excluded by `assume`/`rule` — vs `DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states=N)` vs `NON-COMMUTATIVE`; `> 16` actions require `--actions`), `scc` (iterative Tarjan SCC & terminal / non-initial absorbing `TRAP SCC` such as irreversible `drop_column` `err_rw` traps, `--max-states` default `50000`), and repeatable 1-step inductive DRAT obligations `--conserve`, `--monotone`, `--symmetry` (incl. `pool[i]:pool[j]`, record-map `u[k1]:u[k2]`, and struct/map field pairs) |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" compose [--depth N] [--max-tuples N] [--json] [--graph] [OLD] MODEL` | Check cross-component safety and required actions, or compare two reachable products. [Composition](references/composition.md) |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" diff (--domain NAME_OR_TOML OLD NEW \| --frontend-plugin MANIFEST OLD NEW \| --old-domain NAME_OR_TOML --new-domain NAME_OR_TOML SPEC) [--allow FILE] [--depth N] [--max-states N] [--json]` | Find the shortest disallowed execution difference from legal initial states between `OLD` and `NEW` under one declarative domain, or compare how `--old-domain` and `--new-domain` interpret one fixed `SPEC` (reporting `OLD_ONLY_ACCEPTED`/`NEW_ONLY_ACCEPTED` on acceptance differences, `BOTH_REJECTED`/`TV_FAILED`/`INCOMPARABLE` on exit `2` rather than `MATCH`, and reusing finite explicit exploration + witness replay when comparable); with repeatable `--allow FILE` (`xiryu-diff-allow/v1`), exempt declared first-divergence `removed`/`added` transitions (without modifying `assume`) and DRAT-certify absence of out-of-scope first divergences. See [diff](references/diff.md). |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" capability (--domain NAME_OR_TOML \| --frontend-plugin MANIFEST) [--req FILE] [--capability SPEC] [--must-enable SPEC] [--depth N] [--max-states N] [--test-paths] [--json] SPEC` | Check standalone action-sequence reachability (`capability`) and universal conditional action enabledness (`must_enable`) on a declarative DSFL model. See [capability](references/capability.md). |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" ambiguity [--domain NAME_OR_TOML \| --frontend-plugin MANIFEST] [--input-actions ACT1,ACT2,...] [--env-actions ACT1,ACT2,...] [--internal-actions ACT1,ACT2,...] --observe VAR1,VAR2,... [--compare-when EXPR] [--inputs ACT1,ACT2,... \| --depth N] [--max-internal-steps N] [--max-states N] [--max-findings N] [--json] SPEC` | Search a single finite-state safety model (`.xry` or declarative `.toml` DSFL with 1-step DRAT TV) for two safety-satisfying executions sharing identical initial state and external (`input`/`env`) sequence that diverge on `--observe` at aligned comparison points (internal quiescence or `--compare-when`). With `--max-findings N` (`1..=64`), collect multiple distinct divergences as stakeholder question cards for `judgment --from-ambiguity`. Present `DIVERGENT` as decision material for humans, never silently constraining intentional nondeterminism. See [ambiguity](references/ambiguity.md). |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" judgment [--domain NAME_OR_TOML] --store FILE [--from-ambiguity FILE \| --from-diff FILE \| --present \| --decide ID] [--spec SPEC_PATH] [--outcome permitted\|forbidden\|capability\|must_enable\|undecided] [--choice ID] [--expr EXPR] [--expr-kind forbid\|invariant] [--capability SPEC] [--must-enable SPEC] [--generalize exact\|all_states] [--when EXPR] [--annotation-id ID] [--decided-by WHO] [--rationale TEXT] [--title TEXT] [--create] [--baseline FILE_OR_REF] [--spec-baseline FILE_OR_REF] [--allow-judgment-change] [--depth N] [--max-states N] [--json] [SPEC]` | Present concrete `diff`/`ambiguity` examples to stakeholders, store explicit human decisions (`xiryu-judgments/v1`), re-check them against future spec changes (reporting collided judgment + change + witness, flagging missing actions/fields/annotations and unreachable preconditions, never treating `undecided` as approved), and detect simultaneous baseline judgment deletion/relaxation tampering via `--baseline`. See [judgment](references/judgment.md). |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" distinguish [--domain NAME_OR_TOML] (--compare OTHER \| --mutant ID \| --list-mutants) [--depth N] [--max-states N] [--env ACTIONS] [--cmd CMD] [--timeout SECONDS] [--no-check-init] [--trace-out PATH] [--json-out PATH] [--json] SPEC [OBS]` | Find a shortest input sequence observationally distinguishing two finite deterministic models (or an existing `#4` `meta` mutation) under `obs.toml`, suggest hidden observations / undriven `env` actions when indistinguishable, and optionally replay via `#29` `xiryu-stdio/v1`. See [distinguish](references/distinguish.md). |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" refine [--domain D] [--frontend-plugin MANIFEST] [--design-domain D1] [--req-domain D2] [--check-deadlock-free [--terminal EXPR ...] [--max-states N]] [--check-liveness [--liveness-steps N]] <design> <requirements> <map.txt>` | Check stuttering safety refinement between `.xry` or declarative `.dsl` specs (pure `.xry`, both declarative, or mixed `.dsl` <-> `.xry`; runs 1-step DRAT TV on declarative specs first and formats counterexamples with domain labels; Python DSFLs exit `2`; see `docs/refinement.en.md`). `--check-deadlock-free` (alias `--check-enabledness`) also checks that every legal design state that is not terminal has a valid successor (DRAT-certified CEGAR; `--terminal EXPR`, repeatable and OR-ed, marks intended terminal states; `--max-states N`, default 50000, bounds the CEGAR iterations, and running past it is an `ERROR` without a verdict); a dead state is `REFINEMENT VIOLATION: DeadlockFree` (exit 1). `--check-liveness` (requirements in `mode ltl` / `ltl_complete` only, otherwise `SPEC ERROR`) checks the requirements' `eventually` / `always_eventually` goals, pulled back through the map, on the design with `ltl_complete`, raising `steps` up to `--liveness-steps N` (default: the larger of 16 and the specs' `steps`); a fair lasso is `REFINEMENT VIOLATION: Liveness` (exit 1), no conclusion within the bound is an `ERROR` (exit 2). `--terminal` without `--check-deadlock-free`, or `--liveness-steps` without `--check-liveness`, is an `ERROR` (exit 2) |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove <proof.xrytt>` or `"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove (--equiv \| --implies) "<lhs>" "<rhs>" [--nat-var NAME=LO..HI ...] [--domain D] [--frontend-plugin MANIFEST] [--name NAME] [-o OUT.xrytt]` | Type-check every `(def ...)` in `<proof.xrytt>` with `xiryu-tt` (incl. unbounded $\forall n \in \mathbb{N}$ inductive proofs like `examples/tt_universal/universal_invariants.xrytt`), or synthesize and `xiryu-tt`-certify a nested-`NatRec` equivalence/implication proof: up to 6 free boolean params without `--nat-var`, or repeatable `--nat-var NAME=LO..HI` (`0 <= LO <= HI <= 16`, total case-split domain $2^b \cdot \prod (hi_i - lo_i + 1) \le 256$, literals `0..64`, `+`, `*`, `Nat` comparisons `==`/`!=`/`<`/`<=`/`>`/`>=`, `type = "int"` macro params, strict `Bool` vs `Nat` separation, rejecting `-` on `Nat` with `exit 2`, proving universal `Nat` theorems under explicit `LO <= x <= HI` range premises `(Pi ... (Eq Nat (App bimp B_all ...) (Succ Zero)))` where `B_all` checks `le_nat x HI` and, when `LO > 0`, `le_nat LO x`, printing `Assumed Nat bounds (theorem premise): ...` on stdout without clamping `Nat`); expands declarative `[exprs.*]` and propositional `[properties.*]` macros with `--domain` |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" forge <requirements.md> [-o out.xry] [--llm-cmd "CMD"]` | Pipe a prompt + requirements to an LLM CLI (default `claude -p`), write its output as `.xry`, then `check` it |
| `"$XIRYU/xiryu-forge-rs/target/release/xiryu" trace check [--domain NAME_OR_TOML] [--jsonl \| --from-cex] [--map PATH] [--require-action ACTION] [--json] [--json-out PATH] [--expect-violation] [--no-check-init] <spec> <trace\|->` | Check one runtime trace (JSON `{"steps":[{"state":{...},"action":...}],"loop_start":...}`, JSONL, or a `check` counterexample with `--from-cex`, diff-compressed or `--full-trace`) against a `.xry` spec in native Rust. With `--domain`, against a declarative `.dsl` in its own names after its 1-step DRAT TV, without `obs.toml` ([names and limits](references/trace-check.md)). With `--map PATH` (`xiryu-trace-map/v1`, incompatible with `--from-cex`), project structured JSON / JSONL logs (including `partition_by` table-driven cases) into spec names fail-closed without a stdio driver; reports `projection` statistics (input/projected/skipped/matched action counts, partition count) and model `coverage` (observed/unobserved actions and enum `state` values, flagging unobserved actions as unverified in `scope`/`unmodeled`), fails closed with exit `5` (`NO_MATCHED_EVENTS`) when `action` is mapped and 0 transition records match, and enforces required actions via `--require-action ACTION` (repeatable) or map-level `require_actions` (exit `5` `MISSING_REQUIRED_ACTION` when unobserved; never flipped by `--expect-violation`). `CONFORMS` 0, `PROPERTY_VIOLATED` 1 (flipped by `--expect-violation`), errors 2, `INVALID_TRACE` 5 (the trace is not a run of the spec, or failed drift/required-action checks; step failures also name a property broken earlier). Ready-to-copy recipes (`examples/trace_check/recipes/`: OTLP JSON, `pino`, `log/slog`, `structlog`) and the two-runtime contract demo (`examples/trace_check/polyglot/`) are documented in [references/trace-check.md](references/trace-check.md). This checks one execution (or the recorded partitions). |

Each row lists every flag of its command; there are no other flags (`tests/test_skill_contract.py` checks the rows against `--help` both ways). Not covered by this table: the flags of the `domain` subcommands (`references/domain-dsl.md`, or `domain <sub> --help`), every flag of `guard` (`docs/guard.en.md`; the agent contract above lists the common ones), and `trace refine`, `trace attest` and `conformance` (README "Results and exit codes"). `forge` calls a real LLM by default; only run it if the user wants that,
and review the generated spec yourself — it is untrusted output.

## 2. Results and exit codes — quote the status line, not just the exit code

With several specs in one `check` (plain or `--domain`), each spec's result or error goes under `=== <path> ===` on stdout (also `SPEC ERROR` / `ERROR`, which go to stderr for a single spec), followed by one `[xiryu] Summary: exit <code> <STATUS>: <path>` line per spec. The exit code is the maximum over specs, so a `SPEC ERROR` (2) can hide behind a `VACUOUS`/`INCONCLUSIVE` (3): read the Summary lines, not just the exit code. `-v`/`--verbose` and `--no-cache` are domain-only (see `references/domain-dsl.md`).

| Command | Status | Exit | Meaning |
| :--- | :--- | :---: | :--- |
| check / forge | `VERIFIED` | 0 | Kernel accepted every UNSAT proof. Scope is in `Detail:`: `VERIFIED UP TO N STEPS (BMC)`, `INFINITE-STEP VERIFIED (k-Induction)`, `NO LASSO WITHIN N STEPS (bounded LTL)`, `INFINITE-STEP VERIFIED (complete LTL, steps=N)` |
| | `VIOLATION` | 1 | Counterexample trace from `init` (solver model checked against every CNF clause, not kernel-checked); ltl traces have exactly N transitions, not necessarily the shortest lasso |
| | `SPEC ERROR` (stderr) | 2 | Invalid `.xry` (`SPEC ERROR: <file>:<line>: ...`; an error not tied to one line, such as a `mode bmc` spec with no `forbid` / `invariant`, prints only `SPEC ERROR: <msg>`, without the file name); nothing verified (`forge`: `[forge] Generated .xry is invalid: ...`) |
| | `ERROR` (stderr) | 2 | Missing cadical/kernel, unreadable file, solver/kernel failure (bad exit, invalid SAT model, killed); forge: unreadable requirements, unwritable `-o`, empty `--llm-cmd`, LLM command not found/failed |
| | `INCONCLUSIVE` | 3 | induction: nothing bad within `steps`, but the inductive step failed; trace = CTI (add helper `invariant` / `forbid` or raise `steps`). ltl_complete: no fair lasso within `steps`, but completeness not reached; raise `steps` |
| | `VACUOUS` | 3 | `init` + `rule`/`assume`s contradictory, or (ltl modes) no fair infinite run within `steps` (kernel-certified): VERIFIED would be meaningless |
| | `REJECTED` | 4 | Kernel refused the solver's proof: no conclusion either way |
| check --domain / domain verify | `ERROR: DOMAIN MISMATCH: translator pipeline=A, reference=B` or `ERROR: DOMAIN MISMATCH: 1-step translation validation failed ...` (stderr) | 2 | The translator pipeline and the independent `reference.py` disagree on this spec (verdict, or the lowered transition system itself, with a domain-level witness): no verdict (DSFL bug) |
| | `VERIFIED` / `VIOLATION` + `[xiryu] Assurance: <level> (...)` | 0 / 1 | Quote the Assurance line: Python DSFLs = `translator+semantics+evaluate` (normal), `translator+evaluate` (no TV), `translator+semantics` (**weaker**: reference over budget, Result reads `VERIFIED (2-implementation agreement; explicit reference skipped)`); Declarative DSFLs = `declarative+tv+explore` (1-step DRAT TV + explicit search agreed) or `declarative+tv` (**TV-only**: explicit search skipped/over budget, Result reads `... (TV-only; explicit search skipped)`); Native Tier 2 `VerifiedDomain` plugins = `native_domain+tv+explore` or `native_domain+tv` (direct Path A `DeclarativeSpec`/.xry vs. independent Path B `BSemantics` 1-step DRAT TV; discloses residual correlated-misreading risk in `unmodeled`; distinct from Tier 1 `external_frontend`) |
| | `INCONCLUSIVE` + `[xiryu] Assurance: none` | 3 | Python DSFL over budget outside the gate's size envelope or `--require-reference`; or Declarative DSFL / native Tier 2 `VerifiedDomain` / Tier 2 `--frontend-plugin` over budget under `--require-reference` (`phase: "explicit_budget"`), k-induction CTI / incomplete LTL, or bounded `mode ltl` when explicit search finds an infinite counterexample beyond `steps` (`phase: "bounded_ltl_beyond_bound"`) — not a verdict |
| | `REJECTED` (no Assurance line) | 4 | Kernel refused the solver's proof; passed through without an Assurance line: no conclusion |
| | `ERROR: ... no verdict ... could not confirm within its budget` | 2 | Reference exceeded `--reference-timeout` (60 s) / `--reference-memory` (2048 MiB) and translation validation did not pass: not verified |
| diff | `MATCH`, `ALLOWED` / `REMOVED`, `ADDED`, `CHANGED` / error / `INCOMPLETE` / `REJECTED` | 0 / 1 / 2 / 3 / 4 | Report declaration changes (`changes`), bounds, assumptions, kernel proof status, and `unused_allowances` separately from finite execution differences. |
| capability | `SATISFIED` / `UNSATISFIED` / error / `UNREACHABLE`, `INCOMPLETE` / `REJECTED` | 0 / 1 / 2 / 3 / 4 | Distinguish concrete witnesses (`SATISFIED`) from DRAT-certified grounds/counterexamples (`UNSATISFIED`), unreachable conditions (`UNREACHABLE`), cutoffs (`INCOMPLETE`), and refused proofs (`REJECTED`). Sequence existence is model-level and does not guarantee completion. |
| ambiguity | `NO_DIVERGENCE` / `DIVERGENT` / error / `UNEXECUTABLE`, `INCOMPLETE` | 0 / 1 / 2 / 3 | `DIVERGENT` (exit 1) is decision material for human review, not automatically a defect; do not silently constrain intentional nondeterminism. `NO_DIVERGENCE` covers only the checked horizon/inputs in the model. |
| judgment | `SATISFIED`, `RECORDED`, `PRESENTED` / `COLLISION`, `CONTRADICTORY`, `TAMPERED` / error / `UNDECIDED`, `UNREACHABLE`, `INCOMPLETE` / `REJECTED` | 0 / 1 / 2 / 3 / 4 | `undecided` entries exit 3 (`UNDECIDED`) and are never treated as approved. Missing actions/fields/`annotation_id` (`STALE_REFERENCE`) exit 1, unreachable preconditions exit 3, and `--baseline` catches simultaneous deletion/relaxation (`TAMPERED`) unless `--allow-judgment-change` is explicitly passed. |
| distinguish | `DISTINGUISHED`, `MUTANTS_LISTED` / `REPLAY_MISMATCH` / `SPEC ERROR`, `ANNOTATION ERROR`, `ERROR` / `NO_DIFFERENCE`, `INCOMPLETE` / `INVALID_TRACE` | 0 / 1 / 2 / 3 / 5 | Report model distinguishability, measured replay (`MATCHES_LEFT` / `MATCHES_RIGHT` / `MISMATCH_BOTH` / `UNPLAYED`), `exact_observation`, and `conformance_semantics` separately; `NO_DIFFERENCE` never claims full equivalence. |
| meta | `[meta] PASS` / `WARN` / `UNDECIDED` / `FAIL` | 0 / 1 / 2 | `.xry`: ordinary weakening requires a VERIFIED base and at least one mutant, all caught. With `--check-properties` or `--check-liveness-support`, those checks can run without weakening mutants. No checks or failed checks exit 1. SPEC ERROR / ERROR exit 2 |
| meta --domain / --frontend-plugin | `PASS (caught)` / `ASSUME-REQUIRED` / `WARN` / `REDUNDANT (allowed)` / `VACUOUS` / `INCONCLUSIVE` / `Reachability warnings` | 0 / 1 / 2 / 3 / 4 | Base not VERIFIED exits 1 (`VIOLATION`), 3 (`VACUOUS`/`INCONCLUSIVE`), 4 (`REJECTED`), or 2 (`SPEC ERROR`/`ERROR`/`DOMAIN MISMATCH`, incl. Python domains). Removing `assume`/`rule`/`kind="assume"` macro lines that exposes `VIOLATION` is reported as `ASSUME-REQUIRED` (tracked separately as `assume_required=`, never `CAUGHT`). After a VERIFIED base, exit 1 for an unallowed survivor or no executed checks. Strengthening and liveness support can supply checks even without weakening mutants. `ASSUME-REQUIRED` alone exits 0. `--strict` also fails on reachability warnings or budget exhaustion, VACUOUS or INCONCLUSIVE mutants, and property strengthening or liveness support failures. Preceding or trailing `# meta:allow-redundant` exempts conjunct/constraint/config/effect mutations; `# meta:allow-redundant:all` is required to exempt full `when`/`=>` guard drops |
| structure | `[structure] Result: PASS` | 0 | Vacuity gate passed, 1-step DRAT TV passed (with `--domain`), all `--conserve`/`--monotone`/`--symmetry` obligations passed, and (under `--strict`) zero structural defects, skips, or BFS truncations on any BFS-dependent check (`coverage`, `commutativity`, `scc`; without `--strict`, structural defects are reported in advisory mode while exiting `0`) |
| structure | `[structure] Result: FAIL` | 1 | Any `--conserve` / `--monotone` / `--symmetry` 1-step inductive obligation failed (`VIOLATION (...)` / `ASYMMETRIC`), or `--strict` was passed and at least one structural defect (`HOLE`, `REACHABLE DEADLOCK`, `NON-DETERMINISTIC`, `CONFLICT`, `NON-IDEMPOTENT`, `DIAMOND-SAFE`, `NON-COMMUTATIVE`, `SKIPPED`, `TRAP SCC`) or BFS truncation on `coverage`/`commutativity`/`scc` occurred |
| structure | `SPEC ERROR` / `ERROR` (stderr) | 2 | Invalid `.xry`/`.dsl`/domain spec or CLI expression/flags, unknown `--domain`, a Python DSFL passed to `--domain` (refused before anything runs), a 1-step TV that did not complete (`DOMAIN MISMATCH`, ...), or missing/failed CaDiCaL or `xiryu-kernel` |
| structure | `[structure] Result: VACUOUS (...)` | 3 | `init + assume/rule is unsatisfiable` (DRAT-certified via `xiryu-kernel`) |
| structure | `[structure] Result: REJECTED` | 4 | `xiryu-kernel` refused an UNSAT DRAT certificate during structural auditing |
| refine | `REFINES` | 0 | Design has a legal initial state, any declarative `.dsl` side passed 1-step DRAT TV, and `xiryu-kernel` certified UNSAT on every refinement obligation |
| refine | `REFINEMENT VIOLATION: <obligation>` | 1 | First failed obligation with replayed concrete witness `s` (and `s'`, `map(s)`, `map(s')`), formatted with domain labels when `--domain` / `--design-domain` / `--req-domain` is used |
| refine | `SPEC ERROR` / `ERROR` (stderr) | 2 | Invalid spec/`map.txt`, vacuous design, `DOMAIN MISMATCH` on 1-step TV, or Python DSFL passed to `--domain` |
| prove | `VERIFIED` + `QED [name]` lines | 0 | Standalone `<proof.xrytt>`: every def type-checked in `xiryu-tt`; `--equiv` / `--implies` (incl. `--nat-var`, which also prints `Assumed Nat bounds (theorem premise): ...` on stdout): synthesized `NatRec` proof certified by `xiryu-tt` |
| prove | `REJECTED` + `REJECTED [name]: ...` / `Parse error` / `Counterexample: ...` | 1 | Standalone: first failing def (earlier `QED [name]` lines still printed); `--equiv` / `--implies`: counterexample refutes equivalence/implication |
| prove | `ERROR` (stderr) | 2 | Missing `xiryu-tt`, unreadable/unwritable file, a proof with no `(def ...)` (empty / comment-only file or empty stdin: `no definitions to check`), or invalid `--equiv`/`--implies` arguments (`>6` free boolean parameters without `--nat-var`, `--nat-var` bounds outside `0 <= LO <= HI <= 16` or total case-split domain $2^b \cdot \prod (hi_i - lo_i + 1) > 256$, `Nat` literal `> 64` or Peano value `> 1024`, subtraction `-` or negative literals on `Nat`, `Bool`/`Nat` sort mixing, true nesting depth `>64` excluding flat associative `and`/`or`/`<->` chains, inline `#` comments or control/newline chars in CLI inputs, chained `==`/`!=` (`a == b == c`), untyped/non-boolean `==`/`!=` without `--nat-var` or unprefixed `state_or_flag` macro arguments without `flag:`, `state`/`enum` comparisons, temporal macros, or Python DSFL) |

## 3. Workflow for `.xry` (requirements, policies, workflows)

1. Write the spec (syntax: `references/xry-dsl.md`; for standard workflows, protocols, clusters, or infra policies consider declarative `.toml` DSFLs in `references/domain-dsl.md`). Pick the mode:
   static rules → `mode bmc`, `steps 0`; "can this go wrong within K steps" → `mode bmc`, `steps K`;
   "never, at any depth" → `mode induction`; "eventually / no livelock" → `mode ltl` (bounded) or
   `mode ltl_complete` (unbounded once `steps` is large enough). Prefer `action name: guard => effect`
   over raw `trans` for state machines: unmentioned variables keep their value automatically (`havoc(v1, ...)` strictly in positive top-level conjunction position in `<effect>` — `havoc(x)` or `<effect> and havoc(x)` — leaves listed variables free within their domain; negated/nested `not havoc(x)`, `not not havoc(x)`, or `... or havoc(x)` raises `SPEC ERROR`), and there is
   no implicit stutter (add `action idle: true => true` if "nothing happens" is allowed). `int` supports
   `+`/`-` and `< <= > >=` (`next.c == c + 1`; direct bare-var comparisons against out-of-range constants raise `SPEC ERROR` symmetrically on LHS or RHS, while multi-term out-of-range arithmetic makes the step impossible with no wrap-around). `var ==/!= var`, `enum ==/!= enum` (matching value tuples), `assume` (alias of `rule`), `invariant` (safety alias of `forbid not (...)`), and trailing `#` comments are supported (on `include` lines, separate trailing `#` comments with whitespace: `include path.xry # comment`; `include foo#bar.xry` raises `SPEC ERROR`).
   Split large specs with `include <relative path>`, or check stuttering safety simulation between concrete and abstract `.xry`/`.dsl` specs with `refine` (`docs/refinement.en.md`). Finite `map` / `set` / `rel` (constant-key `m[k]` / `r[k1, k2]`, symbolic indexing reads `m[x]` / `r[x, y]`, whole-map `m ==/!= n`; declarative DSFLs with `[features] maps = true` also support action-scoped symbolic writes `next.m[x]`, `set`/`clear`/`inc`/`dec`/`reset`/`havoc`, `insert`/`remove` with strict per-cell conditional framing and 1-step DRAT TV, capped at `MAX_SYM_WRITE_FRAME_TERMS = 4096`, while raw `.xry` symbolic writes remain deferred), single- and multi-parameter indexed actions (`action a(k1 in m1, ...)` with bound-variable `u ==/!= v`), and quantifiers (`forall` / `exists` / `count`) are expanded in the frontend (details: `references/xry-dsl.md`, `references/domain-dsl.md`; whole-map `trace refine` projection `object($.path, value_expr[, default = expr])`: `references/trace-refine.md`). Add
   `weak_fair`/`strong_fair`/`fair` only for fairness the real system guarantees, and report them as assumptions (for indexed actions, choose explicitly among `a(k)`, `some a`, or `each a`; bare `fair a` is a `SPEC ERROR`, and `fair each` requires every instance to fire infinitely often — yielding `VACUOUS` if any instance is disabled or excluding single-instance violating loops, so audit with `meta`).
2. `check`, then interpret with `references/interpreting-results.md`:
   - bmc VERIFIED = "no forbidden state within N steps" (every depth 0..N is checked). Say "up to N steps".
   - induction INCONCLUSIVE = no proof and no real counterexample. Add a helper invariant **as an extra
     `invariant` or `forbid`** (it gets proved too) that excludes the CTI's Step 0, or raise `steps`; never as `rule` / `assume`.
   - ltl VERIFIED = no fair lasso counterexample within N steps; not a full liveness proof.
   - ltl_complete VERIFIED = no fair counterexample at any length, under the fairness lines. INCONCLUSIVE:
     raise `steps`. VACUOUS: no fair run exists within `steps` (fairness unsatisfiable, deadlock, or `steps` too small).
   - `weak_fair A`/`strong_fair A` treat "A's guard holds" as "A is enabled": make each fair action's guard
     imply its effect is possible, or VERIFIED can rest on runs being wrongly excluded.
3. Sanity-check before reporting VERIFIED: contradictory `init`/`rule`/`assume` are caught as VACUOUS, but a target
   made unreachable by over-strong `trans`/`rule`/`assume` is not. Run a reachability probe (temporarily
   `forbid <state you expect to be reachable>` → must give VIOLATION), `meta`, and `structure` (to audit guard coverage/deadlocks, action conflicts, idempotence, commutativity, Tarjan SCC traps, and `--conserve`/`--monotone`/`--symmetry` laws; see shipped showcase patterns in `examples/{db,api,mobile,web,infra,approval_flow}/` via `examples/README.md`); explain every WARN/UNDECIDED or structural defect.
4. Report: mode, `steps`, status + Detail line, trace (if any), what the spec assumes (`rule`/`assume`/`init`), what is not covered.

## 4. Workflow for `.xrytt` proofs & boolean/bounded-`Nat`/macro bridge

- **Standalone & unbounded universal `.xrytt` proofs:** write `(def name Type term)` forms (`references/xrytt-tt.md` has templates that pass, plus `examples/tt_universal/universal_invariants.xrytt` for unbounded $\forall n \in \mathbb{N}$ inductive proofs of additive `ledger_transfer_conservation`, `sub_nat`-based `sub_add_cancel` + `ledger_debit_credit_conservation` sender-debit/receiver-credit conservation, fencing-token strict order, and `max_nat` semilattice laws, and `examples/poc_tt_bridge/macro_laws.xrytt`), run `prove <file.xrytt>`, fix the first `REJECTED [name]` and rerun. REJECTED on a hand-written proof means the proof term did not check — not that the statement is false. A file with no defs (empty, comments only, or an empty stdin) is `ERROR` (exit 2, no verdict), not VERIFIED; on VERIFIED still check that the expected `QED [name]` lines are there.
- **Boolean, bounded-`Nat` & declarative macro proof bridge (`xiryu-forge-rs/src/tt_bridge.rs`):** run `prove (--equiv | --implies) "<lhs>" "<rhs>" [--nat-var NAME=LO..HI ...] [--domain D] [--name NAME] [-o OUT.xrytt]` to check propositional boolean formulas (up to 6 free boolean parameters without `--nat-var`), bounded-`Nat` arithmetic under explicit `LO <= x <= HI` range premises (`--nat-var NAME=LO..HI` with `0 <= LO <= HI <= 16`, total case-split product $2^b \cdot \prod (hi_i - lo_i + 1) \le 256$, literals `0..64`, `+`, `*`, comparisons `==`/`!=`/`<`/`<=`/`>`/`>=`, `type = "int"` macro parameters, strict `Bool` vs `Nat` sort separation, rejecting subtraction `-` on `Nat` with `exit 2`, and proving `(Pi ... (Eq Nat (App bimp B_all ...) (Succ Zero)))` — where `B_all` checks `le_nat x HI` and, when `LO > 0`, `le_nat LO x`, printing `Assumed Nat bounds (theorem premise): ...` on stdout — via `NatRec` without clamping `Nat`), and declarative `[exprs.*]` / `forbid`/`assume`/`init` `[properties.*]` macro identities (`--domain`, treating free boolean identifiers as independent propositional atoms and α-renaming prelude-colliding binders), certifying the synthesized proof in `xiryu-tt` (exit `0` `VERIFIED`, `1` `REJECTED` with `Counterexample: ...`, `2` `ERROR`). Use `<->` (or `not (... <-> ...)`) for boolean equivalence/XOR over unconstrained boolean variables (`==`/`!=` on booleans require both sides statically `Bool` and reject chained `a == b == c` and unprefixed `state_or_flag` arguments without `flag:`).

## 5. What VERIFIED does and does not mean (trust boundary)

- Trusted: the Rust kernels. `xiryu-kernel` only certifies "this CNF is UNSAT"; the runner pipes it the
  compiled CNF bytes on stdin (the solver's files are never reopened as the formula). The DRAT proof is
  a file written by the solver and is untrusted (a bad one is REJECTED). Not defended: a same-user
  process tampering with the kernel binary or the Python runner itself.
  Neither kernel is formally verified as a whole: `xiryu-tt` has tests, small local Kani harnesses and a Lean proof
  that a model of its algorithm accepts only well-typed programs and that the model is consistent (no closed proof of `0 = 1`;
  model-to-code link informal, checked by a differential test); the
  DRAT kernel has unit/CLI tests, small-bound Kani harnesses for its RUP check, and a Lean proof about
  a model of its algorithm (parsers not modelled; model-to-code link informal).
- Untrusted: everything outside the two kernels, in Rust (`xiryu-forge`, the native `xiryu`) and in Python
  (`xiryu-forge/delegate.py`) — parsing `.xry`, the CNF encoding, the induction/lasso construction, the counterexample
  decoding — and your translation of the requirements into `.xry`.
- So VERIFIED = "the property holds **in the model you wrote**, within the Detail's bound". It does not
  validate the model against the real system, and VIOLATION traces are not kernel-checked (replay them by hand).
- Python DSFLs (`check --domain <name>`): a verdict additionally means that, on this exact input, the translator's
  `.xry` was proved 1-step equivalent (kernel-certified) to the semantics the independently written
  `reference.py` builds with its own parser (Detail: `1-step translation validated (DRAT-certified; ...)`),
  and/or the reference's explicit search agreed (Detail: `cross-checked by independent reference: ...`; for
  VIOLATION also on the shallowest step). Say which one the Detail shows. Quote the domain-level
  counterexample; a `.xry` trace labelled NOT independently confirmed is the translator's word only. The
  translator and the reference can still share a misreading of the domain's `spec.md`. A
  `TV not applicable` translation is refused (`DOMAIN MISMATCH`) for domains whose `domain.json` says
  translation validation is `required` (the shipped `approval_flow` and `sql_migration`). For `sql-extract` (Rust forge `xiryu-forge-rs/src/sql_extract/`; `xiryu-forge/sql_extract.py` is a thin wrapper), DDL/DML lowering fails closed (`exit 2`) on `SERIAL`/`GENERATED`/non-constant `DEFAULT`/inline `UNIQUE`/`PRIMARY KEY`/`CHECK` in `ALTER TABLE`, MySQL `ADD CHECK`, `ADD FOREIGN KEY ... LOCK=NONE`, blocking `ALGORITHM=COPY`/`LOCK=SHARED`/`LOCK=EXCLUSIVE` and duplicate `ALGORITHM`/`LOCK`, column type changes, `COMMIT`/`END AND CHAIN`, PostgreSQL `BEGIN` mixing `UPDATE` backfill with `ACCESS EXCLUSIVE` `ALTER TABLE` or same-transaction/same-statement `NOT VALID`+`VALIDATE`/`CREATE INDEX`, MySQL `"..."` tokens, `\` inside `'...'` string literals, `/*!...*/`/`/*M!...*/` executable comments, MySQL `--` without whitespace, and bare `\r` (or NUL `\x00`); `-- xiryu:` deploy pragmas, `releases` `reads`/`writes` profiles, and single-statement autocommit outside `BEGIN...COMMIT` are trusted boundaries.
- Declarative DSFLs (`--domain <path.toml | workflow | state_machine | protocol | cluster | config_policy | db_migration>`): execute zero untrusted Python; lower through the Rust frontend `xiryu-decl-ir` (incl. `user`/`deny`/`inc`/`dec`/`havoc`/pool-quantifier/queue-bag/`rule`/capture-avoiding α-renamed `[exprs.*]`/`[effects.*]` + `apply`/`kind="assume"`/`"init"` macro expansion/`flags_init_false`/`defaults`; shadowing enclosing quantifier/action bound vars or declared spec symbols in `.dsl` is a `SPEC ERROR`) into Path A (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`), verify one-step equivalence across `bmc`, `induction`, `ltl`, and `ltl_complete`, and cross-check against budgeted explicit-state search over Path B (`explore`, `explore_induction`, fair-SCC `explore_ltl`; note deadlocking runs are never LTL counterexamples — including for `inevitable` — unless `stutter = true`, and `weak_fair` treats a transition as enabled whenever its `when` guard holds even if post-state constraints block its effect). Because both lowering paths and explicit search share the frontend & desugaring, frontend or custom `[exprs.*]` / `[effects.*]` / `[properties.*]` macro mistakes are mitigated by inline `[[examples]]` (`VERIFIED` + non-vacuous outcome-changing checks for `[properties.*]`, non-freezing transition reachability for `assume`/`init` macros, constant `true` and constant `false` substitution verdict-change checks across non-`SPEC ERROR` `[[examples]]` for every `own_expr_macros` macro, and observable `apply`-drop sensitivity for every `own_effect_macros` macro) checked strictly by `domain check`, while spec-level dead branches, weak guards, redundant `apply` calls, unused config fields, and mathematical structural properties can be audited with `meta --domain` and `structure --domain`. Note `assume`, `rule`, and `kind = "assume"` macros are unchecked assumptions that can mask violations if wrong. Similarly, `domain extract` (Rust forge `xiryu-forge-rs/src/config_extract/`; `xiryu-forge/config_extract.py` is a thin wrapper) deterministically parses Compose/K8s/K8s RBAC/AWS IAM/OpenAPI/Terraform configs into `.dsl` `var`/`int`/`assume` (and optional `pool`) snippets for `include` inside `config_policy`/`cluster` specs — parsing Terraform `for_each` bracket keys (including dotted keys `x["a.b"]`) bracket-aware, resolving `after_unknown` `vpc_security_group_ids` / SG / NSG attributes from `configuration` references when every reference points to a tracked target resource while failing closed (`exit 2`) whenever any non-target/non-resource reference (`local.*`, `var.*`, `data.*`, `module.<m>.<output>`, `count.*`, `each.*`) is mixed in, and failing closed with exit `2` (`ConfigExtractError` / `XiryuError`) on unsupported K8s kinds unless opted in via `--ignore-kind` on the 20 passive `apiVersion`-validated metadata/RBAC/storage/monitoring Kinds, invalid CIDRs, missing/empty inbound `Allow` Azure NSG source prefixes, unmodeled Azure service tags, duplicate Azure `(resource_group_name, name)` NSGs or missing/unknown/unresolved/ambiguous Azure NSG rule or association references (`0` or `>= 2` candidates), GCP `INGRESS` allow firewalls missing all of `source_ranges`/`source_tags`/`source_service_accounts`, opaque AWS `prefix_list_id`/`prefix_list_ids` on ingress rules, unknown (`after_unknown`), unresolved, or ambiguous attached AWS SG IDs/names or missing/unknown/multi-candidate (`0` or `>= 2`) standalone SG rule `security_group_id` / ENI attachment targets (whereas standalone SG rules with a known literal external `security_group_id` not declared in the plan are grouped by their literal SG ID), Compose `extends`/`depends_on` collisions, or non-allowlisted Terraform `after_unknown` fields — and emits graduated 3-tier CIDR exposure flags: on AWS, `aws_*` scanning collects explicitly attached SGs (`aws_security_group` and `aws_default_security_group`, resolved by ID, Terraform reference expression, or unique SG `name`; an omitted `vpc_security_group_ids` without `after_unknown` does not synthesize an implicit VPC `default` SG binding on the DB resource itself) and unions ingress CIDRs across SGs attached to tracked DB/data-store resources (`aws_db_instance`, `aws_rds_cluster`, `aws_rds_cluster_instance`, `aws_redshift_cluster`, `aws_elasticache_cluster`, `aws_elasticache_replication_group`, `aws_memorydb_cluster`, `aws_docdb_cluster`, `aws_neptune_cluster`, `aws_opensearch_domain`, `aws_elasticsearch_domain` — conservatively port-agnostic across attached ingress rules as a safety-side over-approximation, alongside standalone rule DB-port checks over `5432, 3306, 1433, 1521, 27017, 6379, 9042, 9200, 11211, 5984, 26257`) or tracked compute/LB/broker/ENI resources (`aws_instance`, `aws_launch_template`, `aws_ecs_service`, `aws_lb`/`aws_alb`/`aws_elb`, `aws_eks_cluster`, `aws_lambda_function`, `aws_msk_cluster`, `aws_network_interface` + `aws_network_interface_sg_attachment`) across all 3 tiers (`public_db_exposed` -> `has_public_ingress`, `broad_public_db_exposed` -> `has_broad_public_ingress`, `external_db_exposed`), canonicalizing GCP VPC `network` names vs `self_link` URLs on `google_compute_firewall` rules (failing closed on `INGRESS` allow rules missing all of `source_ranges`/`source_tags`/`source_service_accounts`), and keying Azure NSGs by `(resource_group_name, name)` while evaluating individual subnet/NIC Azure NSG inbound `Allow` rules conservatively without modeling higher-priority `Deny` rule shadowing. Exposure tiers subtract the **9 internal/non-unicast IPv4 blocks** (`0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `127.0.0.0/8`, `169.254.0.0/16`, `172.16.0.0/12`, `192.168.0.0/16`, `224.0.0.0/4`, `240.0.0.0/4`) and **5 internal/non-unicast IPv6 blocks** (`::/128`, `::1/128`, `fc00::/7`, `fe80::/10`, `ff00::/8`), while intentionally counting RFC 5737 TEST-NET documentation blocks (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`) as external IPs: full-internet (`has_public_ingress`, `public_db_exposed` for `0.0.0.0/0`, `::/0`, `*`, `Internet`, `Any`, or full-space CIDR union), broad public internet (`has_broad_public_ingress` in K8s & Terraform, `broad_public_db_exposed` in Terraform for $\ge 2^{24}$ external IPv4 or $\ge 2^{96}$ external IPv6 addresses, checked via `forbid_broad_public_db`), and any external IP (`external_db_exposed` in Terraform for $\ge 1$ external routable IPv4/IPv6 address, checked via `forbid_external_db`); review extracted assumptions against the target config semantics.

- Declarative DSFL semantics-to-CNF formal boundary (`xiryu-proof/DECL_MODEL_GAP.md` §§2a–2b). When explaining a safety result, distinguish Lean model theorems, finite Rust correspondence checks and kernel-accepted individual proofs. The post-IR Boolean fragment has a one-step proof (`compileDeclStep1_sem_iff`) and a compositional BMC proof at every finite depth including zero (`badRun_iff_sat`). Independent `enum_iff` and `int_iff` proofs cover one-hot value representation. Parsing, arithmetic, typed transitions, induction, LTL and refinement of the Rust implementation remain unproved. See `references/interpreting-results.md` for checks and limits.

## Measuring verification costs

For Linux checkout performance investigations, follow [the stage cost guide](references/interpreting-results.md#stage-cost-benchmark). Compare bounded verdicts before comparing timings and retain cutoff rows. Check the row result for failed parallel queries even when BMC found a violation.

## Guardrails

- Never claim a property holds unless the run printed VERIFIED with exit 0; state the mode and the Detail line.
- INCONCLUSIVE, VACUOUS, REJECTED and SPEC ERROR are not "verified" and not "bug found". Say which one you got.
- Never weaken the property or add `rule` / `assume` lines just to make a check pass; if you add assumptions, report them.
- Distinguish "VIOLATION in the model" from "bug in the system": check the trace against the requirements.

## 6. PR summary & verification badge (honest reporting)

After verifying a change with exit code `0` (`VERIFIED` or `PASS`), you may offer this concise block for the PR description or review comment so reviewers can see the exact machine-checked evidence and scope at a glance:

```markdown
**Verified with [xiryu](https://github.com/CAPHTECH/xiryu)**
- **Result:** `<exact [xiryu] Result: / [guard] Result: line>` (exit 0)
- **Command / Mode:** `<command, mode, steps if applicable>`
- **Evidence:** `<DRAT kernel-checked / exact [xiryu] Assurance: line>`
- **Scope:** `<verbatim [xiryu] Scope: bound>`
- **Unmodeled:** `<verbatim unmodeled: clause>`
- **Caught & fixed before merge:** `<optional: short summary of any VIOLATION counterexample fixed during the loop>`
```

Strict honesty rules:
- Emit the **`Verified with xiryu`** header **only** when the final run exited `0` with `VERIFIED` or `PASS` **and zero waivers**. Never use it for `VIOLATION`, `INCONCLUSIVE`, `VACUOUS`, `REJECTED`, or `ERROR`.
- When `guard` exits `0` (`PASS`) with active waivers (`waived: N violation(s)` where `N > 0`), use **`**Checked with [xiryu](https://github.com/CAPHTECH/xiryu) (PASS with waivers)**`** and list every waived violation and its reason — never use a plain `Verified` header to hide waived checks.
- Quote weaker `Assurance` levels explicitly in `Evidence:` (e.g., `translator+semantics` or `declarative+tv` where explicit search was skipped).
- Never drop `Scope:` or `unmodeled:`, and never reword a `bounded: runs of <= N steps` result as an unbounded proof.
