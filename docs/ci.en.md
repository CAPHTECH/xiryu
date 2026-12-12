# CI tiers: light checks on pull requests, full verification on `main`

CI has two tiers. Pull requests get a short, fast set of checks. The complete verification set runs on every push
to `main` (and when a workflow is started by hand). Nothing runs on a schedule.

## Pull requests (`pull_request`)

| Job (`.github/workflows/ci.yml`) | What it runs |
|---|---|
| `pr-light` | `xiryu-kernel`: `XIRYU_REQUIRE_CADICAL=1 cargo test`; `xiryu-forge-rs`: `cargo test --workspace`; one Linux `cargo build --release` of both, with the protocol / version of the binaries checked; then the Python smoke subset `python3 tests/run_tests.py --smoke` in both modes (`XIRYU_REQUIRE_RUST_FORGE=1` and `XIRYU_NO_RUST_FORGE=1`), each with `skipped=0`. |
| `verify-lean` | `lean XiryuSoundness.lean` and `lean XiryuTTSoundness.lean` in `xiryu-proof/`. |
| `changes` | Path filter: `git diff --name-only <base>...<head>`. |
| `verify-tcb` | Only when the PR touches `xiryu-kernel/` (`xiryu-kernel` and `xiryu-tt`), `xiryu-proof/` or `.github/workflows/`, or when the path filter failed (fail-safe): the `xiryu-tt` vs Lean model differential test `python3 xiryu-proof/tt_difftest.py --tt xiryu-kernel/target/release/xiryu-tt --seed 7 --count 2000` ([`xiryu-proof/TT_MODEL_GAP.md`](../xiryu-proof/TT_MODEL_GAP.md) section 3). |

Outside `ci.yml`, `.github/workflows/guard-action.yml` (`guard action (uses ./, local build)`, a smoke test of the
`xiryu guard` composite action) runs on every pull request as well as on `main` pushes and dispatch.

The smoke subset is the list `SMOKE_TESTS` in [`tests/run_tests.py`](../tests/run_tests.py): CLI, skill and
output-contract tests and unit tests that are cheap on a CI runner. Entries are test-ID prefixes (`module` or
`module.Class`); an entry that matches no test is an error, so a rename cannot drop a test from the subset
silently. A new test module is not in the subset until it is added there; it still runs in `--fast` / the full
suite on `main`.

Pull requests do **not** run: the full `--fast` suite, the DSFL gate and translation validation tests
(`test_domain_dsl`, `test_domain_tv`), the 11 DSFL domain gates, any Windows job, the full suites, or the
5-platform release build (`release.yml`).

## `main` (`push` to `main`) and `workflow_dispatch`

Every other job runs: `verify-suite` (Fast Unittest Suite & TV, both modes), `verify-gates` (all 11 DSFL domain
gates), `verify-lean`, `verify-tcb`, `full-suite` (Linux: full `run_tests.py`, full Python DSFL gates, differential
suite), `verify-windows` (native Windows smoke), `full-suite-windows` (both modes) and, in `release.yml`, the
5-platform `Build` matrix with its archive checks. The exception is `full-suite-macos`, which runs only on
`workflow_dispatch` ([docs/e2e-tests.en.md](e2e-tests.en.md)). A push to `main` only builds; publishing still happens only for a
`v*` tag push or a dispatch with a tag.

To check a packaging change before merge, start **Actions → Release → Run workflow** on the branch with the tag
left empty: the five builds run and nothing is published. **Actions → CI → Run workflow** on a branch runs the
`main` tier for that branch.

### Consequences

* Failures that only the `main` tier can see (Windows, macOS / aarch64 builds, live DSFL gates, the slow Python
  tests) show up **after** merge, on `main`.
* A newer push to `main` cancels the run of the older one (`concurrency` with `cancel-in-progress`, in both
  workflows). Verification on `main` is therefore batched: a green run covers the state of its commit, not each
  commit in between.

## Red `main`

When a `main` run fails:

1. Find the range: the last green `main` commit (Actions → CI / Release, branch `main`) up to `HEAD`. Because runs
   are batched, any commit in that range can be the cause.
2. Restore green first: fix forward, or revert the offending commit(s). Do not merge further pull requests on top of
   a red `main` until it is green again (they cannot be checked against a known-good base).
3. Cut releases (`v*` tags) only from a `main` commit whose CI and Release runs are green.

## Before opening or updating a pull request

Run locally what the PR tier runs, after building the kernels (`cargo build --release` in `xiryu-kernel/` and
`xiryu-forge-rs/`):

```sh
(cd xiryu-kernel && XIRYU_REQUIRE_CADICAL=1 cargo test)
(cd xiryu-forge-rs && cargo test --workspace)
PYTHONDONTWRITEBYTECODE=1 XIRYU_REQUIRE_RUST_FORGE=1 python3 tests/run_tests.py --smoke
PYTHONDONTWRITEBYTECODE=1 XIRYU_NO_RUST_FORGE=1 python3 tests/run_tests.py --smoke
```

For anything beyond a small change, also run the `main`-tier Python suite in both modes
(`python3 tests/run_tests.py --fast` with each of the two variables), since a PR no longer runs it.
