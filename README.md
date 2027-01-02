# xiryu (犀龍)

**Give your AI coding agent (Claude Code, Codex, Cursor, Antigravity) a mathematical safety kernel** — ask in plain language and an Untrusted AI (龍, *dragon*) models your change, catches counterexamples, fixes them, and generates proofs, while minimal zero-dependency Trusted Kernels (`xiryu-kernel` & `xiryu-tt` — 犀, *sai*) mechanically audit every proof.

[Website](https://caphtech.github.io/xiryu/) ([Security](https://caphtech.github.io/xiryu/security/)) | [日本語 README](README.ja.md) | [Side-by-Side Demo](docs/demo-comparison.md) | [AI Agent Skill](skills/xiryu/SKILL.md) | [Architecture](docs/architecture.en.md) | [DSL Reference](docs/dsl-reference.en.md) | [Declarative DSFLs](docs/declarative-dsfl.en.md) | [Python DSFLs](docs/domain-dsl.en.md) | [Refinement](docs/refinement.en.md)

---

## 60-second quickstart with your AI agent (no CLI commands to memorize)

1. **Install once (skill + prebuilt native binary + bundled CaDiCaL; Linux / Apple Silicon macOS):**

   ```bash
   curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --install-skill
   ```

   *(Prebuilt install and ordinary native checks need no `git` or Python; Git-based comparisons such as `contract check --base-ref` still need `git`. Also available: `mise use -g github:CAPHTECH/xiryu` + `gh skill install CAPHTECH/xiryu xiryu`. Native Windows: `install.ps1 -Prebuilt` + `gh skill install CAPHTECH/xiryu xiryu`.)*

2. **Ask your AI agent in plain language:**
   - *"Can this 3-node rolling deploy break quorum?"*
   - *"Does this Terraform plan expose the `orders` database to the internet?"*
   - *"Is this PostgreSQL migration safe for zero-downtime deployment?"*

3. **What happens automatically:**

   ```text
   You:   "Can this 3-node rolling deploy break quorum?"
   Agent: (silently runs xiryu behind the scenes)
          -> VIOLATION (exit 1): begin_upgrade__2 -> begin_upgrade__1 leaves 1 healthy node.
          -> Adds guard: count(m in nodes: m.healthy) > 2
          -> Re-checks the quorum: INFINITE-STEP VERIFIED (k-Induction, DRAT kernel-checked)
          -> Checks that the upgrade finishes: INFINITE-STEP VERIFIED (complete LTL, steps=8, DRAT kernel-checked)
          -> Returns a PR summary with exact Scope and unmodeled boundaries.
   ```

See the [Side-by-Side Demo](docs/demo-comparison.md) (Plain AI Review vs. AI Agent + `xiryu` Skill) or run `./scripts/demo_side_by_side.sh --no-pause`.

## Three standard entrances ([adoption guidance](docs/dsfl-adoption.ja.md))

1. **AI-driven requirements-first DSFL:** for changes involving state, operation order, permissions, retries, or interruption, your AI agent generates and updates a small (~20-line) declarative DSFL and runs `check`, `ambiguity`, `capability`, `judgment`, and `diff`; humans decide open `ambiguity` / `judgment` business boundaries ([guide](skills/xiryu/references/requirements-first.md)).
2. **Zero-model CI guard:** run `xiryu guard compose|k8s|k8s_rbac|aws_iam|openapi|terraform|postgres|mysql` directly in CI for configuration and zero-downtime SQL migration checks ([guard docs](docs/guard.en.md)).
3. **PR boundary contract gate:** run `xiryu contract check --base-ref origin/main` to bundle spec health (`check --evidence` + optional `capability` / `structure`), change drift (`diff` and manifest-configured `judgment --baseline` against `--base-ref`), and manifest-configured runtime log verification (`trace check`, with `--map` when configured) in one PR gate ([contract gate](skills/xiryu/references/contract-gate.md), [evidence bridge contract](docs/evidence-bridge.en.md)).

- **Implementation checks:** replay runtime logs with `trace check --domain`, keep fixed regression `conformance --plan` cases (runnable in pytest, Vitest, Jest, cargo test, Swift Testing, JUnit 5, and Go via the [test runner SDKs](sdk/README.md)), or run differential checks against an existing reference implementation.
- **When not to write a model:** skip DSFL modeling for plain calculations or conversions, stateless transforms, or when an existing reference implementation already serves as the oracle — test boundaries directly or run differential checks instead.
- **Optional / exploratory `xiryu test` tools:** `test plan`, `test source`, `test diagnose`, `test rank`, `test triage`, and `test mutate` are exploratory adequacy, PBT, and mutation workflows documented in [`skills/xiryu/references/test-plans.md`](skills/xiryu/references/test-plans.md) and [`skills/xiryu/references/adequacy-review.md`](skills/xiryu/references/adequacy-review.md). They are **not** default CI gates; treat their outputs as hypotheses for manual review.
- [Python API coverage](skills/xiryu/references/test-plans.md#python-api-coverage) with `xiryu test source --api-coverage` lists missing model actions and, with an explicit probe, missing calls. Exit 3 prompts review. Observed calls alone cannot establish correctness. Add [`--suggest-tests`](skills/xiryu/references/test-plans.md#suggest-tests-for-api-gaps) for replay cases and conditional Python examples. Use `--suggest-sequences` to include collection boundary and update checks. [`--select-checks`](skills/xiryu/references/test-plans.md#select-checks-from-the-api) screens those checks against the public API and suggests how to verify state after a rejected slice assignment.
- [Inherited operations and list comparisons](skills/xiryu/references/test-plans.md#compare-inherited-operations-with-list) with `--include-inherited` or `--compare-list` extend Python API coverage, including bases from `collections.abc`, `typing.List` and `collections.UserList`. The latter generates checks against Python list for review. The `extend` snippet also defines an optional `check_self_extend(make)`. Run it separately with memory and time limits because self-extension can grow without bound. Use `check_reinitialize(make)` from `test_candidates.list_reinitializations` only for trusted classes where calling `__init__()` again should empty the same object without external side effects.
- [Result types for addition and slicing](skills/xiryu/references/test-plans.md#check-result-types-for-addition-and-slicing) appear in `test_candidates.list_result_types` with `--compare-list`. Supply the documented result class and whether an exact match is required.
- [Independence of shallow copies](skills/xiryu/references/test-plans.md#check-that-a-shallow-copy-is-independent) is suggested in `test_candidates.list_shallow_copies` with `--compare-list`. Use `check_shallow_copy(make)` only if the API promises that `copy.copy(x)` returns an independent outer container. Nested values may stay shared.
- [Item assignment and deletion](skills/xiryu/references/test-plans.md#check-item-assignment-and-deletion) are compared with list by `test_candidates.list_item_edits` from `--compare-list`. `check(make)` covers integer indices, including out-of-range ones. Use `check_slices(make)` only if the API promises list semantics for slices.

---

## Under the hood: what your agent runs (60-second CLI demo)

Both bugs below are invisible when each action, file or firewall rule is read on its own: one appears only when
two deploy steps interleave, the other only when two security groups are combined. xiryu reports each with a
counterexample, and proves the fixed rolling deploy for runs of any length.

```bash
mise use -g github:CAPHTECH/xiryu      # native xiryu + bundled CaDiCaL and kernels (other ways: see Install)
git clone --depth 1 https://github.com/CAPHTECH/xiryu.git && cd xiryu   # only for the example files
```

### 1. Rolling deploy: two nodes drained at once (`cluster` DSFL)

[`examples/infra/rolling_deploy_unsafe.dsl`](examples/infra/rolling_deploy_unsafe.dsl) upgrades a 3-node pool:
`begin_upgrade` drains one healthy `v1` node, `finish_upgrade` brings it back. Each action touches a single node,
but nothing stops a second node from starting before the first is healthy again, so the `quorum_ready nodes`
property (at least 2 healthy nodes) fails after two interleaved steps:

<!-- readme-demo:begin -->
```console
$ xiryu check --domain cluster examples/infra/rolling_deploy_unsafe.dsl
[xiryu] Result: VIOLATION
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
Counterexample (confirmed in domain terms): [diff: Step 0 is the full state, later steps list only changed fields; --full-trace for full states]
  Step 0: nodes__0__version=v1 nodes__1__version=v1 nodes__2__version=v1 true={nodes__0__healthy, nodes__1__healthy, nodes__2__healthy}
  Step 1: --begin_upgrade__2--> nodes__2__version=v2 true={nodes__0__healthy, nodes__1__healthy}
  Step 2: --begin_upgrade__1--> nodes__1__version=v2 true={nodes__0__healthy}
[xiryu] Detail: cross-checked by explicit search (5 states); 1-step TV passed (9 obligations kernel-checked in 0.10s)
[xiryu] Scope: one 2-step run from init in the model (solver model checked against the CNF, not kernel-checked); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: whether the implementation can take this run, anything not declared in the spec or not modeled by the DSFL, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
1
```

[`examples/infra/rolling_deploy_quorum.dsl`](examples/infra/rolling_deploy_quorum.dsl) adds one guard,
`count(m in nodes: m.healthy) > 2`, and checks the same `quorum_ready nodes` with `mode induction`: the quorum holds
on every run of any length:

```console
$ xiryu check --domain cluster examples/infra/rolling_deploy_quorum.dsl
[xiryu] Result: VERIFIED
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
[xiryu] Detail: INFINITE-STEP VERIFIED (k-Induction); cross-checked by explicit search (20 states); 1-step TV passed (10 obligations kernel-checked in 0.00s)
[xiryu] Scope: unbounded: every reachable state (k-induction, k=3, kernel-certified); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: anything not declared in the spec or not modeled by the DSFL, rule/assume are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
0
```

[`examples/infra/rolling_deploy_safe.dsl`](examples/infra/rolling_deploy_safe.dsl) has the same pool and actions and uses
`mode ltl_complete`: under weak fairness every node is eventually upgraded and healthy. It does not check the quorum
(`ltl_complete` takes no safety property), so the two files are checked separately:

```console
$ xiryu check --domain cluster examples/infra/rolling_deploy_safe.dsl
[xiryu] Result: VERIFIED
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
[xiryu] Detail: INFINITE-STEP VERIFIED (complete LTL, steps=8); cross-checked by explicit search (20 states); 1-step TV passed (18 obligations kernel-checked in 0.21s)
[xiryu] Scope: unbounded: every fair run (complete LTL, completeness bound 8, kernel-certified); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: finite (deadlocking) runs, anything not declared in the spec or not modeled by the DSFL, rule/assume/fairness are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
0
```

### 2. Two security groups that together open the database to every IPv4 address (`config_policy` DSFL)

In [`examples/infra/fixtures/tf_plan_split_sg.json`](examples/infra/fixtures/tf_plan_split_sg.json) (a
`terraform show -json` plan) the `orders` database has `publicly_accessible = false`, encrypted storage and two
security groups. Neither opens `0.0.0.0/0`: `sg-office-vpn` allows `0.0.0.0/1` and `sg-partner-api` allows
`128.0.0.0/1` on port 5432, and their union is the whole IPv4 space. `domain extract` lowers the plan to facts,
unioning the CIDRs of all groups attached to the database, and
[`examples/infra/tf_split_sg_policy.dsl`](examples/infra/tf_split_sg_policy.dsl) forbids a public database:

```console
$ xiryu domain extract terraform examples/infra/fixtures/tf_plan_split_sg.json -o examples/infra/tf_split_sg_extracted.dsl
[domain-extract] Wrote examples/infra/tf_split_sg_extracted.dsl
$ echo $?
0
$ xiryu check --domain config_policy examples/infra/tf_split_sg_policy.dsl
[xiryu] Result: VIOLATION
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
Counterexample (confirmed in domain terms):
  Step 0: cfg_orders_count=1 true={has_public_ingress, has_broad_public_ingress, public_db_exposed, broad_public_db_exposed, external_db_exposed}
[xiryu] Detail: cross-checked by explicit search (1 states); 1-step TV passed (3 obligations kernel-checked in 0.03s)
[xiryu] Scope: one 0-step run from init in the model (solver model checked against the CNF, not kernel-checked); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: whether the implementation can take this run, anything not declared in the spec or not modeled by the DSFL, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
1
```
<!-- readme-demo:end -->

The `-o` above rewrites the committed `tf_split_sg_extracted.dsl` with identical content. With only one of the two
groups attached, the extracted facts say "broad public" (`broad_public_db_exposed`) but not `public_db_exposed`.

How to read the output: a `VIOLATION` counterexample was found again by an independent explicit-state search
(`Assurance: declarative+tv+explore`); `1-step TV passed (N obligations kernel-checked)` means the translation of
this input into the solver's formula was proved 1-step equivalent to an independently built semantics, with every
DRAT proof accepted by `xiryu-kernel`; `VERIFIED` means every UNSAT certificate behind the verdict was accepted by the
kernel. What is *not* proved: that the `.dsl` model matches your real system, and (for `domain extract`) that the
extractor read the plan correctly. Timings in the `Detail:` line differ per run. These commands run in the native
binary without Python; `tests/test_cli_coverage.py` runs this block (native and `xiryu-forge/delegate.py`) and compares output and
exit codes.

---

## Where xiryu fits (and when not to use it)

This README and [`docs/dsfl-adoption.ja.md`](docs/dsfl-adoption.ja.md) are the single source of truth for positioning and adoption decisions (the website in `site/` stays introductory). xiryu complements existing verification tools, spec languages, and linters rather than replacing them:

| Comparison axis | Best suited for | What xiryu adds | Practical boundary |
| :--- | :--- | :--- | :--- |
| **Language-integrated verification** (e.g., Blood, Rattle, Verus) | Memory safety, bounds checks, ownership, and single-function pure logic inside a host language | Decouples formal checks from runtime choice (V8 / Swift / JVM / Python / Go / DB / infra) | Leave memory safety, bounds checks, and pure single-function logic to the language and normal tests; use xiryu outside the language (infra/DB/ops) and at multi-runtime contract boundaries |
| **Independent spec / policy languages** (e.g., Quint, FizzBee, P 3.0, Cedar) | Dedicated distributed-protocol modeling/simulation ecosystems or runtime authorization policy evaluation | Zero-dependency minimal proof kernels (`xiryu-kernel` DRAT / `xiryu-tt`), two-path 1-step translation validation on declarative DSFLs, mandatory `Scope` / `unmodeled` disclosure, spec-health & change-audit suite (`ambiguity`, `capability`, `judgment`, `diff`, `structure`, `meta`), and an optional loose `codegraphen` bridge ([diff.md](skills/xiryu/references/diff.md)) | Use dedicated ecosystems for deep protocol simulation or runtime authz evaluation; choose xiryu when minimal-TCB proof auditing, mechanical change checks, and explicit `unmodeled` boundaries matter |
| **Existing linters / scanners** (e.g., Checkov, Trivy, OPA, Squawk) | Broad single-resource IaC lint rule counts, CVE scanning, general org policies, and single-statement SQL syntax lint | `xiryu guard` targets multi-resource composition (e.g., union of split security groups exposing a DB) and concurrent rollout interaction bugs (e.g., zero-downtime SQL migrations interleaved with old/new app releases), failing closed with explicit `Scope` / `unmodeled` | Keep Checkov/Trivy/OPA/Squawk for broad single-resource rules and CVEs; add `xiryu guard` for composition and rollout interaction checks ([corpus results](docs/guard-corpus.md)) |

**When NOT to use xiryu:**
- Plain calculations, conversions, stateless transforms, or code with an existing reference oracle — test boundaries directly or run differential checks instead.
- Memory safety, bounds checks, ownership, or single-function pure logic — rely on your language's type system, language-integrated verification, and unit tests.
- Broad single-resource IaC lint, container CVE scanning, single-statement SQL syntax checks, or runtime authorization evaluation — use Checkov, Trivy, OPA, Squawk, or Cedar.
- Expecting a defect-count uplift on a single prose spec alone — in two blind comparisons against plain-text checklists recorded in [`docs/dsfl-adoption.ja.md`](docs/dsfl-adoption.ja.md), both groups reached the ceiling with no established difference. Model when mechanical re-checking (`diff` / `judgment` / `trace check --domain`) is worth maintaining.
- Security verification without pairing complementary tools — the reproducible 18-case evaluation in [`research/security-eval/README.md`](research/security-eval/README.md) (`9/9` defects, `2/2` fail-closed refusals, `0/4` benign false alarms, **0.82 s**) explicitly documents three blind spots (`3/3` passing exit `0`): implicit timing/error side channels, SQLi/XSS taint strings (use SAST such as CodeQL/Semgrep), and unlogged bypasses (use WORM logs, mandatory proxies, and independent review).
- Replacing unit tests or independent code review — in all five real changes evaluated in [`docs/dsfl-adoption.ja.md`](docs/dsfl-adoption.ja.md), independent review still found bugs after tests passed.

---

## Install

| Channel | Installs | Python |
| :--- | :--- | :--- |
| `mise use -g github:CAPHTECH/xiryu` | the single release archive: native `xiryu`, `xiryu-forge`, `xiryu-kernel`, `xiryu-tt`, bundled `cadical`, and since v0.9.0 the Python sources and the agent skill in `share/xiryu` | not needed for **native** commands; Python 3.11+ for **delegated** commands (v0.8.1 and earlier also need a checkout in `XIRYU_HOME`) |
| `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh \| sh` (Linux / macOS on Apple Silicon) | the same archive in `~/.local/share/xiryu`, without a clone (v0.8.1 and earlier: plus a checkout, which needs `git`); the `~/.local/bin/xiryu` wrapper sets `XIRYU_HOME` to its Python sources | Python 3.11+ for **delegated** commands |
| `install.ps1 -Prebuilt` (native Windows) | the same archive (`xiryu-windows-x86_64.zip`, available since v0.3.3) in `%LOCALAPPDATA%\xiryu\bin` | as for mise |
| `git clone` + `./install.sh` or `cargo build --release` | `install.sh` in a checkout builds with `cargo` when it is installed and otherwise downloads the prebuilt binaries (`--build-from-source` forces a source build) | Python 3.11+ for `xiryu-forge/delegate.py` |

**Native** and **delegated** are defined in [Native `xiryu` vs `python3 xiryu-forge/delegate.py`](#native-xiryu-vs-python3-xiryu-forgedelegatepy).

### Requirements
* OS: Linux (`x86_64` / `aarch64`), macOS on Apple Silicon (`arm64`), or native Windows (`x86_64-pc-windows-msvc` — core `.xry`, declarative `.toml` DSFLs, `tt_bridge`, and bounded live Python DSFLs supported; on Windows, **WSL2 (Ubuntu/Debian)** remains recommended if you need `apt install cadical`, `install.sh`, `fork`-parallel Python DSFL gates, or HMAC gate caching)
* On Windows, the four Rust executables in the v0.3.3 to v0.3.5 x86_64 archives require `VCRUNTIME140.dll` (Microsoft Visual C++ runtime).
* Python 3.11+ (standard library only; no `pip` dependencies): only for `python3 xiryu-forge/delegate.py`, for the commands the native binary delegates to it, and for the test suite. The native binary from the release archive needs no Python. `python3 xiryu-forge/delegate.py` hosts only the delegated commands (Issue #137), plus `PY_REF_ONLY = {"guard", "trace attest", "trace refine"}` (retaining `guard`, `trace_refine.py`, `trace_concurrent.py`, and `source_attest.py` for parity tests). Those that verify (`check` incl. `--json` and `--domain`, `domain check` / `verify`, `guard`) also need the Rust `xiryu-forge` binary (built in `xiryu-forge-rs/`, or the one in the release archive): there is no pure-Python fallback. `domain list` and `--help` run without it (the entire `trace` group — `trace check`, `trace refine` incl. `--concurrent`, `trace attest`, and `trace --help` — is native).
* CaDiCaL SAT solver — **bundled** in the single release archive (`mise`, `install.sh --prebuilt`, `install.ps1`): `cadical` (pinned revision, MIT, see `THIRD_PARTY_LICENSES`) ships next to `xiryu`, so nothing else to install. Otherwise: `brew install cadical` on macOS, `sudo apt install cadical` on Debian/Ubuntu, or `cadical.exe` on Windows
  * xiryu looks for the solver in the `XIRYU_CADICAL` environment variable first, then for `cadical` (`cadical.exe`) in the same directory as the running native `xiryu` / `xiryu-forge` binary (the Python runner: next to the resolved `xiryu-kernel`), then for `cadical` on `PATH`
    (e.g. `export XIRYU_CADICAL=/opt/cadical/bin/cadical`). If it is not found, xiryu prints a one-line error and exits with code 2.
* Rust (`cargo`): **optional** — `install.sh` automatically downloads SHA-256-verified prebuilt kernels from GitHub Releases on Linux (`x86_64` / `aarch64`) and macOS on Apple Silicon (`arm64`), since v0.3.3 GitHub Releases also publish a `windows-x86_64` `.zip` archive (v0.3.2 and earlier have none), and `cargo` is only needed if you pass `--build-from-source` / `--debug` or build from source on another target.

### mise (single release archive, no Python / Rust / CaDiCaL setup)

```bash
mise use -g github:CAPHTECH/xiryu     # Linux (x86_64 / aarch64), macOS (Apple Silicon only), Windows (x86_64)
xiryu --version
xiryu check path/to/spec.xry
```

Since [v0.3.3](https://github.com/CAPHTECH/xiryu/releases/tag/v0.3.3), each release includes **one archive per platform**,
`xiryu-<platform>.tar.gz` (`xiryu-windows-x86_64.zip` on Windows), plus `SHA256SUMS.txt` for independent verification.
In the [v0.3.3 installation checks](docs/release-checklist.md), mise 2026.10.13 used the asset digest
from the GitHub API to verify the download.
Each archive contains `xiryu`, `xiryu-forge`, `xiryu-kernel`, `xiryu-tt`, a pinned `cadical`
(`.exe` on Windows), `THIRD_PARTY_LICENSES` (licenses of CaDiCaL and of the third-party code linked into the binaries) and `LICENSE`. Since v0.9.0 it also has `share/xiryu`: the Python sources of the delegated
commands and the agent skill. Linux binaries are fully static
(musl), so they also run on Alpine and old glibc distributions. The macOS archive
`xiryu-darwin-aarch64.tar.gz` includes an arm64 build of `cadical` linked only against system libraries. `xiryu` finds `cadical`, `xiryu-kernel` and `xiryu-tt` next to itself, so extracting the
archive anywhere and putting the directory on `PATH` is equivalent to the mise install. The release workflow
smoke-tests `xiryu check` on `.xry` specs from the extracted archive alone (no `PATH` / `XIRYU_*` solver); commands
that the native CLI delegates to `xiryu-forge/delegate.py` (see [Native `xiryu` vs `python3 xiryu-forge/delegate.py`](#native-xiryu-vs-python3-xiryu-forgedelegatepy))
need Python 3.11+ and run from `share/xiryu` next to the binary. With v0.8.1 and earlier they need a repository checkout (`XIRYU_HOME`).
DSFLs that you add with `xiryu domain new` are written to that `share/xiryu/domains`. `install.sh` and `install.ps1` keep them on an update;
with mise each version has its own directory, so copy them or set `XIRYU_HOME` to a checkout.
Use `install.sh` for the split archives in v0.3.2 and earlier. On Linux x86_64, `mise use` for v0.3.2
installed only `xiryu-forge`, so `mise which xiryu` failed. `mise use xiryu` (short name) needs the registry entry described in
[Distribution channels](#distribution-channels-mise-registry--aqua--pre-commit).

### install.sh / install.ps1

macOS releases support Apple Silicon only. Run `install.sh` in a native shell where `uname -m` prints `arm64` to select the prebuilt archive.

```bash
curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh
```

This downloads and SHA-256-verifies the single release archive `xiryu-<platform>.tar.gz` (`xiryu`, `xiryu-forge`, `xiryu-kernel`, `xiryu-tt` and the bundled `cadical`, the Python sources and the agent skill; for releases up to v0.3.2 the older split `xiryu-kernels-*` / `xiryu-forge-*` archives without CaDiCaL) from GitHub Releases into `~/.local/share/xiryu`, and installs the `xiryu` CLI wrapper into `~/.local/bin/xiryu` (add `~/.local/bin` to `PATH` if needed; verify with `xiryu --version`). It clones the repository only for a source build (`--build-from-source`, or a platform without a release archive when `cargo` is installed) and for v0.8.1 and earlier, whose archives have no Python sources. Updating a clone from an earlier install replaces it with the archive's files. Domains added under `domains/` are kept, and the update stops if the clone has other edited or added files. Any unexpected, missing or linked archive member, or a SHA-256 mismatch, aborts the install. On native Windows, `install.ps1 -Prebuilt` does the same with `xiryu-windows-x86_64.zip` into `%LOCALAPPDATA%\xiryu\bin`. Options:
* `--install-skill` also installs the AI agent skill to `~/.agents/skills/xiryu` (or use `gh skill install CAPHTECH/xiryu xiryu`)
* `--build-from-source` forces local compilation with `cargo build --release` instead of downloading prebuilt binaries
* `--prefix /custom/prefix` chooses another install prefix
* `--uninstall` removes the CLI wrapper and the install directory if `install.sh` created it, including domains you added there

### macOS Gatekeeper (unsigned binaries)

The release binaries are **not yet code-signed or notarized** by Apple (arm64 binaries carry only the linker's ad-hoc
signature). Gatekeeper only blocks files that carry the `com.apple.quarantine` attribute, which browsers and some
archive tools add. Downloads by `mise`, `install.sh` (`curl`) and `aqua` are normally not quarantined, so the binaries
run directly. If macOS reports that `xiryu` (or `cadical`, `xiryu-kernel`, ...) "cannot be opened because the developer
cannot be verified", either remove the attribute from the extracted directory, e.g.

```bash
xattr -dr com.apple.quarantine ~/Downloads/xiryu-darwin-aarch64
```

or allow it once via *System Settings → Privacy & Security → Open Anyway*. Signing with a Developer ID certificate and
notarizing the macOS archives in `release.yml` is the planned follow-up (it needs Apple Developer credentials as
repository secrets); until then, verify downloads against `SHA256SUMS.txt`.

### From source (local checkout)

```bash
git clone https://github.com/CAPHTECH/xiryu.git
cd xiryu
./install.sh                  # builds target/release kernels and links ~/.local/bin/xiryu
# Or build manually and invoke directly:
cd xiryu-kernel && cargo build --release && cd ..
```

`python3 xiryu-forge/delegate.py` resolves kernels via `XIRYU_KERNEL` / `XIRYU_TT`, then whichever executable of `xiryu-kernel/target/release/` and `xiryu-kernel/target/debug/` (of the checkout containing `xiryu-forge/delegate.py`) is newer (preferring `release` when both match); if neither is built, it prints a one-line `[xiryu] ERROR` and exits with code 2. The native `xiryu` binary uses `XIRYU_KERNEL` / `XIRYU_TT`, then the kernel next to itself when it is not a checkout build (the release-archive layout), then the newer `release` / `debug` build of the checkout (`XIRYU_HOME`, or the nearest directory above the binary that contains `xiryu-forge/delegate.py`), then the kernel next to itself, then `PATH`. When it delegates a command to `xiryu-forge/delegate.py` and that checkout has no kernel build of its own, it passes the kernels next to itself as `XIRYU_KERNEL` / `XIRYU_TT` (a value you set is kept), and likewise the `xiryu-forge` next to itself as `XIRYU_FORGE`.
`python3 xiryu-forge/delegate.py` resolves the Rust forge via `XIRYU_FORGE`, then the newer of `xiryu-forge-rs/target/release/xiryu-forge` and `xiryu-forge-rs/target/debug/xiryu-forge`; for the commands that use it (see Requirements) the forge is mandatory, so a missing, stale or unusable one is a one-line `[xiryu] ERROR` with exit 2 (there is no pure-Python fallback).
Rebuild after every source update: before it gives a kernel any certificate or proof, each run asks it once for its
protocol (`xiryu-kernel --protocol` must print exactly `xiryu-kernel protocol 2`, `xiryu-tt --protocol` exactly
`xiryu-tt protocol 2`, exit 0). A binary built from older sources answers differently (the path-only kernel prints its
usage), and xiryu stops with `[xiryu] ERROR: kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build`
(exit 2) instead of reading a verdict from it.

---

## Native `xiryu` vs `python3 xiryu-forge/delegate.py`

Use `xiryu` for all commands. The root `xiryu.py` script was retired in Issue #137 P11. `python3 xiryu-forge/delegate.py` (Python 3.11+, standard library only) is the internal
host of the **delegated** rows. Its `check` command also accepts core and declarative specs, including JSON output.
Only the native binary runs `meta`, `forge`, `prove`, `refine`, `diff`, `capability`, `ambiguity`, `judgment`, `structure`, `domain init` / `extract` /
`sql-extract` / `new` and the declarative gate (`domain check <declarative DSFL>`). The Python CLI’s
verification core is the Rust `xiryu-forge` worker, which the verifying commands require.
Python clients also use the worker to load declarative schemas (including local `domain.toml` files in `domain list`) and compile `.dsl` specs.
The entire `trace` group (`trace check`, serial and `--concurrent` `trace refine`, `trace attest`, and `trace --help` / group usage errors) runs natively in Rust since Issue #137 P4b and Issue #457 Steps 1–3 (`trace_refine.py`, `trace_concurrent.py`, and `source_attest.py` remain in `xiryu-forge/` as `PY_REF_ONLY` parity references).
The native `xiryu` binary (Rust) runs the **native** rows itself and re-runs the **delegated** rows as `python3 xiryu-forge/delegate.py <same arguments>`, passing
stdout, stderr and the exit code through unchanged (on Unix, a child killed by signal N gives `128 + N`). It finds the Python sources
through `XIRYU_HOME` (set by the `install.sh` wrapper), then `share/xiryu` next to the binary (the release archive), then a directory above the binary that contains `xiryu-forge/delegate.py`, and
Python through `XIRYU_PYTHON` or `python3` / `python` (3.11+) on `PATH`. Without them a delegated command prints one
line `[xiryu] ERROR: <command> is not implemented in the native binary and runs through xiryu-forge/delegate.py, which needs ...` and
exits 2, and a Python DSFL name such as `approval_flow` gives `[xiryu] ERROR: unknown domain "approval_flow" (no xiryu
checkout found: ...)` (exit 2). So the release archive runs every row when Python 3.11+ is available, and only the native rows without it (v0.8.1 and earlier: only the native rows).
For the native rows the native binary is the reference: its exit codes and output are pinned by the goldens in
`tests/golden/` (checked by `tests/test_golden.py`; see [tests/golden/README.md](tests/golden/README.md)) and by native-only
tests. `python3 xiryu-forge/delegate.py` gave the same exit codes on the golden corpus when it was recorded (Phase 1a); current parity tests compare selected `check` outputs, including JSON. Delegated rows are `xiryu-forge/delegate.py` itself.

<!-- cli-coverage:begin -->
| Command | Native `xiryu` | Notes |
| :--- | :--- | :--- |
| `check` | native | `.xry` (incl. opt-in `--proof-bundle` export and solver-free `--recheck-bundle` for `bmc`), declarative DSFLs (`--domain` built-in template or `.toml`), built-in native Tier 2 `VerifiedDomain` `sql_migration` (`.sqlm`, incl. extension auto-lookup, Issue #425), and external stdio plugins (`--frontend-plugin MANIFEST`, `xiryu-frontend/v1`, unsandboxed; [docs](docs/frontend-plugin.en.md)) |
| `check --domain <Python DSFL>` | delegated | `domains/<name>/` without `domain.toml` (not registered native): the shipped `approval_flow` (`.aflow`) and custom DSFLs from `domain new` |
| `check --json` / `check --json-out` | native | `xiryu-check/v1` for `.xry` and `xiryu-domain-check/v1` for declarative DSFLs, native `sql_migration`, and external stdio plugins (optional `--evidence` adds `xiryu-evidence/v1`, `surface: "native_verified_domain"` for `sql_migration` and Tier 2 plugins). Python DSFLs still delegate ([JSON reports](docs/agent-output.en.md)) |
| `meta` | native | `--domain` accepts declarative DSFLs and native Tier 2 `VerifiedDomain` plugins (`sql_migration`; `--frontend-plugin` also supported); other Python DSFLs are rejected with exit 2. Excludes `#: x.meta.role: synthetic` targets by default (pass `--include-synthetic` to audit them), groups by `#: x.meta.group`, surfaces `#: src:`, and discloses `#: x.frontend.origin` Tier 1 trusted boundaries. Use [`--obs obs.toml --json-out report.json`](skills/xiryu/references/distinguish.md#classify-meta-survivors) to classify survivors. Only exhaustive search establishes equivalence under the chosen observations. Classification preserves the audit score and exit code. Use separate files for the observation contract and report. |
| `forge` | native | |
| `prove` | native | `--domain` accepts declarative DSFLs only; Tier 2 native `VerifiedDomain` plugins and `--frontend-plugin` reject with exit 2 (`xiryu-tt` is not extended for domains) |
| `compose` | native | Compose declarative DSFLs or Boolean .xry files in TOML or JSON. Inspect regression paths and run `test plan generate --compose MODEL [--depth N] [--max-tuples N] --out DIR` on SAFE products. Add `--against OLD --observe OWNER` to [replay a difference on both versions](skills/xiryu/references/composition.md#replay-one-difference). Use [`--shortest-common`](skills/xiryu/references/composition.md#find-the-shortest-shared-input) to minimize all requests, including hidden ones. [`--cover-differences`](skills/xiryu/references/composition.md#cover-multiple-differences) generates a suite covering distinct first differences. [Summarize the paired replays](skills/xiryu/references/composition.md#summarize-paired-replays) with `test plan summarize DIR OLD_REPORT MODEL_REPORT` to see both case results per difference. [Checkout example](skills/xiryu/references/composition.md) |
| `diff` | native | Shortest distinguishing finite history for two declarative DSFL versions under `--domain`, or one spec across `--old-domain` / `--new-domain` (optional `--allow` with DRAT certification) |
| `capability` | native | Action-sequence reachability (`capability`) and conditional enabledness (`must_enable`) on a declarative DSFL |
| `ambiguity` | native | Search one finite-state safety model (`.xry` or declarative DSFL) for observationally diverging execution pairs on identical initial state and external inputs (`--max-findings N` batches distinct divergences for `judgment --from-ambiguity`) |
| `judgment` | native | Present `diff`/`ambiguity` examples to stakeholders, store explicit human decisions (`xiryu-judgments/v1`), re-check against future specs, and detect baseline tampering (`--baseline`) |
| `refine` | native | `.xry`, declarative DSFLs, and native Tier 2 `sql_migration` (`.sqlm`), including ranking, deadlock freedom and liveness |
| `structure` | native | `.xry`, declarative DSFLs, and native Tier 2 `sql_migration` (`.sqlm`). Other Python DSFLs exit 2: audit the `.xry` of `check --domain NAME --emit-xry` |
| `trace check` | native | trace conformance (Issue #13, plus `--map` declarative `xiryu-trace-map/v1` log projection, projection/coverage reporting, zero-matched drift detection and `--require-action`), native since Issue #137 P4b, including its `--help` and usage errors (`trace check --bogus`). `trace --help` and `trace` group usage errors are native since Issue #457 Step 3 |
| `trace refine` | native | serial trace refinement and `--concurrent` linearizability checking (`docs/trace-concurrent.en.md`) over finite abstract belief sets with `obs.toml` projection, `--domain` declarative specs (serial only; 1-step DRAT TV), `--check-properties` (serial only), `--strict-obs`, and `--emit-certificate` (`xiryu-kernel` DRAT check; kernel rejection exits `4` `REJECTED` with zero certificates written). Native since Issue #457 Steps 1 and 3 (`trace_refine.py` and `trace_concurrent.py` retained in `PY_REF_ONLY` as parity references) |
| `trace attest` | native | `#: src:` x LCOV source-execution attestation (Issue #29 Phase 2; native since Issue #457 Step 2, `source_attest.py` retained in `PY_REF_ONLY` as parity reference) |
| `conformance` | native | stdio conformance driver, serial and parallel, and action-contract export (Issue #29 Phase 4, Issue #163; 1-step DRAT TV for `--domain`) |
| `distinguish` | native | Shortest observationally distinguishing input sequence for two deterministic models or `#4` `meta` mutations under `obs.toml`, plus `#29` stdio replay (Issue #163). The search checks all driven actions at the current depth before returning a witness, even when the visited-state budget fills. |
| `guard` | native | Built-in and custom `config_policy` packs (Compose, Kubernetes, Terraform) and `sql_migration` packs (`postgres`, `mysql` and custom `extractor = "sql_migration"` packs), including JSON, SARIF, waivers and 1-step DRAT TV with no Python required. See [guard](docs/guard.en.md). |
| `contract` | native | PR contract gate (`contract check [--allow-exec] [PATH]`): reads `xiryu-contract.toml` (`xiryu-contract/v1`) and runs spec health (`check --evidence` + optional `capability` / `structure`), change drift (`diff` + `judgment --baseline` with `--base-ref`), mapped `trace check`, and optional grounding checks (`[contract.meta]`, unsandboxed `[contract.conformance]` requiring `--allow-exec`, and `[contract.extracted_source]`), emitting `grounding` on every contract in `xiryu-contract-report/v1` and `xiryu-contract-evidence/v1`, plus SARIF 2.1.0 and Markdown. See [contract gate](skills/xiryu/references/contract-gate.md). |
| `domain list` | native | built-in templates and declarative `domains/*/domain.toml` |
| `domain list` (checkout has Python DSFLs) | delegated | so their gate status is shown; native listing if Python is not found |
| `domain check` | native | declarative DSFLs |
| `domain check <Python DSFL>` | delegated | e.g. `domain check sql_migration` |
| `domain verify` | native | declarative DSFLs |
| `domain verify <Python DSFL>` | delegated | |
| `domain new --declarative` | native | |
| `domain new` (Python DSFL) | delegated | the two LLM calls and writing `domains/<name>/` are native; the acceptance gate (`domain check <name>`) runs through `xiryu-forge/delegate.py` |
| `domain init` | native | |
| `domain extract` | native | Compose / Kubernetes / Terraform |
| `domain sql-extract` | native | writes `.sqlm`; checking it (`check --domain sql_migration` or `check file.sqlm`) also runs natively via Tier 2 `VerifiedDomain` |
| `test <plan, triage, diagnose>` | native | (optional / exploratory) Plan generation, comparison, guidance and reduction, collecting PBT failures and diagnosing requirement gaps. The drivers run without Python too. |
| `test` | delegated | (optional / exploratory) `source` and `mutate`: source review and implementation mutations (Python 3.11+). They call the native binary for models, plans and replays. `rank` is native except for its source review, which runs `test source` and exits 2 without Python. |
<!-- cli-coverage:end -->

The native CLI groups `xiryu --help` into Standard workflow, Single-model & advanced, and Exploratory & helpers (keeping the exact `{...}` usage line for compatibility), and supports one-shot requirements auditing via `xiryu check --audit` (schema `xiryu-audit/v1`, single-parse/validation reuse across `check`, `capability`, `ambiguity`, and `structure` — 1-step DRAT TV applies to declarative, Tier 2, and plugin models, not core `.xry` — while `meta` re-parses mutated clones of the in-memory primary source and may still resolve includes/schemas from disk; opt-in flags: `--audit-req`, `--audit-observe` with required `--audit-input-actions` where unspecified actions are inferred as `internal` by action index and disclosed in `scope` and `action_partition`, `--audit-structure`, `--audit-meta`, `--audit-strict`; unrequested stages disclosed as `NOT_REQUESTED`, skipped after `check` failure as `SKIPPED`; `NO_DIVERGENCE` is bounded to the search horizon).

The native CLI continues to delegate a bounded reachable set of commands to `xiryu-forge/delegate.py` (tracked in `DELEGATION_DEBT_INVENTORY` in `xiryu-forge-rs/src/audit_spec.rs`, updated for #457): `test source` / `mutate` and the source review of `test rank`, and custom Python DSFLs (`--domain <Python DSFL>`). `xiryu-forge/delegate.py` also retains the reference-only `guard` implementation for parity tests (not reachable from the native CLI) and `trace_refine.py`, `trace_concurrent.py`, and `source_attest.py` as `PY_REF_ONLY` parity references for #457 Steps 1–3. The entire `trace` group (`trace check`, `trace refine` serial and `--concurrent`, `trace attest`, `trace --help`) and both configuration and SQL `guard` packs run natively (#137, #375, #457). Python DSFL gates, cache validation and determinism probes also
stay in Python (#54). The separate `refine` and `structure` commands run natively on .xry and declarative inputs (#53).

Since Issue #425, `sql_migration` (`.sqlm`) is registered as a built-in native Tier 2 `VerifiedDomain` across `check`, `meta`, `refine`, `diff`, `structure`, `capability`, `ambiguity`, and `conformance` (with zero Python required, direct 1-step DRAT TV between isolated Path A `sql_migration::translator` and Path B `sql_migration::reference`, `native_domain+tv(+explore)` assurance, and residual correlated-misreading risk disclosed in `unmodeled`; `prove --domain sql_migration` rejects cleanly with exit 2). `domain check sql_migration` and `domain verify sql_migration` remain delegated to the Python DSFL acceptance gate (`domains/sql_migration/`). `xiryu guard postgres|mysql` (and custom `sql_migration` packs) continue to run natively in Rust (`xiryu-forge-rs/src/sql_migration/`). `xiryu-forge/delegate.py` retains the Python reference `guard` only for parity tests (per `tests/test_cli_coverage.py`). `tests/test_cli_coverage.py` checks this table against both CLIs:
the subcommands of the native `--help` (and of `xiryu trace --help`); for every row, whether the native binary really
runs it itself or hands it to `xiryu-forge/delegate.py` (with a stub `xiryu-forge/delegate.py` that records its arguments and exit code); that
`xiryu-forge/delegate.py --help` lists exactly the commands the delegated rows hand to it; and the exit-2 messages without a checkout.

In both CLIs, `--auto-steps` takes the next argument as `MAX` only if it is an integer
(`check --auto-steps spec.dsl` means `--auto-steps 32 spec.dsl`); `--help` of a native row prints the usage and exits 0
with or without a checkout; the native binary follows these argparse rules (Python 3.12+) for help (pinned for every
natively parsed command by `tests/golden/help_detection.json`, frozen from argparse when both CLIs still had them): `-h`, `--help`,
an unambiguous prefix of `--help` (`--he`) and `-h` in a cluster of short flags (`-hx`, `-vh`) print the usage,
`--help=x` is an error (exit 2), a `--help` after `--` is a positional, and an earlier argparse error in the line (a bad
option value, a missing value, an ambiguous prefix) wins over it.

When deciding whether to show help, the native binary accepts Unicode 15.0 decimal digits in integer and
floating-point options, as Python 3.12 does (e.g. `meta --depth ٢ -h`). An unknown option before a natively
parsed subcommand still allows help. For example, `--bogus domain init out.toml -h` prints the help for
`domain init` and exits 0. Without `-h`, the same command exits 2. Neither invocation writes `out.toml`.
A `--` before a subcommand ends option parsing for the parent only. For instance, `-- check -h` shows help
for `check`, while `check -- -h` treats `-h` as a file name.

For ordinary commands, use ASCII digits and spell out long option names. The native binary rejects abbreviations
such as `--dom`. A bare `--domain NAME` means `domains/NAME/` or the built-in template `NAME` even when
the current directory has a file or directory called `NAME` (write `./NAME` or a `.toml` path for a local schema).

## Exit codes

Read the status line (`[xiryu] Result: ...`) as well. Details per status: [Results and exit codes](#results-and-exit-codes).

<!-- exit-codes:begin -->
| Command | 0 | 1 | 2 | 3 | 4 | 5 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `check`, `forge`, `check --domain`, `domain verify` | `VERIFIED` | `VIOLATION` | `SPEC ERROR` / `ERROR` (incl. `DOMAIN MISMATCH`) | `INCONCLUSIVE` / `VACUOUS` | `REJECTED` | |
| `meta` | Base `VERIFIED`, checks executed, no failing findings | Unallowed `SURVIVED`, no checks executed, `--strict` findings or other audit failure | `SPEC ERROR` / `ERROR` (incl. a Python DSFL given to `--domain`) | base `INCONCLUSIVE` / `VACUOUS` (`--domain` / `--frontend-plugin`) | base `REJECTED` (`--domain` / `--frontend-plugin`) | |
| `prove` | `VERIFIED` | `REJECTED` | `ERROR` | | | |
| `structure` | `PASS` | `FAIL` | `SPEC ERROR` / `ERROR` | `VACUOUS` | `REJECTED` | |
| `compose` | `SAFE` / `MATCH` | `VIOLATION` / `BLOCKED` / `CHANGED` | `ERROR` | `INCOMPLETE` | | |
| `diff` | `MATCH` / `ALLOWED` | `REMOVED` / `ADDED` / `CHANGED` / `OLD_ONLY_ACCEPTED` / `NEW_ONLY_ACCEPTED` | `SPEC ERROR` / `ERROR` / `BOTH_REJECTED` / `TV_FAILED` / `INCOMPARABLE` | `INCOMPLETE` | `REJECTED` | |
| `capability` | `SATISFIED` | `UNSATISFIED` | `SPEC ERROR` / `ERROR` | `UNREACHABLE` / `INCOMPLETE` | `REJECTED` | |
| `ambiguity` | `NO_DIVERGENCE` | `DIVERGENT` (decision material, not automatically a defect) | `SPEC ERROR` / `ERROR` (incl. `DOMAIN MISMATCH`) | `UNEXECUTABLE` / `INCOMPLETE` | | |
| `judgment` | `SATISFIED` / `RECORDED` / `PRESENTED` | `COLLISION` / `CONTRADICTORY` / `TAMPERED` | `SPEC ERROR` / `ERROR` (incl. `DOMAIN MISMATCH`) | `UNDECIDED` / `UNREACHABLE` / `INCOMPLETE` | `REJECTED` | |
| `refine` | `REFINES` | `REFINEMENT VIOLATION` | `SPEC ERROR` / `ERROR` | | `REJECTED` | |
| `trace check` | `CONFORMS` | `PROPERTY_VIOLATED` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | | | `INVALID_TRACE` |
| `trace refine` | `CONFORMS` | `REFINEMENT_VIOLATED` / `PROPERTY_VIOLATED` / `NON_LINEARIZABLE` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `COVERAGE_INSUFFICIENT` | `REJECTED` | `INVALID_TRACE` |
| `trace attest` | `ATTESTED` | `REFINEMENT_VIOLATED` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | | `UNATTESTED_SOURCE_EXECUTION` | `INVALID_TRACE` |
| `conformance` | `CONFORMS` (`--export-contracts`: written) | `CONFORMANCE_VIOLATED` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `COVERAGE_INSUFFICIENT` / `INCOMPLETE` | | `INVALID_TRACE` |
| `distinguish` | `DISTINGUISHED` / `MUTANTS_LISTED` | `REPLAY_MISMATCH` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `NO_DIFFERENCE` / `INCOMPLETE` | | `INVALID_TRACE` |
| `guard` | `PASS` (every check `VERIFIED`, or `VIOLATION` covered by a valid waiver) | `FAIL` (`VIOLATION`, `WAIVER EXPIRED`) | `ERROR` / `SPEC ERROR` / `DOMAIN MISMATCH` (incl. extraction, pack, waiver file errors) | `INCONCLUSIVE` / `VACUOUS` | `REJECTED` | |
| `contract` | `PASS` (every check across every contract passed) | `FAIL` | `ERROR` (incl. invalid manifest, missing file or `--base-ref`, Python DSFL, output collision) | `INCONCLUSIVE` | `REJECTED` | `INVALID_TRACE` |
| `domain check`, `domain new` | gate passed | gate failed | error | | | |
| `domain list`, `domain init`, `domain extract`, `domain sql-extract` | done | | error | | | |
| `test` | generated or complete | unsatisfied requirement or violation | `ERROR` | review or incomplete | | `INVALID_TRACE` |
<!-- exit-codes:end -->

`trace check --expect-violation` swaps 0 and 1 (`INVALID_TRACE` stays 5). Command-line usage errors exit 2 in every
command. The native `xiryu` and `xiryu-forge` binaries stop at a memory cap instead of aborting: an allocation over
`XIRYU_MAX_MEMORY_MB` MiB of heap (default 4096; `0` = no cap) ends the run with exit 2 and
`[xiryu] ERROR: memory limit of 4096 MiB exceeded; no verdict` (an allocation the system refuses below the cap:
`[xiryu] ERROR: out of memory (system allocator refused N bytes); no verdict`). The kernel and `xiryu-tt` are not
capped. A command prints its result only once the whole output (trace, scope line, `--json-out` report) is built,
so the spec that hits the cap prints no verdict; with several specs in one `check`, the results of the specs before
it stay on stdout, as they do for a per-spec SPEC ERROR, and the spec that hit the cap shows only its `=== spec ===`
header (there is no `Summary`). The solver processes it started directly (CaDiCaL, `xiryu-kernel`, `xiryu-tt`) are
killed; processes those start (for example behind a wrapper script set as `XIRYU_CADICAL`) are not, nor is a solver
caught in the instant between its start and its registration. Its temporary directories are left in the temp
directory. Raise the cap for a legitimately large spec; see
[docs/dsl-reference.en.md](docs/dsl-reference.en.md) for the parse-time limits that usually stop such specs first. On Unix, the native binary reports a delegated `xiryu-forge/delegate.py` that was killed by signal N as exit `128 + N`;
SIGTERM / SIGINT / SIGHUP sent to the native process are forwarded to that child, and the native process then ends
by the same signal, so `kill -TERM <native PID>` shows 143 in a shell and leaves no `xiryu-forge/delegate.py` behind.

SIGHUP, SIGINT and SIGTERM (Windows: Ctrl-C and Ctrl-Break) end what the native binary started (CaDiCaL, the kernels,
an LLM command, the implementation under test, Python) and remove its temporary directories. A long search stops
after about a second. On Unix, an LLM command first gets the signal itself and half a second to end what it started;
programs started by an LLM command or by a solver wrapper are otherwise not ended. A forced end cannot clean up:
after `kill -9` the started programs keep running, and temporary directories stay on every system. On Windows
the native binary runs in a Job Object (kill on close), so what it started also ends after `taskkill /F`; this is
best effort: if the job cannot be set up (for example, inside a job that does not allow it), those programs can
outlive it.

## CI guard: `xiryu guard` and the GitHub Action

`xiryu guard <pack> [target ...]` runs extract -> default policy -> check in one command. A pack is a data-only
`.toml` file (built-in: `k8s`, `k8s_rbac`, `compose`, `openapi`, `aws_iam`, `terraform`, `postgres`, `mysql`) that selects one of the two bundled
extractors and lists the checks; it cannot run commands. Other extractors only through a pipe
(`terraform show -json plan.out | xiryu guard --from-stdin terraform`). Waivers need a target, a check and a reason
(expired ones fail; `--strict` lists and audit-logs every waiver), `--sarif` writes SARIF 2.1.0, and
[`action.yml`](action.yml) runs it in GitHub Actions (pin the action to a commit SHA). Details, limits and exit codes:
[docs/guard.en.md](docs/guard.en.md); real-repository results: [docs/guard-corpus.md](docs/guard-corpus.md).

---

## Concept & Name Origin

Named after **Sairyu (犀龍)**, the dragon of the Izumi Kotarō legend of Azumino, Nagano, Japan. She is Kotarō's mother, who broke through the mountains with him to drain a lake and open the Azumino plain. The Sai River (犀川) is often said to be named after her, though other etymologies exist; one, for example, derives it from *sakigawa* (拆川, "the river where the mountains were split"), later pronounced *saigawa*. In the legend, Sairyu is a single dragon. xiryu borrows the two characters of the name as a metaphor for its two layers:
* **犀 (*sai*): `xiryu-kernel` & `xiryu-tt`.** These zero-dependency Rust proof checkers form the Trusted Computing Base (TCB). The line budgets are 493 for `xiryu-kernel/src/main.rs` and 971 for `xiryu-kernel/src/bin/xiryu-tt.rs`, including comments, blank lines and unit tests. Kani-only code is counted separately. Only parts of each kernel are formally checked: for `xiryu-tt`, a Lean model of its algorithm is proved sound and the model is proved consistent; the link from the model to the Rust code is informal (see [Self-Verification](#self-verification--chain-of-trust)).
* **龍 (*ryū*, dragon): `xiryu-forge`.** Untrusted AI-assisted frontend that translates natural language requirements or domain specs across xiryu's **five language surfaces** into CNF / DRAT obligations or dependent-type proof terms:
  1. **Core `.xry`**: narrow-waist state-transition IR and direct specification language (`bmc`, `induction`, `ltl`, `ltl_complete`).
  2. **Declarative DSFLs (`.toml` + `.dsl`)**: **standard recommended** zero-Python domain layer (`workflow`, `state_machine`, `protocol`, `security_protocol`, `cluster`, `config_policy`, `db_migration`, or custom `.toml`), parsed by `xiryu-decl-ir` and lowered independently by `xiryu-decl-xry` and `xiryu-decl-semantics` (including opt-in named `sequence` blocks with step-name `enum` PCs via `[features] sequences = true`, `examples/declarative/sequence_flow.toml`, and `[steps.*]` multi-step expansion macros verified by `xiryu domain check db_migration` / `cluster`). The native engine checks one-step equivalence with DRAT and cross-checks the result with explicit search.
  3. **Custom Python DSFLs (`domain_engine.py`, e.g. `domains/approval_flow/` and `domains/sql_migration/`)**: **canonical reference / escape hatch** for free-form domain syntax (such as `.aflow` RBAC/SoD workflows and `.sqlm` concurrent zero-downtime SQL schema migrations lowered from real `migrations/*.sql` via `domain sql-extract`) backed by an independent `reference.py` (`evaluate()` + `semantics()`) and 1-step DRAT TV (use declarative `workflow` / `.toml` DSFLs for standard project workflows).
  4. **Safety Refinement (`map.txt` / `refine`)**: stuttering simulation checks between `.xry` or declarative `.dsl` (`--domain` / `--design-domain` / `--req-domain`) specs, certified via DRAT by `xiryu-kernel`.
  5. **Dependent-Type `.xrytt` (`prove`)**: standalone unbounded $\forall n \in \mathbb{N}$ inductive proofs (`examples/tt_universal/universal_invariants.xrytt`) **and** an active proof bridge (`prove --equiv` / `--implies [--nat-var NAME=LO..HI ...] [--domain ...]`, `xiryu-forge-rs/src/tt_bridge.rs`, `examples/poc_tt_bridge/macro_laws.xrytt`) machine-checking propositional boolean, bounded-`Nat` arithmetic, and declarative macro laws in `xiryu-tt`.

By separating synthesis from verification (the **de Bruijn criterion** applied to AI), `xiryu` extracts mathematical certainty from untrusted AI outputs.

---

## Supported Formal Methods (v0.3)

| Method | Kernel | Capabilities |
| :--- | :--- | :--- |
| **Static Constraint Verification** | `xiryu-kernel` (DRAT) | RBAC policies, feature-flag conflicts, business rule consistency |
| **Bounded Model Checking (BMC)** | `xiryu-kernel` (DRAT) | State-transition safety within $K$ steps (every depth $0..K$ is checked) with shortest-depth counterexample traces |
| **k-Induction** | `xiryu-kernel` (DRAT) | **Infinite-step** safety proofs with `enum` and bounded `int` arithmetic (`+`, `-`, `<`, `<=`, `>`, `>=`, `==`, `!=`); a failed inductive step is reported `INCONCLUSIVE`, never as a proof or a violation |
| **Linear Temporal Logic (LTL)** | `xiryu-kernel` (DRAT) | Fair bounded & **unbounded** liveness (`eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`): `mode ltl` searches fair lassos within $N$ transitions; `mode ltl_complete` adds a DRAT-certified simple product-path completeness check for `INFINITE-STEP VERIFIED` proofs (`--auto-steps` finds `steps` automatically) |
| **Action Modeling & Modular Specs** | `xiryu-forge` (Tseitin CNF) | Full boolean expressions (`and`, `or`, `not`, `->`, `<->`, `()`, `true`, `false`), `var ==/!= var` & `enum ==/!= enum`, bounded `int` arithmetic/comparisons (symmetric out-of-range constant `SPEC ERROR`), `rule`/`assume`, `forbid`/`invariant`, `unchanged(...)` & positive top-level `havoc(...)`, `action name: guard => effect` with automatic frames, finite `map`/`set`/`rel` (single- and multi-key cells `m[k]` / `r[k1,k2]`, read-only symbolic indexing `m[x]` / `r[x,y]`, whole-map `m ==/!= n`), single- and multi-parameter indexed actions `action a(k1 in m1, ...)` with bound-variable `u ==/!= v` and explicit indexed-action fairness (`a(k)`, `some a`, `each a` for `fair`/`weak_fair`/`strong_fair`), quantifiers `forall` / `exists` / `count(k in m: ...) <op> c` (`check` / `trace check` / `meta` / `structure` / `refine` / `conformance` / `trace refine` incl. whole-map `object(...)` projection / `trace attest`), trailing `#` comments (whitespace-separated on `include`), and multi-file `include` / `check spec1.xry spec2.xry` |
| **Meta-Verification** | `xiryu-forge-rs/src/xry_meta.rs` & `decl_meta.rs` | Mutation testing of `.xry` (`rule`/`assume`/`trans`/`action`/fairness) and declarative `.dsl` (`meta --domain`: BFS reachability + guard/conjunct/`apply`-effect/config mutations, `# meta:allow-redundant`) to catch weak, redundant, or vacuous checks |
| **Mathematical Structural Auditor** | `xiryu-forge-rs/src/cli/structure_audit.rs` + `xiryu-kernel` | DRAT-certified structural & algebraic auditing (`structure [--domain D] [--strict]`) across 6 pillars: 1-state guard partition `coverage` + reachable BFS deadlocks (`--terminal`), 3-state intra-action `determinism` & pairwise `DISJOINT`/`CONFLUENT OVERLAP`/`CONFLICT`, 3-state semilattice `idempotence` (`stutter: {action}({action}(s)) == {action}(s)` vs `dedup-guarded` vs `mixed`), 5-state DRAT diamond `commutativity` (`COMMUTES (diamond + universal enablement, DRAT-certified)`, `COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)`, or `COMMUTES (DRAT diamond + reachable enablement)` vs `DIAMOND-SAFE` — on order-dependent enablement across static-`assume`/`rule` states incl. unreachable states, or on truncated BFS — vs `NON-COMMUTATIVE`), iterative Tarjan `scc` & terminal / non-initial absorbing `TRAP SCC` detection (`--max-states`), and 1-step inductive DRAT obligations (`--conserve`, `--monotone`, `--symmetry`) |
| **Safety Refinement** | `xiryu-forge-rs/src/cli/refine_cmd.rs` + `xiryu-kernel` | Stuttering safety simulation between `.xry` or declarative `.dsl` specs (`refine [--domain D] [--design-domain D1] [--req-domain D2]`), enforcing 1-step DRAT TV on declarative sides and certifying obligations via DRAT |
| **Dependent-Type Theorem Proving & Bridge** | `xiryu-tt` + `xiryu-forge-rs/src/tt_bridge.rs` | Unbounded $\forall n \in \mathbb{N}$ inductive proofs with `NatRec`/`EqRec` (`examples/tt_universal/universal_invariants.xrytt`) **plus** `prove --equiv` / `--implies [--nat-var NAME=LO..HI ...] [--domain D] [--name N] [-o OUT.xrytt]` synthesizing and kernel-checking nested-`NatRec` proofs for propositional boolean, bounded-`Nat` under explicit `LO <= x <= HI` range premises (`0 <= LO <= HI <= 16`, $2^b \cdot \prod (hi_i - lo_i + 1) \le 256$, literals `0..64`, `+`, `*`, `==`/`!=`/`<`/`<=`/`>`/`>=`, `type = "int"` macro params, strict `Bool` vs `Nat` separation, rejecting `-` on `Nat` with `exit 2`, proving `(Pi ... (Eq Nat (App bimp B_all ...) (Succ Zero)))` where `B_all` checks `le_nat x HI` and, when `LO > 0`, `le_nat LO x`, printing `Assumed Nat bounds (theorem premise): ...` on stdout without clamping `Nat`), and algebraic declarative macro laws (`examples/poc_tt_bridge/macro_laws.xrytt`) |
| **Declarative DSFLs (`.toml`, Recommended)** | `xiryu-forge-rs/crates/xiryu-decl-*` + `declarative_templates/` | **Standard recommended** single-file pure-TOML DSLs (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, `db_migration`) with capture-avoiding α-renamed `[exprs.*]`/`[effects.*]`/`[properties.*]` macros, bounded `pool`s, FIFO `queue`s, lossy/duplicating `bag`s, `bmc`/`induction`/`ltl`/`ltl_complete`, 1-step DRAT TV + explicit cross-check, and fail-closed `xiryu domain extract` for Compose / Kubernetes (20-Kind passive allowlist + `apiVersion`-validated `--ignore-kind`) / Terraform (parsing `for_each` bracket keys including dotted keys `x["a.b"]` bracket-aware; resolving `after_unknown` `vpc_security_group_ids` / SG / NSG attributes from `configuration` references when every reference points to a tracked target resource while failing closed with `exit 2` whenever any non-target/non-resource reference `local.*`/`var.*`/`data.*`/`module.<m>.<output>`/`count.*`/`each.*` is mixed in, or on opaque AWS `prefix_list_id(s)`, unknown/unresolved/ambiguous attached AWS SG IDs/names or single-target standalone SG rule / ENI attachment refs, GCP `INGRESS` allow firewalls missing all of `source_ranges`/`source_tags`/`source_service_accounts`, duplicate/unresolved/ambiguous `(resource_group_name, name)` Azure NSGs, and unmodeled Azure service tags; scanning explicitly attached SGs on `aws_*` resources — an omitted `vpc_security_group_ids` without `after_unknown` does not synthesize an implicit VPC `default` SG binding on the DB resource itself — and unioning AWS ingress CIDRs across `aws_security_group`/`aws_default_security_group` attachments by ID, expression ref, or unique SG `name` on tracked DB/data-store resources incl. `aws_memorydb_cluster` [conservatively port-agnostic across DB-attached ingress rules alongside standalone DB-port checks over `5432, 3306, 1433, 1521, 27017, 6379, 9042, 9200, 11211, 5984, 26257`] and compute/LB/broker/ENI resources across all 3 tiers: `public_db_exposed` → `has_public_ingress`, `broad_public_db_exposed` → `has_broad_public_ingress`, `external_db_exposed`; canonicalizing GCP VPC `network` names vs `self_link` URLs; keying Azure NSGs by `(resource_group_name, name)` and evaluating individual subnet/NIC Azure NSG `Allow` rules conservatively without `Deny` shadowing; and subtracting the 9 IPv4 and 5 IPv6 internal/non-unicast blocks while counting RFC 5737 TEST-NET blocks as external IPs) |
| **Custom Python DSFLs (Escape Hatch & SQL Migration)** | `domain_engine.py` + `domains/<name>/` + Rust forge `src/sql_extract/` (`sql_extract.py` is a thin wrapper) | **Canonical reference / escape hatch** (`domains/approval_flow/` `.aflow` and `domains/sql_migration/` `.sqlm` shipped, plus fail-closed `xiryu domain sql-extract` lowering PostgreSQL/MySQL `migrations/*.sql` + optional `releases.toml`/`.json` to `.sqlm` — rejecting `SERIAL`/`GENERATED`/non-constant `DEFAULT`/inline `UNIQUE`/`PRIMARY KEY` in `ALTER TABLE`, MySQL `ADD CHECK` and `ADD FOREIGN KEY ... LOCK=NONE`, column type changes, PG same-txn/same-stmt `NOT VALID`+`VALIDATE`/`CREATE INDEX`, and MySQL `--` without whitespace while trusting `-- xiryu:` deploy pragmas, `releases` `reads`/`writes` profiles, and single-statement autocommit outside `BEGIN...COMMIT`; `VERIFIED` bounded up to `horizon` steps in BMC) protected by a live/HMAC-cached differential (fixed + fresh seeds) and `faults.py` injection gate, independent `reference.py` evaluation, per-instance 1-step DRAT translation validation (`domain_tv.py`), and `structure --domain` structural/Tarjan-SCC auditing (which gates via `domain check` + 1-step DRAT TV + `reference` parse/semantics validation, skipping `reference.evaluate()` BFS) |

---

## More examples

From a checkout, with the native `xiryu` (installed, or `xiryu-forge-rs/target/release/xiryu`): the delegated rows of the
[table above](#native-xiryu-vs-python3-xiryu-forgedelegatepy) run through `xiryu-forge/delegate.py` (set `XIRYU_HOME` to the checkout when the binary
is not inside it, e.g. when installed with mise). `python3 xiryu-forge/delegate.py` runs only those delegated rows.

```bash
# Static RBAC verification                      -> VERIFIED, Detail: VERIFIED UP TO 0 STEPS (BMC), exit 0
xiryu check examples/poc_rbac/policy.xry

# Workflow Bounded Model Checking (BMC)          -> VERIFIED, Detail: VERIFIED UP TO 3 STEPS (BMC), exit 0
xiryu check examples/poc_approval/approval.xry

# Infinite-step safety proof (k-Induction)       -> VERIFIED, Detail: INFINITE-STEP VERIFIED (k-Induction), exit 0
xiryu check examples/poc_retry/retry_limit.xry

# LTL livelock detection (intentionally buggy spec) -> VIOLATION with a lasso trace, exit 1
xiryu check examples/poc_ltl/liveness_approval.xry

# Peterson's mutual exclusion safety & starvation-freedom (sharing peterson_model.xry via include)
xiryu check examples/poc_peterson/peterson_safety.xry examples/poc_peterson/peterson_liveness.xry

# Auto-increase `steps` on INCONCLUSIVE / VACUOUS (fair_run) up to a ceiling (default 32)
xiryu check examples/poc_peterson/peterson_liveness.xry --auto-steps

# Meta-verification (mutation testing; --depth N checks deeper BMC violations for induction)
xiryu meta --depth 6 examples/poc_approval/approval.xry

# Dependent-type theorem proving (unbounded ∀n ∈ ℕ proofs + boolean/bounded-Nat/macro proof bridge) -> VERIFIED (ALL THEOREMS QED), exit 0
# (`prove --domain` treats free boolean identifiers in expanded macros as independent boolean atoms for algebraic flag/macro laws; one-hot `state_machine` invariants are checked via `check --domain`)
xiryu prove examples/poc_theorem/add_zero.xrytt
xiryu prove examples/tt_universal/universal_invariants.xrytt
xiryu prove examples/poc_tt_bridge/macro_laws.xrytt
xiryu prove --equiv "require_before(paid, approved)" "not paid or approved" --domain workflow --name req_before_law
xiryu prove --implies "2 * q1 > n and 2 * q2 > n" "q1 + q2 > n" --nat-var n=1..5 --nat-var q1=0..5 --nat-var q2=0..5 --name quorum_overlap

# Mathematical structural content audit (DRAT-certified coverage, determinism, idempotence, commutativity, Tarjan SCCs, conservation/monotonicity/symmetry; declarative .toml DSFLs, and a Python DSFL through the .xry that `check --emit-xry` writes)
xiryu structure --domain protocol --conserve "stock + reserved + sold" examples/api/idempotent_saga_safe.dsl
xiryu structure --domain db_migration examples/db/expand_contract_safe.dsl
xiryu check --domain sql_migration --emit-xry safe.xry examples/db/expand_contract_safe.sqlm && xiryu structure --monotone mig_pc safe.xry

# Stuttering safety refinement (.xry <-> .xry, or declarative .dsl via --domain / --design-domain / --req-domain)
xiryu refine examples/refine/design.xry examples/refine/requirements.xry examples/refine/map.txt
xiryu refine --design-domain workflow --req-domain state_machine examples/api/payment_v2_design.dsl examples/api/payment_v1_req.dsl examples/api/payment_v1_v2_map.txt

# Forge .xry from natural language requirements and verify (calls a real LLM; exit code as for check)
xiryu forge examples/poc_approval/requirements.md -o out.xry --llm-cmd "claude -p"

# Declarative DSFLs (Recommended: .toml, all 4 modes bmc/induction/ltl/ltl_complete, zero Python required)
xiryu domain init ./my_flow.toml --template workflow
xiryu domain check examples/declarative/peterson_dsl.toml
xiryu check --domain examples/declarative/peterson_dsl.toml --auto-steps 20 examples/declarative/peterson_liveness.dsl
xiryu domain check cluster && xiryu domain check config_policy && xiryu domain check db_migration
xiryu check --domain cluster examples/infra/rolling_deploy_safe.dsl examples/infra/outbox_network_safe.dsl
xiryu domain extract auto examples/infra/fixtures/k8s_deploy_safe.yml -o extracted.dsl
xiryu check --domain config_policy examples/infra/k8s_policy_safe.dsl
xiryu meta --domain config_policy examples/infra/k8s_policy_safe.dsl
xiryu domain new my_flow requirements.md --declarative --llm-cmd "claude -p"

# Practical Showcase Suites across DB, API, Mobile & Web
xiryu check --domain db_migration examples/db/expand_contract_safe.dsl
xiryu check --domain protocol examples/db/write_skew_isolation_safe.dsl examples/db/soft_delete_fk_safe.dsl
xiryu check --domain protocol examples/api/idempotent_saga_safe.dsl examples/mobile/offline_sync_safe.dsl examples/mobile/token_refresh_safe.dsl examples/web/checkout_race_safe.dsl
xiryu check --domain workflow examples/api/multitenant_bola_safe.dsl

# Custom Python DSFLs & Zero-Downtime SQL Migration Extraction (see docs/domain-dsl.en.md and examples/README.md)
xiryu domain check sql_migration
xiryu check --domain sql_migration examples/db/expand_contract_safe.sqlm examples/db/soft_delete_fk_safe.sqlm
xiryu domain sql-extract examples/db/sql_pr_safe --releases examples/db/sql_pr_safe/releases.toml -o /tmp/pr_safe.sqlm
xiryu check --domain sql_migration /tmp/pr_safe.sqlm
xiryu domain check approval_flow
xiryu check --domain approval_flow examples/approval_flow/safe_workflow.aflow
xiryu domain new my_domain requirements.md --llm-cmd "claude -p"
```

`domain sql-extract` rejects backfills that assign SQL `NULL` or the target column itself, even through nested parentheses and supported casts (exit 2). See the [SQL backfill example](skills/xiryu/references/domain-dsl.md#sql-backfills).

## Results and exit codes

Read the status line (`[xiryu] Result: ...`), not only the exit code.

| Command | Status | Exit | Meaning |
| :--- | :--- | :---: | :--- |
| `check`, `forge` | `VERIFIED` | 0 | Every UNSAT certificate was accepted by `xiryu-kernel`. Every verdict (all statuses below) ends with one line `[xiryu] Scope: <scope>; unmodeled: <...>` stating the bound actually checked, or `not a proof ...` for INCONCLUSIVE / VACUOUS / REJECTED. The `Detail:` line states the scope: `VERIFIED UP TO N STEPS (BMC)` = no forbidden state (`forbid` / negated `invariant`) is reachable within N transitions; `INFINITE-STEP VERIFIED (k-Induction)` = safety at any depth; `NO LASSO WITHIN N STEPS (bounded LTL)` = no fair lasso within N transitions (bounded); `INFINITE-STEP VERIFIED (complete LTL, steps=N)` = no fair counterexample of any length (simple product-path completeness), under the `rule`/`assume` and fairness assumptions; deadlocking runs are never counterexamples. |
| | `VIOLATION` | 1 | Counterexample trace starting from `init` (solver model; before it is used it must assign every CNF variable exactly once and satisfy every clause, but it is not kernel-checked). BMC / k-induction traces end at the shallowest violating step. LTL traces have exactly N transitions (the requested bound, not necessarily the shortest lasso); the last step equals the `[LOOP START]` step. Traces are diff-compressed by default (title `Counterexample Trace: [diff: ...]`; Step 0 in full, later steps only the changed variables, `!v` = became false, `(no change)` = stutter); `check --full-trace` prints full states. `check --json` prints one compact line (schema `xiryu-check/v1`, also with `--json-out PATH`; with `--domain` schema `xiryu-domain-check/v1`). |
| | `SPEC ERROR` | 2 | Invalid `.xry`: one line `[xiryu] SPEC ERROR: <file>:<line>: <msg>` (or `line N: <msg>` from stdin, with 1-based line number when tied to a directive) on stderr, nothing verified. An error about the whole spec rather than one line (e.g. `mode bmc` with no `forbid` / `invariant`) is `[xiryu] SPEC ERROR: <msg>`, without the file name. (`forge` prints `[forge] Generated .xry is invalid: ...` instead.) |
| | `ERROR` | 2 | Missing CaDiCaL / kernel, unreadable input file, or a tool failure: CaDiCaL cannot be started, exits with a code other than 10/20, writes non-UTF-8 output, answers SAT with a missing, contradictory or clause-falsifying model, or answers UNSAT without a proof file; a kernel cannot be started, is killed by a signal or exits with an unexpected code. One line `[xiryu] ERROR: <msg>` on stderr, no `Result:` line. `forge` uses the same line for an unreadable requirements file, an unwritable `-o` file, an empty or unparsable `--llm-cmd`, and an LLM command that is not found, fails or writes non-UTF-8 output (on stdout or stderr). |
| | `INCONCLUSIVE` | 3 | `induction`: no violation within `steps` from `init` (kernel-certified), but the inductive step failed (CTI trace whose Step 0 may be unreachable; add helper `invariant` / `forbid` lines or increase `steps`). `ltl_complete`: no fair lasso within `steps`, but a simple product path of length `steps` still exists (increase `steps`). |
| | `VACUOUS` | 3 | The `init` + `rule`/`assume` constraints are contradictory (kernel-certified UNSAT at step 0), or, in `ltl` / `ltl_complete`, no fair infinite run with N transitions exists from `init` (fairness that cannot hold, every run deadlocks, or N too small; kernel-certified). Any VERIFIED would be meaningless. |
| | `REJECTED` | 4 | `xiryu-kernel` refused the solver's UNSAT certificate (of a verification phase or of the vacuity check): the proof does not establish UNSAT, or the proof/CNF does not parse (kernel exit 1 or 2). No conclusion either way. |
| `check --domain`, `domain verify` | as `check` (including the `[xiryu] Scope:` line, which here also names the evidence behind the verdict; witnesses are diff-compressed, `--full-trace` prints full steps), plus: | | A verdict is printed only when the translator's `.xry` passes the 1-step translation validation against `reference.py`'s semantics (`Detail:` `1-step translation validated (DRAT-certified; ...)`) and/or the independent `reference.py` search agrees (`cross-checked by independent reference: <STATUS>`). Every result except `REJECTED` has a mandatory line `[xiryu] Assurance: <level> (...)` (a `REJECTED` result, where the kernel refused the solver's certificate, is passed through without one): `translator+semantics+evaluate` (normal), `translator+evaluate` (translation validation not applied), `translator+semantics` (reference over budget, see below), `none` (not a verdict). Scope line and `--json`: [docs/agent-output.en.md](docs/agent-output.en.md). |
| | `VERIFIED (2-implementation agreement; explicit reference skipped)` / `VIOLATION (...)` | 0 / 1 | Weaker verdict: `reference.py`'s explicit search was over budget, so only the translator and `reference.py`'s `semantics()` agree (translation validation passed); a mistake both make the same way is not caught. `[xiryu] Assurance: translator+semantics (...)`. Given only for specs within the sizes the gate exercised (`domain.json` `coverage`), and never with `--require-reference`. |
| | `INCONCLUSIVE` with `[xiryu] Assurance: none` | 3 | Reference over budget and translation validation passed, but the spec is larger than the gate's size envelope or `--require-reference` was given: not a verdict. |
| | `ERROR: DOMAIN MISMATCH: ...` | 2 | `translator pipeline=A, reference=B` (verdicts differ) or `1-step translation validation failed ...` (the lowered transition system differs, with a domain-level witness `s`, `s'`): no verdict (a bug in `translator.py` and/or `reference.py`). Also exit 2 if the live gate fails or the reference crashes. |
| | `ERROR: ... no verdict ... could not confirm within its budget` | 2 | `reference.py` exceeded `--reference-timeout` (default 60 s) or `--reference-memory` (default 2048 MiB) and translation validation did not pass (or is not available). With a passing one see the two rows above. |
| `meta` | `[meta] ...` lines | 0 / 1 / 2 (or 3 / 4 with `--domain` or `--frontend-plugin`) | Default `.xry` weakening removes individual rules, assumptions, transition constraints or fairness lines and replaces guards other than literal `true` with `true`. Even without weakening targets, `--check-properties` or `--check-liveness-support` can run checks. For declarative `--domain`, `ASSUME-REQUIRED` alone is informational. `--strict` also fails on reachability warnings, budget exhaustion, `VACUOUS`, `INCONCLUSIVE` and property strengthening or liveness support failures. [DSFL meta](docs/declarative-dsfl.en.md) |
| `structure [--domain D] [--checks LIST] [--terminal EXPR] [--conserve INT_EXPR] [--monotone EXPR] [--symmetry V1:W1,...] [--actions LIST] [--max-states N] [--strict] <spec>` | `PASS` | 0 | Vacuity gate passed (`Init(s0) ∧ Assume(s0)` SAT), 1-step DRAT TV passed (with `--domain`), every requested `--conserve` / `--monotone` / `--symmetry` 1-step inductive DRAT obligation passed, and (when `--strict` is set) zero structural defects (`HOLE`, `REACHABLE DEADLOCK`, `NON-DETERMINISTIC`, `CONFLICT`, `NON-IDEMPOTENT`, `DIAMOND-SAFE`, `NON-COMMUTATIVE`, `SKIPPED`, `TRAP SCC`) and no incomplete BFS result for a requested check. Truncation fails `scc` and named-action `coverage`. For `commutativity`, a universal DRAT proof can still establish the result. In default advisory mode (without `--strict`), structural findings are reported while exiting `0` unless an explicit `--conserve`/`--monotone`/`--symmetry` obligation fails. |
| | `FAIL` | 1 | Any `--conserve`, `--monotone`, or `--symmetry` obligation failed (`VIOLATION (...)` / `ASYMMETRIC`), or `--strict` was passed and at least one structural defect, action-cap skip, or incomplete BFS result occurred. |
| | `SPEC ERROR` / `ERROR` | 2 | Invalid `.xry`/`.dsl`/domain spec or CLI expression/flags, unknown `--domain`, Python DSFL gate failure, `DOMAIN MISMATCH` on 1-step DRAT TV, or missing/failed CaDiCaL or `xiryu-kernel`. |
| | `VACUOUS` | 3 | `[structure] Result: VACUOUS (init + assume/rule is unsatisfiable)` (DRAT-certified via `xiryu-kernel`). |
| | `REJECTED` | 4 | `[structure] Result: REJECTED`: `xiryu-kernel` refused an UNSAT DRAT certificate during structural auditing. |
| `compose [--strategy MODE] [--incremental] [--depth N] [--max-tuples N] [--json] [--graph] [--observe OWNER] [--refusals] [--suggest-observations] [OLD] MODEL` | `SAFE` / `MATCH` / `VIOLATION` / `BLOCKED` / `CHANGED` / `ERROR` / `INCOMPLETE` | 0 / 1 / 2 / 3 | Use `full` (default) for the product or comparison. [`--strategy auto`](skills/xiryu/references/composition.md#check-required-actions) can establish required-action reachability on smaller projections. Projection SAFE uses `xiryu-compose-reachability/v1`. For one model with forbidden patterns, [auto retries a tuple cutoff](skills/xiryu/references/composition.md#retry-a-tuple-limit-automatically) with refinement, then fresh impact scopes if needed. Neither retry uses a cache or applies to graph export, external actions or incremental mode. [`--incremental`](skills/xiryu/references/composition.md#reuse-required-action-paths) replays required-action paths from `.xiryu-cache/` beside the manifest (`xiryu-compose-incremental/v1` on reduced success). For forbidden patterns, [`--strategy refine`](skills/xiryu/references/composition.md#refine-abstract-counterexamples) splits states when a candidate cannot replay and reports concrete violations (`xiryu-compose-refinement/v1`). For repeated checks, [`--strategy refine-cached`](skills/xiryu/references/composition.md#reuse-refined-partitions) reuses compatible partitions and rechecks the current model (`xiryu-compose-refinement-cached/v1` on completion). With forbidden patterns, [`--strategy impact`](skills/xiryu/references/composition.md#recheck-affected-requirements) searches changed scopes and revalidates cached states and transitions elsewhere (`xiryu-compose-impact/v1` on reduced SAFE). [`--observe OWNER`](skills/xiryu/references/composition.md#compare-visible-histories) compares finite visible histories and retains the full verdict in `full_result` (`xiryu-compose-observation/v1`). With `--observe`, [`--suggest-observations`](skills/xiryu/references/composition.md#find-missing-observations) finds the fewest additional components needed to distinguish histories and gives a shortest witness (`xiryu-compose-suggestion/v1`). An unfinished search returns INCOMPLETE (3). With `--observe`, [`--refusals`](skills/xiryu/references/composition.md#compare-attempts-including-refusals) distinguishes applied and refused attempts in comparisons and suggestions (`xiryu-compose-refusals/v1`). Ordinary full search uses `xiryu-compose/v1`. [Comparisons](skills/xiryu/references/composition.md#compare-changed-requirements) can reuse the complete old graph in memory when structure and reachable transitions agree. Both versions' requirements are checked. State columns, integer ranges and enum labels must match even on a limited search. Inspect both safety reports on changes. |
| `diff (--domain D OLD NEW \| --old-domain OLD --new-domain NEW SPEC) [--allow FILE ...] [--depth N] [--max-states N] [--json]` | `MATCH` / `ALLOWED` / difference / acceptance diff / error / `INCOMPLETE` / `REJECTED` | 0 / 1 / 2 / 3 / 4 | Validate both translations (1-step DRAT TV) and compare reachable named steps and states, optionally exempting declared `removed`/`added` edges with `--allow` (DRAT-certified closure or bounded BMC). With `--old-domain` / `--new-domain`, compares how old vs new declarative DSFL schemas interpret a fixed `SPEC`: `OLD_ONLY_ACCEPTED` / `NEW_ONLY_ACCEPTED` (1), `BOTH_REJECTED` / `TV_FAILED` / `INCOMPARABLE` (2). Cutoffs (`INCOMPLETE`, 3) and non-alignable outcomes never count as `MATCH`; a complete match says nothing about property or fairness equivalence. [Payment example and replay](skills/xiryu/references/diff.md) |
| `refine [--domain D] [--design-domain D1] [--req-domain D2] <design> <req> <map.txt>` | `REFINES` / `REFINEMENT VIOLATION` / error / `REJECTED` | 0 / 1 / 2 / 4 | Check [stuttering safety refinement](docs/refinement.en.md) across `.xry` or declarative `.dsl` specs (running 1-step DRAT TV on declarative specs first) with kernel-checked DRAT proofs or a domain-formatted replayed counterexample (Python DSFLs exit 2). |
| `prove` | `VERIFIED` | 0 | Standalone `<proof.xrytt>`: every `(def ...)` type-checked in `xiryu-tt` (e.g. unbounded $\forall n \in \mathbb{N}$ inductive theorems in `examples/tt_universal/universal_invariants.xrytt`). Proof bridge (`--equiv` / `--implies <lhs> <rhs> [--nat-var NAME=LO..HI ...] [--domain D] [--name N] [-o OUT.xrytt]`): synthesized nested-`NatRec` proof certified by `xiryu-tt` (`QED [<name>]`; with `--nat-var`, proves universal `Nat` theorems **under explicit `LO <= x <= HI` range premises** `(Pi ... (Eq Nat (App bimp B_all ...) (Succ Zero)))` — where `B_all` checks `le_nat x HI` and, when `LO > 0`, `le_nat LO x`, and prints `Assumed Nat bounds (theorem premise): ...` on stdout — without clamping `Nat`; `--domain` expands `[exprs.*]` and propositional `[properties.*]` macros — including `type = "int"` macro parameters when `--nat-var` is active — treating free boolean identifiers as independent propositional atoms). |
| | `REJECTED` | 1 | Standalone: a def did not type-check or the file did not parse (earlier `QED [name]` lines are still printed). Proof bridge (`--equiv` / `--implies`): formulas are not equivalent / implication fails (`Counterexample: ...`). |
| | `ERROR` | 2 | Missing `xiryu-tt`, unreadable/unwritable file, a proof file with no `(def ...)` (empty, whitespace or comments only, or an empty stdin: `xiryu-tt` checked nothing, so no verdict), invalid bridge flags/expressions (`> 6` free boolean parameters without `--nat-var`, `--nat-var` bounds outside `0 <= LO <= HI <= 16` or total case-split domain $2^b \cdot \prod (hi_i - lo_i + 1) > 256$, `Nat` literal `> 64` or unary Peano value `> 1024`, subtraction `-` or negative literals on `Nat`, mixing `Bool` and `Nat` sorts, true nesting depth `> 64` — flat associative `and`/`or`/`<->` chains excluded — inline `#` comments or control/newline chars in CLI inputs, chained `==`/`!=` (`a == b == c`), untyped/non-boolean `==`/`!=` without `--nat-var` or unprefixed `state_or_flag` macro arguments unless prefixed with `flag:`, `state`/`enum` comparisons, or Python DSFL passed to `--domain`), or `xiryu-tt` killed by a signal / exiting with a code other than 0 or 1. |
| `xiryu trace check [--domain NAME_OR_TOML] SPEC TRACE [--jsonl \| --from-cex] [--json] [--json-out PATH] [--expect-violation] [--no-check-init]` | `CONFORMS` / `PROPERTY_VIOLATED` / `INVALID_TRACE` / error | 0 / 1 / 2 / 5 | Runtime trace conformance to a `.xry` spec, or with `--domain` to a declarative `.dsl` [in its own names](skills/xiryu/references/trace-check.md) without `obs.toml`, after its 1-step DRAT TV (native since Issue #137 P4b; `xiryu-forge/delegate.py trace check` exits 2; not a kernel proof): `0` (`CONFORMS`, or `PROPERTY_VIOLATED` with `--expect-violation`), `1` (`PROPERTY_VIOLATED`, or `CONFORMS` with `--expect-violation`), `2` (`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — bad flags, invalid `.xry` or `#:` annotations, JSON/JSONL/`--from-cex` syntax/type/bounds, unknown or shortened names, double stdin, budget overrun, a translation validation without a pass, a Python DSFL or `steps 0` with `--domain`; `--from-cex` accepts the counterexamples `xiryu check` prints for the same kind of spec (diff-compressed or `--full-trace`); no `--json-out` written), `5` (`INVALID_TRACE` — violates `assume`/`init`/action guard/fireable/effect/`trans`/lasso closure/fairness; stays `5` even with `--expect-violation`; a property broken before the invalid step is reported too, as `earlier_violation` in the JSON). `--json` prints the `xiryu-trace-check/v1` report as one compact line (`--json-out` stays indented); the report ends with `scope` / `unmodeled`. |
| `xiryu trace refine SPEC OBS TRACE... [--jsonl] [--json-out PATH] [--no-check-init] [--require-action-coverage] [--domain DOMAIN] [--emit-certificate DIR] [--strict-obs] [--check-properties] [--json]` | `CONFORMS` / `REFINEMENT_VIOLATED` / `PROPERTY_VIOLATED` / `COVERAGE_INSUFFICIENT` / `REJECTED` / `INVALID_TRACE` / error | 0 / 1 / 1 / 3 / 4 / 5 / 2 | Native Rust [serial trace refinement](docs/trace-refinement.en.md) of raw-JSON implementation traces against a `.xry` spec (or a declarative `.dsl` with `--domain`) through a fail-closed `obs.toml` projection (ghost history variables, `hidden` belief-state tracking, stuttering, `rank`, action and transition coverage, optional kernel-checked DRAT certificate of non-conformance; native since Issue #457 Step 1, `trace_refine.py` retained as parity reference; dynamic conformance, not a proof): `0` every trace is explained step by step by abstract actions or stutters, `1` some step is not (`INIT_VIOLATED`, `ASSUME_VIOLATED`, `GUARD_FALSE`, `EFFECT_MISMATCH`, `NO_MATCHING_TRANSITION`, `STUTTER_NOT_DECREASING`, `RANK_NEGATIVE`, `OUTCOME_ERROR`, `REJECTION_GUARD_TRUE`, `REJECTED_STATE_CHANGED`, `REJECTED_RANK_INCREASED`) or, with `--check-properties`, reaches a `forbid` (`PROPERTY_VIOLATED`), `2` (`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — malformed `#:` annotations in the `.xry`, invalid `obs.toml`, strict-JSON errors, undefined JSON paths, projection type errors, budget overrun, `--strict-obs` audit rejection, `keep_inputs` / certificate collision; no `--json-out` or certificate written), `3` `--require-action-coverage` and some action is never the unique explanation of a step, `4` (`REJECTED` — `xiryu-kernel` rejected a DRAT proof for `--emit-certificate`; zero certificates written), `5` (`INVALID_TRACE` — `MAP_NOT_TOTAL` case/int/enum projection gap or `UNMAPPED_FIELD`). |
| `xiryu trace refine --concurrent SPEC OBS TRACE... [--jsonl] [--json-out PATH] [--no-check-init] [--require-action-coverage] [--emit-certificate DIR] [--strict-obs] [--json]` | `CONFORMS` (linearized) / `NON_LINEARIZABLE` / `REFINEMENT_VIOLATED` / `COVERAGE_INSUFFICIENT` / `REJECTED` / `INVALID_TRACE` / error | 0 / 1 / 1 / 3 / 4 / 5 / 2 | Native Rust [linearizability check](docs/trace-concurrent.en.md) of concurrent histories (operations with `[start_seq, end_seq]` intervals from one logical counter, `applied` / `rejected` / `error` outcomes, arguments/responses projected by `[op.ACTION]` in `obs.toml`, quiescent snapshots) against a `.xry` spec (native since Issue #457 Step 3, `trace_concurrent.py` retained in `PY_REF_ONLY` as parity reference; dynamic conformance, not a proof): `0` some real-time-respecting order of the operations is admissible (the witness is replayed independently), `1` `NON_LINEARIZABLE` (`NO_LINEARIZATION`; `--emit-certificate` writes a CNF + DRAT refutation accepted by `xiryu-kernel`) or `REFINEMENT_VIOLATED` (`INIT_VIOLATED`, `ASSUME_VIOLATED`, `OUTCOME_ERROR`), `2` (`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR`) malformed `#:` annotations, malformed history (a sequence number used twice, `end_seq <= start_seq`, a missing interval end, no initial snapshot, non-quiescent snapshot, undeclared action), more than 24 pending operations at once, search budget overrun, `--domain` / `--check-properties` / `partition_by` / ghosts / `rank`, `--strict-obs` rejection, `keep_inputs` / certificate collision (hardlink and redirected regular-file stdin `(dev, ino)` identity checks are Unix-only; non-Unix/Windows uses canonical-path checks), `3` `--require-action-coverage` and some action is never applied, `4` (`REJECTED` — `xiryu-kernel` rejected a DRAT proof for `--emit-certificate`; zero certificates written), `5` `INVALID_TRACE` (`MAP_NOT_TOTAL` / `UNMAPPED_FIELD`). |
| `xiryu trace attest SPEC OBS TRACE... --lcov PATH [--lcov PATH ...] [--src-root DIR] [--path-map FROM=TO] [--jsonl] [--no-check-init] [--json] [--json-out PATH]` | `ATTESTED` / `REFINEMENT_VIOLATED` / `UNATTESTED_SOURCE_EXECUTION` / `INVALID_TRACE` / error | 0 / 1 / 4 / 5 / 2 | Native Rust [source-execution attestation](docs/source-attestation.en.md) (native since Issue #457 Step 2, `source_attest.py` retained in `PY_REF_ONLY` as parity reference; dynamic evidence, not a proof): runs `trace refine`, then requires each action explaining a step to have every checked `#: src:` location (`path:LINE`, `path#@NAME` anchor, `path#fn:NAME`) executed in the LCOV coverage: `0` all attested, `1` / `5` as `trace refine` (source execution not judged), `4` some fired action's source was not executed (or nothing fired), `2` (`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — malformed or truncated LCOV, relative LCOV paths without `--src-root`, missing source file, missing/duplicate anchor or function, line past end of file, stale LCOV incl. stale `FNL` start lines without `FNA` as an intentional soundness correction vs `source_attest.py`; no `--json-out` written, and `--json-out` refuses to overwrite inputs, included files, or resolved `#: src:` source files from spec annotations regardless of verdict; hardlink and redirected regular-file stdin `(dev, ino)` identity checks are Unix-only, while non-Unix/Windows uses canonical-path checks). Ends with a `[xiryu] Scope:` line; `--json` prints `xiryu-trace-attest/v1` on one line. |
| `xiryu conformance SPEC OBS [--domain DOMAIN] --cmd CMD [--episodes N] [--depth K] [--seed S] [--timeout SEC] [--parallel-rate P] [--require-enabled] [--pbt DIR] [--pbt-strategy STRATEGY] [--mutation-action ACTION] [--reference-cmd CMD] [--shrink-budget N] [--plan FILE] [--continue-on-violation] [--check-properties] [--no-check-init] [--require-action-coverage] [--json] [--json-out PATH]` / `xiryu conformance SPEC --export-contracts PATH` | `CONFORMS` / `CONFORMANCE_VIOLATED` / `COVERAGE_INSUFFICIENT` / `INCOMPLETE` / `INVALID_TRACE` / error | 0 / 1 / 3 / 5 / 2 | Select random (default), coverage or mutation exploration. Count only `pbt.mutation.status` of `detected` as a confirmed detection. `--pbt DIR` generates serial requests, checks forbidden states and mandatory acceptance, and reduces failures. Run [serial test plans](skills/xiryu/references/test-plans.md) with `--plan FILE`. For independent cases on a resettable fixture, add `--continue-on-violation` to skip the rest of each failing case and check the next one from reset. Read `plan.results` for individual failures. Generate cases via `capability --test-paths --json`. Unreached paths give INCOMPLETE (3), observed forbidden states with `--check-properties` give a violation (1). With `--require-enabled`, serial execution fails with `ENABLED_REJECTED` (exit 1) if the target rejects a request enabled in every possible pre-state. [stdio conformance driver](docs/conformance-driver.en.md) (dynamic conformance, not a proof): runs the user's `--cmd` (argv list, no shell), drives it over the `xiryu-stdio/v1` JSON-lines protocol (`handshake` / `reset` / `step` / `parallel`) and checks every answer through the `obs.toml` projection: `0` every driven answer is explained, `1` some is not (`GUARD_FALSE`, `EFFECT_MISMATCH`, `REJECTED_STATE_CHANGED`, `IMPLEMENTATION_ERROR`, `NON_LINEARIZABLE`, `NEVER_APPLIED`, `INIT_VIOLATED`, `ASSUME_VIOLATED`, `STUTTER_NOT_DECREASING`, `RANK_NEGATIVE`), `2` (`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — invalid spec/`obs.toml`/flags, protocol violation, timeout, crash or unclean exit of the implementation), `3` `--require-action-coverage` and some drivable action was never applied, `5` (`INVALID_TRACE` — `MAP_NOT_TOTAL` / `UNMAPPED_FIELD`). `--export-contracts` writes `xiryu-contracts/v1` (exit 0) without running anything. |

Command-line usage errors (argparse) also exit 2.

On systems with `/dev/stdin`, pipe a `.xry` spec to `xiryu check /dev/stdin`. The CLI does not treat `check -` as a request to read stdin.

Every input file is read exactly once and the verdict is about exactly those bytes (except when `--json-out` writes to a file in `trace refine` / `trace attest` or `--emit-certificate` is set in `trace refine`, where the overwrite-protection walker scans `include` / `extends` directives independently of engine reads): `check`, `meta` and `prove` also work on a pipe (`... | xiryu prove /dev/stdin`); `meta` verifies and mutates the same snapshot; `prove` gives `xiryu-tt` a private read-only copy of the bytes it read. For each UNSAT claim the runner pipes the compiled CNF bytes it holds in memory to the kernel's stdin (`xiryu-kernel - proof.drat`), only after the binary has answered the `--protocol` handshake (an older path-only kernel would open a file named `-` instead), so no file (the solver's input or any other) is reopened as the formula and rewriting files cannot change what is certified. The DRAT proof is still a file the kernel reads after the solver exits; it is untrusted by definition, and a modified proof can only be refused, not make a satisfiable CNF pass. Remaining trust assumptions: the kernel binary (in `xiryu-kernel/target/release/` or `target/debug/`, or overridden via `XIRYU_KERNEL`/`XIRYU_TT`) and the program that compiles and pipes the CNF are not tampered with (the Rust forge: the native `xiryu`, or the `xiryu-forge` worker that `python3 xiryu-forge/delegate.py` runs; CaDiCaL runs as the same user and is not sandboxed), and the `.xry`-to-CNF translation (the Rust encoder, untrusted) is not certified: a kernel-accepted proof certifies only that this CNF is UNSAT. `forge` writes the generated spec to `-o` as the UTF-8 bytes of exactly the text it verified.
For **DSFLs** (`domains/<name>/`), there is no trusted persisted `.gate.json` inside the repository: `domain verify` and `check --domain` accept one or more spec paths, fix `PYTHONHASHSEED=0` when invoked via `xiryu-forge/delegate.py`, and run the acceptance gate once per invocation (`--no-cache` forces a live run every time; by default, after a gate pass in which domains conform statically via AST and dynamically via `sys.addaudithook` across the gate and cached per-spec runs to the pure stdlib allowlist — `__future__`, `re`, `difflib`, `dataclasses`, `collections`/`collections.abc`, `itertools`, `functools`, `math`, `string`, `typing`, `enum`, `heapq`, `bisect`, `copy`, `fractions`, `hashlib`, `json` `loads`/`dumps`, and explicitly seeded `random.Random(seed)`, with no `open`/`os`/`pathlib`/`io`/`sys`/`time`/`datetime`/`id`/reflection, and modules used only through public, non-module API (a guard against accidental impurity, not deliberately obfuscated access) — and pass both the baseline 8-seed verdict determinism probe (**Phase 1**: `PYTHONHASHSEED=0..7`, `30 s` per-seed timeout, where any mismatch or timeout **fails the gate**), a cache-only extended multi-layout probe when caching is eligible and baseline audit passes (**Phase 2**: 8 parallel processes across `PYTHONHASHSEED=0..7` with 1 initial load plus 3 fill-then-fragment scrambled-heap reloads each = 32 layouts, bounded by a `3.0 s` per-child CPU budget regardless of core count — in reference-host seconds: each child scales it by its own measured interpreter slowdown, clamped to `1`–`8`× (all CPU since the child started counts as used), which reduces cache skips on slow or loaded hosts; a slowdown beyond `8`× or the wall timeout still skips caching — and scaled wall timeout, over all shipped examples and fixed/fresh generated specs — excluding `faults.py`, `evaluate(mutant=...)`, position mutants, and CLI-only formatting — comparing `translate()`, `evaluate()`, and canonicalized `semantics()`, where any sorted-line string difference in `translate()` [not only line reordering, including comments or within-line order] or canonical `semantics()` difference triggers parent SAT/Rust verdict fallbacks capped by a `2.0 s` parent comparison budget fail-closed on missing raw data, and any Phase 2 mismatch, `3.0 s` child CPU budget overrun [so domains with heavy per-spec evaluation are not cached without changing gate pass/fail], wall timeout, `2.0 s` parent comparison budget overrun, or incomplete child skips caching cleanly without changing gate pass/fail; this sample-based check is **not complete** — measured `3/45` cached on `poc_addr_set` (`3/32` of gate-passed), `0/45` on `poc_addr_repr` (`0/22` of gate-passed), and `1/48` on `byp_*` — though warm runs still perform full per-spec cross-checks so the impact of a miss is limited to caching a flaky domain unless both sides drift the same way), and in-process repeatability checks, a passing record may be reused within a 24 h TTL from a user-local HMAC-SHA256 cache under `$XIRYU_CACHE_DIR` / `$XDG_CACHE_HOME/xiryu/gate_cache` / `~/.cache/xiryu/gate_cache` with dir `0700` and secret `hmac.key` `0600`, keyed over all regular files in `domains/<name>/`, `xiryu-forge/` + `xiryu-forge/delegate.py`, native ELF/Mach-O `xiryu-kernel`/`cadical`/`python` binaries and resolved dynamic shared libraries (`ldd`/`otool`; on native Windows `win32`, shared-library inspection is unavailable so Python DSFL gate caching is disabled fail-closed and runs live every time), Python version/platform, `PYTHONHASHSEED=0`, gate parameters, and curated runtime env vars `XIRYU_CADICAL`/`PYTHON*`/`LD_*`/`DYLD_*`/`LC_ALL`/`LC_CTYPE`/`LANG`/`ASAN_OPTIONS`/`UBSAN_OPTIONS`/`TSAN_OPTIONS`/`MALLOC_OPTIONS`/`GLIBC_TUNABLES`; symlinks, wrapper scripts, disallowed imports/builtins/reflection, runtime purity violations, non-`0` `PYTHONHASHSEED`, or loose permissions skip caching with `[domain] Gate cache skipped:` on stderr while still running the live gate; cached hits print `cached`, UTC timestamp, and seeds on stderr and do not roll a new `fresh_seed`; note HMAC protects against external tampering with hashed files or forging cache JSON without the key, not intentionally malicious domain Python reading `hmac.key` as the same OS user or C extensions bypassing Python hooks), and read domain files into memory once up front whenever there are no symlinks (symlinked domains skip caching and read per file at gate start). When multiple specs are given (`check` or `check --domain` / `domain verify`), `stderr` holds invocation-level messages (plus `--auto-steps` step-progress lines if used) while `stdout` prints each spec's `=== <escaped path> ===` block with its verdict or `[xiryu] SPEC ERROR:` / `[xiryu] ERROR:` right underneath, followed by `[xiryu] Summary: exit <code> <STATUS>: <escaped path>` lines; the overall exit code is `max(code_i)` across specs. **Each spec is always verified twice on the same text** — by the translator pipeline (`.xry` → CaDiCaL → `xiryu-kernel`) and by the independently written explicit-state `reference.py` — and a verdict is printed only if they agree (Detail: `cross-checked by independent reference: VERIFIED`). Disagreement exits `2` with `DOMAIN MISMATCH: translator pipeline=..., reference=...`. In addition, **per-instance 1-step translation validation** proves, with SAT + DRAT certified by the unchanged `xiryu-kernel`, that the translator's `.xry` for this input is 1-step equivalent (Init, assumptions, each transition separately, bad states, same horizon) to the symbolic semantics that `reference.py` builds from the same text with its **own** parser; a difference exits `2` with `DOMAIN MISMATCH: 1-step translation validation failed ...` and a witness `(s, s')` in domain terms. This removes the state-count wall, at a price: if the reference's explicit search exceeds its budget (`--reference-timeout`, default 60 s; `--reference-memory`, default 2048 MiB), the verdict is still printed when translation validation passed and the spec is within the sizes the gate exercised (`domain.json` `coverage`), but labelled as a **weaker 2-implementation verdict** (`[xiryu] Result: VERIFIED (2-implementation agreement; explicit reference skipped)`, `[xiryu] Assurance: translator+semantics (...)`): it rests on the translator and `semantics()` agreeing, so a mistake the two AI-written programs make the same way is not caught. `--require-reference` refuses such verdicts (`INCONCLUSIVE`, exit 3), as does a spec larger than the gate's size envelope; without a passing translation validation there is no verdict (exit 2), never a translator-only verdict. For `VIOLATION`, the shallowest violating step must agree too, and the printed counterexample is the reference's own path in domain terms (the unconfirmed `.xry` trace is hidden unless `--verbose` is passed). In domain mode exit `0`/`1` only ever comes from such a checked verdict (see its `Assurance:` line): domain `SPEC ERROR` includes `<file>:<line>:` and `did you mean` suggestions when available; exceptions and `SystemExit` / `KeyboardInterrupt` raised by domain code exit `2`, and a gate worker killed by domain code (e.g. `os._exit`) fails the gate; deliberately malicious domain code that ends or patches the CLI process itself (e.g. `os._exit(0)` inside `translate()`) is out of scope, as there is no sandbox. `--emit-xry` is written only with a verdict. So a domain `VERIFIED` means "on this input, the lowered `.xry` is proved to have the same 1-step semantics as the independently parsed reading of `spec.md`, and/or the independent explicit search agrees, within the language's bound (`approval_flow`: `horizon` steps)"; the `Assurance:` line says which. Trusted beyond the kernel: the Rust multi-step unrolling and Side B CNF encoder (`cnf.rs`, `tv.rs`) and the correspondence check (`xiryu-forge/domain_tv.py`). The live gate also checks `reference.py`'s `semantics()` against its `evaluate()` (same verdict and shallowest violating step) on every example and generated program, including programs at the language's size limits, and requires the translator to pass translation validation on all of them; a domain's `domain.json` can make translation validation required (the shipped `approval_flow` does), so a translation that escapes it is refused. Remaining risks: the translator and `reference.py` can share the same misreading of `spec.md` (translation validation cannot see that); when the explicit search is over budget, a wrong verdict needs the translator and `semantics()` to make the same mistake — a correlated error of two independently written AI programs that the gate's sample-based comparison of `semantics()` with `evaluate()` cannot rule out (hence the label); DSLs whose translation needs auxiliary state are not covered by translation validation; and all domain code is AI-written Python run locally. `domain new` writes `reference.py` in a separate LLM call that never sees `translator.py`. Passing the gate is **not** a formal proof that `translator.py` is bug-free on arbitrary inputs: it establishes only zero discrepancies against the independent `reference.py` oracle across shipped examples plus fixed-seed and fresh-seed `generator.py` runs, translator-independent corpus sufficiency (`>= 3` verdict-changing programs per listed value/position/context/boundary semantic mutant in `reference.py`'s `SEMANTIC_MUTANTS` — not covering arbitrary multi-element interactions or unlisted semantics), and detection of the **specific faults listed in `faults.py`** (source replacements or `.xry` output transforms, with `failure_kind` separating `fault_maintenance` from `verdict_mismatch` and `fault_missed`); the AST/regex independence check is heuristic, `approval_flow` (`mode bmc`) `VERIFIED` is bounded up to `horizon` steps, and running the gate / `domain new` executes AI-generated Python modules locally without sandboxing (see [docs/domain-dsl.en.md](docs/domain-dsl.en.md)).

## Run the tests

For reproducible Linux measurements of translation validation, SAT, DRAT checking and explicit search, see the [stage cost benchmark](benchmarks/README.md).

The test suite uses only the Python standard library (`unittest`). Build the kernels first, then run from the repository root:

```bash
# Parallel stdlib runner (recommended)
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --fast                  # fast suite (skips test_domain_dsl, test_domain_tv)
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py -p "test_domain_tv.py"   # translation validation integration suite
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py                         # full suite (all tests)

# Or run standard unittest discovery directly
python3 -m unittest discover -s tests -v
```

`tests/run_tests.py` runs tests in parallel across CPU-pinned worker subprocesses (`-j N` to set workers, `-k SUBSTR` to filter by test ID). Tests that need CaDiCaL are skipped (with a message) if it cannot be found via `XIRYU_CADICAL` or `PATH`; tests that need the kernels are skipped if `cargo build` has not been run. `forge` tests use a fake local LLM script and never call a real LLM.

The Rust kernels have their own unit and CLI tests (no extra dependencies):

```bash
cd xiryu-kernel
cargo test
```

The CaDiCaL round-trip test in `cargo test` is skipped (with a `SKIP:` message) if CaDiCaL is not found; set `XIRYU_REQUIRE_CADICAL=1` to make it fail instead.

GitHub Actions CI is tiered ([docs/ci.en.md](docs/ci.en.md) is the reference: jobs, local commands, what to do when
`main` is red). There are no scheduled runs.

* **Pull requests and pushes to `main`** (`.github/workflows/ci.yml`) run only a light tier: `pr-light` (`XIRYU_REQUIRE_CADICAL=1 cargo test`
  for `xiryu-kernel`, `cargo test --workspace` for `xiryu-forge-rs`, one Linux `cargo build --release`, and the Python
  smoke subset `python3 tests/run_tests.py --smoke` with `skipped=0`), `verify-lean` (the Lean proofs),
  and `verify-tcb` (the `xiryu-tt` vs Lean differential test; on a PR only when it touches `xiryu-kernel/`,
  `xiryu-proof/` or `.github/workflows/`, or when that path filter fails). `.github/workflows/guard-action.yml` (a smoke
  test of the `guard` composite action) also runs on every pull request.
* **QA: Actions → CI → Run workflow** starts the complete checks manually on `main` or a branch.
  Linux and macOS each run `python3 tests/run_tests.py --fast` (`skipped=0`; one mode: the Rust forge is
  mandatory). The runs also cover all tests in `test_domain_dsl.py` and `test_domain_tv.py`,
  the full `approval_flow` and `sql_migration` gates, and `tests/differential`.
  * On Linux, `verify-suite` runs the fast suite, checks dependencies and runs the Rust tests.
    `full-suite` runs the two remaining test modules, full gates and differential tests.
    `verify-gates` checks all 11 DSFL gates (nine declarative and two bounded Python gates).
  * On Apple Silicon, three `full-suite-macos` jobs can run in parallel. One runs the DSL tests and full gates,
    one runs the fast tests and differential tests, and one runs translation validation and Rust tests.
  * QA also runs the Lean proofs, the `xiryu-tt` differential test and native Windows checks
    (`verify-windows` and `full-suite-windows`).
* **Before tagging**, select `main` under **Actions → Release → Run workflow** and leave the tag
  empty to verify all four archives without publishing. Pull requests and pushes to `main` skip this workflow.

---

## Practical Showcase Examples (`examples/`, indexed in [`examples/README.md`](examples/README.md))

| Directory | Domain / Kernel | Real-World Scenarios Covered |
| :--- | :--- | :--- |
| `examples/security/` | `security_protocol` | Zero-Python security protocol & trust-boundary pairs (`fail_open_{safe,unsafe}.dsl`, `ttl_replay_{safe,unsafe}.dsl`, `revocation_{safe,unsafe}.dsl`, `info_flow_{safe,unsafe}.dsl`) with threat checklist, attacker patterns, and explicit vs. implicit info-flow limits (`examples/security/README.md`) |
| `examples/db/` | `sql_migration` (`.sqlm`), `domain sql-extract`, `db_migration`, `protocol` | Zero-downtime SQL schema migrations in `.sqlm` (`expand_contract_safe.sqlm`, `expand_contract_premature_drop_unsafe.sqlm`, `backfill_null_race_unsafe.sqlm`, `postgres_lock_unsafe.sqlm`, `mysql_online_ddl_safe.sqlm`, `mysql_missing_lock_none_unsafe.sqlm`, `rollback_expand_only_safe.sqlm`, `rollback_after_drop_unsafe.sqlm`, `soft_delete_fk_{safe,unsafe}.sqlm`), real PR `migrations/*.sql` CI verification (`sql_pr_{safe,unsafe}/` via `domain sql-extract`), plus declarative Expand-Contract, Snapshot-Isolation Write Skew, and soft-delete FK `.dsl` models |
| `examples/api/` | `protocol`, `workflow`, `refine` | Idempotency-Key + Saga compensation safety & liveness (`idempotent_saga_{safe,unsafe}.dsl`), multi-tenant BOLA/IDOR authorization (`multitenant_bola_{safe,unsafe}.dsl`), and cross-domain refinement `payment_v2_design.dsl` (`workflow`) → `payment_v1_req.dsl` (`state_machine`) via `payment_v1_v2_map.txt` |
| `examples/mobile/` | `protocol` | Offline sync ETag conflict detection (`offline_sync_{safe,unsafe}.dsl`) and single-flight Refresh Token rotation with reuse revocation (`token_refresh_{safe,unsafe}.dsl`) |
| `examples/web/` | `protocol` | Browser checkout retry + out-of-order delayed payment Webhook race (`checkout_race_{safe,unsafe}.dsl`) |
| `examples/infra/` | `config_policy`, `cluster` | Compose / Kubernetes / Terraform `domain extract` + `include` security & availability policies (incl. graduated CIDR exposure `forbid_public_db`, `forbid_broad_public_db`, `forbid_external_db`), rolling deploys, and transactional outbox |
| `examples/approval_flow/` | `approval_flow` (`.aflow`) | Representative Python DSFL RBAC & Separation-of-Duties approval workflows (`safe_workflow.aflow`, `unsafe_pay_without_approval.aflow`, `sod_self_approval_unsafe.aflow`; `domains/<name>/examples/` is strictly internal acceptance-gate test data) |
| `examples/tt_universal/` & `examples/poc_tt_bridge/` | `xiryu-tt` (`.xrytt`) | Unbounded $\forall n \in \mathbb{N}$ inductive proofs (`universal_invariants.xrytt`: additive `ledger_transfer_conservation`, `sub_nat`-based `sub_add_cancel` + `ledger_debit_credit_conservation` sender-debit/receiver-credit conservation, Lamport/fencing-token strict order, `max_nat` join-semilattice laws) paired with synthesized boolean, range-premised bounded-`Nat` (`--nat-var`), and declarative macro laws (`macro_laws.xrytt`) |

---

## Self-Verification & Chain of Trust

CI enforces the kernel line budgets in [tests/test_tcb_budget.py](tests/test_tcb_budget.py).

1. **Architecture Self-Check:** `xiryu check examples/self_verify/xiryu_arch.xry` (VERIFIED UP TO 2 STEPS; an abstract model of the trust chain, and `meta` on it catches every `rule`/`trans` line)
2. **Bounded checks of the RUP core (Kani):** `cd xiryu-kernel && cargo kani`
   (tested with Kani 0.68.0 / CBMC 6.11.0; install with `cargo install --locked kani-verifier && cargo kani setup`).
   Two watched literals select active clauses. A fresh RUP check on the selected clauses decides acceptance.
   Four harnesses exercise that check at small bounds. Watch selection is covered by differential tests
   (see [model gaps](xiryu-proof/MODEL_GAP.md)).
   * `prove_is_rup_safety_and_bounded_soundness`: 3 variables, 2 clauses of 2 literals, a 2-literal target;
     if `is_rup` accepts, the target holds in every assignment that satisfies the clauses.
   * `prove_is_rup_sound_3v_3c_2l`: the same property for 3 variables, 3 clauses of up to 2 literals and a target of up to 2 literals.
   * `prove_is_rup_no_panic_arbitrary_literals`: arbitrary `i32` literals (including 0 and `i32::MIN`) with 3 variables;
     no panic or out-of-bounds access, and a target with an out-of-range literal is never accepted.
   * `prove_is_rup_reset`: two successive checks on a three-literal clause with one symbolic literal in the first target.

   Nine further harnesses (`kani_proofs` in `xiryu-kernel/src/bin/xiryu-tt.rs`) check small, mostly local properties of
   `xiryu-tt`: the fresh-name counter never wraps (on overflow the run stops with exit 2, an error with no verdict); `Type u` infers
   `Type (u+1)` or the overflow error, for symbolic `u`; `Type (u+1)` and `Type u` are not definitionally equal, for
   symbolic `u`, and the default harness checks rejection of `Type w : Type w` for w ∈ {0, 1, MAX−1, MAX}; `as_nat_literal`, `size_le`
   and the hint budget have no panic or overflow; `rename_binders` resolves shadowing correctly and never captures a free
   name, on one-binder terms over the names {x, y}; an unbound variable is rejected (2 cases). Under Kani the contexts are
   an association list instead of `HashMap`, and the error-message code is stubbed. End-to-end harnesses over symbolic
   terms (e.g. "`check` never accepts a proof of `Eq Nat 0 1`") did not finish within 25 GB and are **not** included;
   neither did end-to-end harnesses on concrete terms of depth 2–3 (e.g. `Refl Nat 0` against `Eq Nat 0 1`), see
   `xiryu-proof/TT_MODEL_GAP.md` §4.

   An [optional Kani run](xiryu-proof/TT_MODEL_GAP.md#symbolic-universe-levels-37) checks every pair of
   `usize` levels in an empty context. `check(Type u, Type v)` accepts exactly when `u < MAX` and `v = u + 1`.
   [Two optional Kani proofs](xiryu-proof/TT_MODEL_GAP.md#unbound-successor-terms-37) cover rejection
   of `Succⁿ(Var v)` for n = 1…3 and v ∈ {x, y} in an empty context. The caller uses a stub for the
   separately checked leaf judgment.
   [Five more Kani checks](xiryu-proof/TT_MODEL_GAP.md#reflexivity-shadowing-and-a-nonempty-context-37) cover the inferred
   type of `Refl Nat 0`, the components of the equality comparison, the weak head normal form of
   `Eq Nat 0 1` and shadowing in `Pi`. The fifth checks that `infer` and `check` reject `y` when
   only `x : Nat` is defined as 0, and vice versa. [Twelve compositional Kani checks](xiryu-proof/TT_MODEL_GAP.md#compositional-kani-proofs-for-nonempty-contexts-refleq-and-32-case-shadowing-37)
   under the same `kani-bounded-terms` feature complete the nonempty-context chain for `Var v` and `Succⁿ(Var v)`
   (n = 1…3, both bound and unbound `b, v ∈ {x, y}`), symbolic `whnf(Eq Nat x y)` (`x, y ∈ {0, 1}`),
   `infer(Refl Nat n)` (`n ∈ {0, 1, 2}`), and all 32 inner-binder `Lam`/`Pi` shadowing combinations
   `(n1, n2, d, b) ∈ {x, y}⁴` under a symbolic enclosing binder. CLI tests (`tt_cli.rs` and
   `tt_bounded_soundness.rs`) exercise the complete verdicts through depth 3 across all four properties.

   Kani also checks for panics and arithmetic overflow in the code these harnesses reach. It does **not** cover `verify()`
   (the add/delete loop), the CNF/DRAT parsers, `main`, or `infer`/`check`/`def_eq` of `xiryu-tt` beyond the cases
   above; those are covered by tests only (`cargo test`).
   Memory: plain `cargo kani` runs the harnesses one at a time; keep it that way (do not pass `-j`). Running them in
   parallel used up to about 82 GB of RAM; a sequential run of the previous 12 harnesses took about 14 minutes under a 25 GB
   virtual-memory limit.
3. **Mathematical Soundness Proof (Lean 4, zero `sorry`):** `cd xiryu-proof && lean XiryuSoundness.lean`
   (the toolchain is pinned in `xiryu-proof/lean-toolchain` to `leanprover/lean4:v4.36.0`; with elan, run it from that directory so the pin applies).
   It proves soundness of the abstract DRAT/RUP checker (a valid proof implies the CNF is UNSAT) and of a Lean model of the
   original full-sweep algorithm. It also proves that RUP on any selection of active clauses implies RUP on the full database. It does not cover the CNF/DRAT parsers or the `.xry` compiler, and the link between the Lean
   model and the Rust code is informal (see [`xiryu-proof/MODEL_GAP.md`](xiryu-proof/MODEL_GAP.md)).
4. **Dependent-type checker `xiryu-tt` (Lean 4, zero `sorry`):** `cd xiryu-proof && lean XiryuTTSoundness.lean`
   (same toolchain pin). For a de Bruijn model of the type theory (`Type u`, `Pi`, `Lam`, `App`, `Nat`, `Zero`, `Succ`,
   `NatRec`, `Eq`, `Refl`, `EqRec`, global definitions) with untyped conversion, it proves: Church–Rosser (for closed
   definitions, which every checked program has), injectivity of `Pi`/`Eq`/…, subject reduction for beta, `NatRec`,
   `EqRec` and definition unfolding, and that a model of the Rust algorithm (`whnf`, `def_eq`, `infer`, `check`, the
   definition loop) only accepts well-typed programs, for every recursion fuel.
   **Consistency of the model is proved** (Part 3, a logical relation over every universe level): in a well-formed
   program, and in every program the algorithm model accepts, no definition has the type `Eq Nat 0 1` or
   `Pi (A : Type 0), A`, and `Type u : Type u` is neither derivable nor accepted (`accepted_program_no_type_in_type`). The proof depends on the universe rules: replacing
   `Type u : Type (u+1)` by `Type u : Type u` (an inconsistent system) in the rules and the algorithm makes `lean`
   fail. Normalization of all well-typed terms is **not** proved (only that closed `Nat` terms reduce to numerals).
   This is about the Lean model; that the Rust binary matches it is argued, not proved. The parser is not modeled, and the link between the Lean model and the Rust code is
   informal: it is argued item by item and checked by a differential test (`xiryu-proof/tt_difftest.py`; 4000 random and
   mutated programs plus the shipped examples and the `tt_cli.rs` programs, with no unexplained mismatch). See
   [`xiryu-proof/TT_MODEL_GAP.md`](xiryu-proof/TT_MODEL_GAP.md).

`xiryu-kernel` checks DRAT proofs using RUP steps only; RAT steps are not supported. This affects completeness (a valid proof
that needs RAT would be `REJECTED`), not soundness. CaDiCaL's proofs for xiryu's CNFs have been accepted in the test suite.

### Encoder Trust Boundary & Differential Testing

`xiryu-kernel` guarantees that a **compiled CNF** is UNSAT; it does not check that `.xry` was translated faithfully by the untrusted compiler. The canonical encoder is the Rust forge (`xiryu-forge-rs/`, run by the native binary and, as the `xiryu-forge` worker, by `xiryu-forge/delegate.py`). The Python CLI obtains parsed specs from the Rust worker. `tests/differential/calibrate.py` injects faults into temporary copies of the Rust parser, CNF encoder and verification driver. It needs Cargo. To test the encoder against an independent explicit-state oracle (`tests/differential/reference.py`, with Tarjan/Emerson-Lei fair-SCC checking; the baseline uses the Rust forge for parsing, encoding and solving):

```bash
# Differential-check a single .xry spec against the explicit-state oracle (requires CaDiCaL)
python3 tests/differential/run_diff.py --spec examples/poc_peterson/peterson_safety.xry

# Randomized differential fuzzing + fault-injection calibration (requires CaDiCaL)
python3 -m unittest discover -s tests/differential -v
python3 tests/differential/calibrate.py --count 2000 --seed 3
```

---

## Distribution channels (mise registry / aqua / pre-commit)

* **Release archives**: `.github/workflows/release.yml` builds one archive per platform with
  `packaging/package_release.py`, a pinned static CaDiCaL with `packaging/build_cadical.sh`, verifies the exact member
  set, smoke-tests the extracted archive with only the bundled solver (plus a fault-injection run without it), runs
  the Linux archives in Alpine and Ubuntu 16.04 containers, and publishes them with `SHA256SUMS.txt`. A `v*` tag
  push or a manual run with a tag builds and publishes the archives ([docs/ci.en.md](docs/ci.en.md)).
* **`mise use github:CAPHTECH/xiryu`** works directly with these archives (mise picks the asset by OS/arch name).
* **`mise use xiryu` / aqua**: `packaging/aqua/registry.yaml` is the package definition to submit to
  [aquaproj/aqua-registry](https://github.com/aquaproj/aqua-registry) (as `pkgs/CAPHTECH/xiryu/registry.yaml`, with a
  `pkg.yaml` listing a release version). Once merged there, a PR to [jdx/mise](https://github.com/jdx/mise) adding
  `xiryu` to its `registry.toml` (`backends = ["aqua:CAPHTECH/xiryu", "github:CAPHTECH/xiryu"]`) enables the short
  name `mise use xiryu`. The [release checklist](docs/release-checklist.md) tracks both submissions.
* **pre-commit**: the repository ships `.pre-commit-hooks.yaml` with the `xiryu-check` hook (`xiryu check` on staged
  `.xry` files, `language: system`, so `xiryu` must be on `PATH`, e.g. via mise):

  ```yaml
  # .pre-commit-config.yaml
  repos:
    - repo: https://github.com/CAPHTECH/xiryu
      rev: vX.Y.Z          # a release tag
      hooks:
        - id: xiryu-check
          # exclude: ^specs/fragments/   # .xry files that are only `include`d by other specs
  ```

  Any verdict other than `VERIFIED` (exit 0) fails the commit.
* **Release checklist**: [docs/release-checklist.md](docs/release-checklist.md)

## Using xiryu from AI Agents

`skills/xiryu/` bundles a skill definition (`SKILL.md` plus references) for AI agents such as Claude Code. Place it at `.claude/skills/xiryu` and the agent can autonomously run formal verification of requirements and theorem proving. There is no MCP server: the skill is loaded only on demand, and its "Agent quick contract" (command choice, exit codes `0`-`5`, compact `--json` schemas, self-correction loop) is checked against the implementation in CI (`tests/test_skill_contract.py`).

---

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
