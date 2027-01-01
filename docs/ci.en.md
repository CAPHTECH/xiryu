# CI tiers: light checks on pull requests and `main`, full verification at QA

CI has two tiers. Pull requests and pushes to `main` get a short, fast set of checks. The complete verification
set, including every full test suite, runs only when CI is started by hand at QA time (**Actions → CI → Run
workflow**). Nothing runs on a schedule.

See [Property-based tests](pbt.en.md) for the properties checked by each tier and how to reproduce failures.

## Pull requests (`pull_request`) and pushes to `main` (`push`)

| Job (`.github/workflows/ci.yml`) | What it runs |
|---|---|
| `pr-kernel`, `pr-forge` | Build the Linux release binaries in parallel and upload them for the other jobs. The kernel job checks both workspaces’ dependency constraints and runs the smoke coverage and runner regression tests. |
| `pr-rust` | After `pr-kernel`, run `XIRYU_REQUIRE_CADICAL=1 cargo test` in `xiryu-kernel` and `cargo test --workspace` in `xiryu-forge-rs` with the release kernels available. Cross-check LTL and fairness with [Tokimori](#tokimori-cross-check). Run the patch analysis skill example and compare its documented outcomes. |
| `pr-smoke` | After both builds, check binary protocols and version, then run three parts of the Python smoke suite. Each requires `skipped=0`. |
| `pr-light` | Keep the existing PR Light check name and require success from both builds, Rust tests and every smoke part. |
| `verify-lean` | `lean XiryuSoundness.lean` and `lean XiryuTTSoundness.lean` in `xiryu-proof/`, plus `XiryuDeclSoundness.lean`, `XiryuDeclBMC.lean` and `XiryuDeclFinite.lean`. |
| `changes` | Classify TCB paths and check skill updates against the PR diff. PR Light requires this job on pull requests. |
| `verify-tcb` | Only when the PR touches `xiryu-kernel/` (`xiryu-kernel` and `xiryu-tt`), `xiryu-proof/` or `.github/workflows/`, or when the path filter failed (fail-safe): the `xiryu-tt` vs Lean model differential test `python3 xiryu-proof/tt_difftest.py --tt xiryu-kernel/target/release/xiryu-tt --seed 7 --count 2000 --extract-rust-tests xiryu-kernel/tests/tt_cli/bounded.rs` ([`xiryu-proof/TT_MODEL_GAP.md`](../xiryu-proof/TT_MODEL_GAP.md) section 3). |

Pull requests touching implementation, example, packaging or release paths listed in
[`check_skill_update.py`](../tests/check_skill_update.py) must update `skills/xiryu/SKILL.md`.
For internal changes, give a specific reason on a line beginning with `Skill unchanged:`
in the PR description. Edits retrigger CI. Reviewers check the rationale, relevant
references and example evidence against the [completion criteria](../AGENTS.md).

On a push to `main`, `changes` does not run, so `verify-tcb` always runs there (fail-safe). Outside `ci.yml`,
`.github/workflows/guard-action.yml` (`guard action (uses ./, local build)`, a smoke test of the `xiryu guard`
composite action) runs on every pull request as well as on `main` pushes and dispatch.
`.github/workflows/site.yml` publishes the website and runs only when started by hand on `main`
([`site/README.md`](../site/README.md#publishing)).
`.github/workflows/sdk-swift-macos.yml` (`Swift SDK (macOS)`) runs on `macos-latest` (arm64) only for
pull requests touching `sdk/swift/**`, `sdk/bridge.py`, `sdk/verify.py`, `sdk/contracts/**`,
`selftest/sdk/**`, or the workflow itself, plus manual `workflow_dispatch`. It has no `schedule:`
trigger and does not block non-Swift PRs or require Swift for other SDK languages.

The smoke subset is the list `SMOKE_TESTS` in [`tests/run_tests.py`](../tests/run_tests.py): CLI, skill and
output-contract tests and unit tests. Entries are test-ID prefixes (module, class or individual test).
An entry that matches no test is an error, so a rename cannot drop a test from the subset
silently. A new test module is not in the subset until it is added there; it still runs in `--fast` / the full
suite at QA.

Run `python3 tests/run_tests.py --smoke` for the entire subset. Add `--smoke-part help -j 1` to run the CLI
help matrix with one worker so its subprocess pool can use all available CPUs. Parts `a` and `b` take
alternating entries from the remaining sorted test IDs and use four workers each in CI (`-j 4`).
Before the smoke jobs start, the kernel job checks the workflow matrix against all selected smoke IDs
for omissions and duplicates. A run fails if a worker exits without reporting a selected item.
The release and debug caches use separate exact keys for each workspace.

The [DSFL self-tests](../selftest/README.md) exercise the built CLI. The smoke subset
runs both payment cases in `test_selftest.SelfConformance` and checks regression export,
replay order and observation gains in `test_selftest_feedback`. The smoke suite also exercises the Python mutation loop and checks
detection gains with `test_selftest_mutation`. The larger seven-edit comparison
and the Rust application example are separate developer commands. Manual QA picks up the remaining
verdict, evidence, lowering, refinement and mutation tests through normal discovery.
The seven external SDK runners have a separate per-toolchain command in the guide.
Record those results separately when validating the SDKs. Neither the smoke suite nor
the full Python suite installs or executes those frameworks.

The subset includes the TCB line-count budget in `tests/test_tcb_budget.py` (#55). The limits match the
non-Kani counts at `4669772` under `xiryu-kernel/src/`, 493 for `main.rs` and 971 for `bin/xiryu-tt.rs`.
Comments, blank lines, unit tests and a final unterminated line count toward the budget. The check reports
Kani lines separately (133 and 418 at that revision). It recognizes the top-level `#[cfg(kani)]` line and the
following `Map` or `NameSet` alias or `verification`, `kani_map` or `kani_proofs` module in their current layout.
The closing brace of each module stands alone in column one. Preceding documentation counts toward the budget.

CI fails on a file over budget, a file without an entry or a missing file. The failure shows the counts and
limits. Run `python3 tests/test_tcb_budget.py` for a local report. Changes to `TCB_LINE_BUDGET` require owner approval.

Neither pull requests nor pushes to `main` run: the full `--fast` suite, the DSFL gate and translation
validation tests (`test_domain_dsl`, `test_domain_tv`), the 11 DSFL domain gates, any Windows job, or the full
suites. Neither event starts the four-platform release build (`release.yml`).

## QA (`workflow_dispatch`)

Start **Actions → CI → Run workflow** on `main` or a branch. All jobs except the `pr-*` jobs and
`changes` run. The entire suite on each of Linux and macOS is the union of three
selections from [`tests/run_tests.py`](../tests/run_tests.py). The `--fast` selection excludes
exactly `test_domain_dsl.py` and `test_domain_tv.py`. Each of those modules runs in full with
`-p`, including the gate unit tests and the one-step DRAT translation validation tests.
Every selection requires `skipped=0`. There is one mode: the Rust forge is mandatory (Issue #137), so
no job runs a pure-Python forge.

| Job | Checks |
|---|---|
| Linux `verify-suite` | `--fast` (including the native goldens, `tests/test_golden.py`), Cargo dependency checks, kernel and Forge Rust tests, [Tokimori](#tokimori-cross-check) |
| Linux `full-suite` | `-p test_domain_dsl.py` and `-p test_domain_tv.py`, full `domain check` for `approval_flow` and `sql_migration`, `tests/differential`, and 500 additional map/set specifications |
| Linux `verify-gates` | All 11 DSFL gates, including bounded runs for the two Python domains |
| Apple Silicon `full-suite-macos` | [Three parallel jobs](e2e-tests.en.md#2-macos-full-suite-ciyml-full-suite-macos) covering the same test selections, full Python gates, differential tests and Rust tests |
| `verify-lean`, `verify-tcb` | Lean proofs and `xiryu-tt` vs Lean model differential test |
| `verify-windows`, `full-suite-windows` | Native Windows smoke checks and the portable suite |

The nine declarative gates in `verify-gates` cover `workflow`, `state_machine`, `protocol`,
`cluster`, `config_policy`, `db_migration`, `order_flow.toml`, `peterson_dsl.toml` and
`approval_declarative.toml`; they run in the native binary (`xiryu-forge-rs/target/release/xiryu domain check`), as
the declarative gate is native only (Issue #137 P2b). The two Python gates run through `xiryu domain check` and use
bounded counts here. The Linux
`full-suite` and macOS `dsl` jobs run both gates with their full default counts.

The Linux `verify-suite` jobs each have 45 minutes and `full-suite` has 60 minutes.
Each of the three macOS jobs has 240 minutes. Both matrices keep the other jobs running
if one fails. Each of these jobs builds the release binaries with an exact
Cargo cache key and no broad `restore-keys` fallback for `target/`. These limits apply per job.

All 12 jobs in [parallel QA run 49065934281](https://github.com/CAPHTECH/xiryu/actions/runs/49065934281)
passed in 41 min 14 s from the first job start to the last finish. On the first attempt of
[`main` run 49058477025](https://github.com/CAPHTECH/xiryu/actions/runs/49058477025), the single
macOS job passed in 111 min 16 s, but Linux `full-suite` was interrupted. With one run per layout
and an incomplete baseline, these timings cannot establish an overall speedup.

In [QA run 48975404076](https://github.com/CAPHTECH/xiryu/actions/runs/48975404076), the
previous single macOS job hit its 120-minute limit with 67 of 1,022 tests reported at
`-j 1` (7 failures and 5 errors). The timeout cut off the final diagnostics. The Rust-required
macOS selections now use `-v` to report failure and error details as each test finishes.

## Pre-release verification

Run **Actions → Release → Run workflow** on the candidate branch with the tag field empty.
This builds and checks all four archives without publishing. A `v*` tag push or a manual run with a tag
builds, checks and publishes the archives. The QA workflow and the Release workflow run independently.

### Consequences

* Failures that only the QA tier can see (Windows, macOS, live DSFL gates, the slow Python tests) show up only at
  QA, possibly several merges after the change that caused them.
* In `ci.yml`, a newer run of the same event and ref cancels the older one. A green run covers its commit.
  Manual Release runs and tag builds run independently.

## Red `main`

When a `main` run fails (a push run, or the QA run on `main`):

1. Find the range: the last green `main` commit for that tier (Actions → CI / Release, branch `main`; for a QA
   failure, the last green QA run) up to `HEAD`. Because runs are batched, any commit in that range can be the
   cause.
2. Restore green first: fix forward, or revert the offending commit(s). Do not merge further pull requests on top of
   a red `main` until it is green again (they cannot be checked against a known-good base).
3. Cut releases (`v*` tags) only from a `main` commit whose QA run (CI dispatch) and Release run are green.

## Tokimori cross-check

The [test crate](../tests/tokimori/) pins Tokimori 0.6.0 in its own Cargo workspace.
The first run needs access to crates.io or a populated Cargo cache. The kernel and Forge
workspaces keep their existing dependency checks. Cargo builds Forge separately for this
test crate. The PR job caches those artifacts in the Forge build directory.

Each graph starts at `s0` and gives every state at least one outgoing transition. One step
takes one named edge. The tests check all 343 such graphs on three states. They compare the
`state_machine` compiler and explicit LTL explorer with Tokimori on `F s2` and
`G(s1 → F s2)`. The 686 baseline cases include a separate check for trigger reachability.
Another 1,470 cases require recurring visits to `s1`, or weak or strong fairness for the
`s1 → s2` transition when present. The tests replay counterexamples and check their cycles.
Verdict mismatches identify the graph by three row masks. Bits 0, 1 and 2 select the destinations
`s0`, `s1` and `s2` respectively.

These checks cover the explicit explorer. The CLI, SAT encoding and proof kernels have
separate tests. By default, Tokimori repeats terminal states, while xiryu excludes finite
deadlocking runs from LTL. Every graph here has a successor at each state, so both tools
consider the same executions. For graphs with deadlocks, use Tokimori's
`TerminalSemantics::InfinitePathsOnly` to match xiryu.

## Before opening or updating a pull request

Run locally what the PR tier runs, after building the kernels (`cargo build --release` in `xiryu-kernel/` and
`xiryu-forge-rs/`):

```sh
(cd xiryu-kernel && XIRYU_REQUIRE_CADICAL=1 cargo test)
(cd xiryu-forge-rs && cargo test --workspace)
cargo test --locked --manifest-path tests/tokimori/Cargo.toml --target-dir xiryu-forge-rs/target
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --smoke
```

For anything beyond a small change, also run the QA-tier Python suite (`python3 tests/run_tests.py --fast`),
since neither a PR nor a push to `main` runs it.
