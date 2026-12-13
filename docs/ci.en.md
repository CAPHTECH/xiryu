# CI tiers: light checks on pull requests and `main`, full verification at QA

CI has two tiers. Pull requests and pushes to `main` get a short, fast set of checks. The complete verification
set, including every full test suite, runs only when CI is started by hand at QA time (**Actions → CI → Run
workflow**). Nothing runs on a schedule.

## Pull requests (`pull_request`) and pushes to `main` (`push`)

| Job (`.github/workflows/ci.yml`) | What it runs |
|---|---|
| `pr-light` | `xiryu-kernel`: `XIRYU_REQUIRE_CADICAL=1 cargo test`; `xiryu-forge-rs`: `cargo test --workspace`; one Linux `cargo build --release` of both, with the protocol / version of the binaries checked; then the Python smoke subset `python3 tests/run_tests.py --smoke` in both modes (`XIRYU_REQUIRE_RUST_FORGE=1` and `XIRYU_NO_RUST_FORGE=1`), each with `skipped=0`. |
| `verify-lean` | `lean XiryuSoundness.lean` and `lean XiryuTTSoundness.lean` in `xiryu-proof/`. |
| `changes` | Path filter: `git diff --name-only <base>...<head>`. |
| `verify-tcb` | Only when the PR touches `xiryu-kernel/` (`xiryu-kernel` and `xiryu-tt`), `xiryu-proof/` or `.github/workflows/`, or when the path filter failed (fail-safe): the `xiryu-tt` vs Lean model differential test `python3 xiryu-proof/tt_difftest.py --tt xiryu-kernel/target/release/xiryu-tt --seed 7 --count 2000 --extract-rust-tests xiryu-kernel/tests/tt_cli/bounded.rs` ([`xiryu-proof/TT_MODEL_GAP.md`](../xiryu-proof/TT_MODEL_GAP.md) section 3). |

On a push to `main`, `changes` does not run, so `verify-tcb` always runs there (fail-safe). Outside `ci.yml`,
`.github/workflows/guard-action.yml` (`guard action (uses ./, local build)`, a smoke test of the `xiryu guard`
composite action) runs on every pull request as well as on `main` pushes and dispatch.

The smoke subset is the list `SMOKE_TESTS` in [`tests/run_tests.py`](../tests/run_tests.py): CLI, skill and
output-contract tests and unit tests that are cheap on a CI runner. Entries are test-ID prefixes (`module` or
`module.Class`); an entry that matches no test is an error, so a rename cannot drop a test from the subset
silently. A new test module is not in the subset until it is added there; it still runs in `--fast` / the full
suite at QA.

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
suites. Pull requests also do not run the 4-platform release build (`release.yml`); a push to `main` does (build
only, no publishing).

## QA (`workflow_dispatch`)

Start **Actions → CI → Run workflow** on `main` or a branch. All jobs except `pr-light` and
`changes` run. The entire Rust-required suite on each of Linux and macOS is the union of three
selections from [`tests/run_tests.py`](../tests/run_tests.py). The `--fast` selection excludes
exactly `test_domain_dsl.py` and `test_domain_tv.py`. Each of those modules runs in full with
`-p`, including the gate unit tests and the one-step DRAT translation validation tests.
Both systems also run `--fast` once in pure-Python mode. Every selection requires `skipped=0`.

| Job | Checks |
|---|---|
| Linux `verify-suite`, Rust | `--fast` with `XIRYU_REQUIRE_RUST_FORGE=1`, Cargo dependency checks, kernel and Forge Rust tests |
| Linux `verify-suite`, Python | `--fast` with `XIRYU_NO_RUST_FORGE=1` |
| Linux `full-suite` | Rust-required `-p test_domain_dsl.py` and `-p test_domain_tv.py`, full `domain check` for `approval_flow` and `sql_migration`, and `tests/differential` |
| Linux `verify-gates` | All 11 DSFL gates, including bounded runs for the two Python domains |
| Apple Silicon `full-suite-macos` | [Three parallel jobs](e2e-tests.en.md#2-macos-full-suite-ciyml-full-suite-macos) covering the same test selections, full Python gates, differential tests and Rust tests |
| `verify-lean`, `verify-tcb` | Lean proofs and `xiryu-tt` vs Lean model differential test |
| `verify-windows`, `full-suite-windows` | Native Windows smoke checks and the portable suite in both modes |

The nine declarative gates in `verify-gates` cover `workflow`, `state_machine`, `protocol`,
`cluster`, `config_policy`, `db_migration`, `order_flow.toml`, `peterson_dsl.toml` and
`approval_declarative.toml`. The two Python gates use bounded counts here. The Linux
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

`release.yml` (the 4-platform `Build` matrix with its archive checks) runs on every push to `main`; publishing
still happens only for a `v*` tag push or a dispatch with a tag. To check a packaging change before merge, start
**Actions → Release → Run workflow** on the branch with the tag left empty: the four builds run and nothing is
published.

### Consequences

* Failures that only the QA tier can see (Windows, macOS, live DSFL gates, the slow Python tests) show up only at
  QA, possibly several merges after the change that caused them.
* A newer run of the same event and ref cancels the older one (`concurrency` with `cancel-in-progress`, in both
  workflows). A green run covers the state of its commit, not each commit in between.

## Red `main`

When a `main` run fails (a push run, or the QA run on `main`):

1. Find the range: the last green `main` commit for that tier (Actions → CI / Release, branch `main`; for a QA
   failure, the last green QA run) up to `HEAD`. Because runs are batched, any commit in that range can be the
   cause.
2. Restore green first: fix forward, or revert the offending commit(s). Do not merge further pull requests on top of
   a red `main` until it is green again (they cannot be checked against a known-good base).
3. Cut releases (`v*` tags) only from a `main` commit whose QA run (CI dispatch) and Release run are green.

## Before opening or updating a pull request

Run locally what the PR tier runs, after building the kernels (`cargo build --release` in `xiryu-kernel/` and
`xiryu-forge-rs/`):

```sh
(cd xiryu-kernel && XIRYU_REQUIRE_CADICAL=1 cargo test)
(cd xiryu-forge-rs && cargo test --workspace)
PYTHONDONTWRITEBYTECODE=1 XIRYU_REQUIRE_RUST_FORGE=1 python3 tests/run_tests.py --smoke
PYTHONDONTWRITEBYTECODE=1 XIRYU_NO_RUST_FORGE=1 python3 tests/run_tests.py --smoke
```

For anything beyond a small change, also run the QA-tier Python suite in both modes
(`python3 tests/run_tests.py --fast` with each of the two variables), since neither a PR nor a push to `main`
runs it.
