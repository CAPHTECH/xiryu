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
| `verify-tcb` | Only when the PR touches `xiryu-kernel/` (`xiryu-kernel` and `xiryu-tt`), `xiryu-proof/` or `.github/workflows/`, or when the path filter failed (fail-safe): the `xiryu-tt` vs Lean model differential test `python3 xiryu-proof/tt_difftest.py --tt xiryu-kernel/target/release/xiryu-tt --seed 7 --count 2000` ([`xiryu-proof/TT_MODEL_GAP.md`](../xiryu-proof/TT_MODEL_GAP.md) section 3). |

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

Start **Actions → CI → Run workflow** on `main` (or on a branch) at QA time. Every job except `pr-light` and
`changes` runs: `verify-suite` (Linux fast tests in both modes), `verify-gates` (all 11 DSFL domain gates),
`verify-lean`, `verify-tcb`, `full-suite` (Linux: full `run_tests.py`, full Python DSFL gates, differential suite),
`full-suite-macos` (macOS on Apple Silicon, Rust-required full suite and pure-Python `--fast`, [docs/e2e-tests.en.md](e2e-tests.en.md)), `verify-windows` (native
Windows smoke) and `full-suite-windows` (both modes). The Linux `full-suite` takes about 50 minutes.

The two Linux `verify-suite` jobs run in parallel with a 45-minute limit each.
Both build the release binaries and run `--fast` once with `skipped=0`.
Each job reports its result even if the other fails. The Rust job also
checks Cargo metadata and runs the Rust unit tests, DSFL gate unit tests
and targeted translation validation tests.

In [QA run 48975404076](https://github.com/CAPHTECH/xiryu/actions/runs/48975404076), macOS hit
the previous 120-minute job limit with 67 of 1,022 tests reported at `-j 1` (7 failures and 5 errors).
The timeout cut off the final diagnostics. With `-v`, the runner now prints failure and error details
as each test finishes. Both modes share one macOS runner and build. The new 240-minute limit
has yet to be validated on macOS.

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
