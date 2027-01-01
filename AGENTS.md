# Notes for coding agents

Entry point for agents working in this repository. Details live in the linked docs; this file only lists what
you need to run and what you must not break.

## Definition of done for features and behavior changes

- When creating or refining an issue, include the skill update and its verification in the acceptance criteria.
- In the same PR, update [the xiryu skill](skills/xiryu/SKILL.md) and the relevant files in
  `skills/xiryu/references/` for new or changed capabilities, examples, APIs, CLI behavior, verdicts or limits.
  Explain when to use the feature, how to run it, what the output establishes and what remains unchecked.
  Keep the quick contract and both README files aligned with CLI changes.
- Run the documented example, check its actual verdict and exit code and add a regression test where relevant.
  The smoke suite includes `tests/test_skill_contract.py`. For the Rust patch and composition guide also run
  `python3 -B tests/check_patch_skill.py`. Include evidence and limits in the PR.
- If an internal change leaves usage and interpretation unchanged, explain why in the PR description on a line
  starting with `Skill unchanged:`. Reviewers verify the explanation or the actual skill changes before merge.

## CI flow ([docs/ci.en.md](docs/ci.en.md))

Pull requests and pushes to `main` run only a light tier. The complete verification set (full Python suites, the
11 DSFL domain gates, Windows, macOS) runs only at QA, when CI is started by hand (**Actions → CI →
Run workflow**). A green PR or a green `main` push has therefore **not** been through the full set. Before opening or updating a PR, build the kernels and run
what the PR tier runs:

```sh
(cd xiryu-kernel && cargo build --release && XIRYU_REQUIRE_CADICAL=1 cargo test)
(cd xiryu-forge-rs && cargo build --release && cargo test --workspace)
cargo test --locked --manifest-path tests/tokimori/Cargo.toml --target-dir xiryu-forge-rs/target
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --smoke
```

The Rust implementation is canonical (Issue #137). `meta`, `forge`, `prove`, `refine`, `diff`, `capability`, `ambiguity`, `judgment`, `structure`, `conformance`, `distinguish`, `guard`, `test plan` / `triage` / `diagnose`, `test rank` (its source review is Python), `domain init` / `extract` /
`sql-extract` / `new` and the declarative gate run only in the native `xiryu` (`xiryu-forge-rs/target/release/xiryu`);
`xiryu-forge/delegate.py` hosts only what the native binary delegates (README cli-coverage table) plus `PY_REF_ONLY`
(`{"guard", "trace attest", "trace refine"}`, kept for parity tests: `guard.py`, `trace_refine.py`, `trace_concurrent.py`, and `source_attest.py`), and
`tests/test_import_closure.py` fails on a `xiryu-forge/*.py` module that xiryu-forge/delegate.py no longer reaches. The verifying
commands of `xiryu-forge/delegate.py` (`check` incl. `--json` and `--domain <Python DSFL>`,
`domain check` / `verify` of a Python DSFL, Python reference `guard`) need the built `xiryu-forge` and fail closed (`[xiryu] ERROR`,
exit 2) without it; there is no pure-Python mode. The entire `trace` group (`trace check`, serial and `--concurrent` `trace refine`, `trace attest`, and `trace --help`) runs natively since Issue #137 P4b and Issue #457 Steps 1–3. `trace check`
runs in the native binary (Issue #137 P4b) and xiryu-forge/delegate.py no longer runs it. The native binary's output is pinned by the
goldens in `tests/golden/` (a deliberate output change is recorded with `regen.py --update --reason`, see
[tests/golden/README.md](tests/golden/README.md)).

If the change touches the TCB (`xiryu-kernel/`, which holds `xiryu-kernel` and `xiryu-tt`, or `xiryu-proof/`),
also run what the PR's `verify-tcb` job and the Lean job run (needs `elan`; the toolchain is pinned in
`xiryu-proof/lean-toolchain`):

```sh
(cd xiryu-proof && lean XiryuSoundness.lean && lean XiryuTTSoundness.lean && lean XiryuDeclSoundness.lean)
python3 xiryu-proof/tt_difftest.py --tt xiryu-kernel/target/release/xiryu-tt --seed 7 --count 2000 --extract-rust-tests xiryu-kernel/tests/tt_cli/bounded.rs
```

## Local verification ladder (non-trivial changes)

1. The PR-tier commands above.
2. The QA-tier Python suite: `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --fast`.
3. When DSFL / domain code changes (`domains/`, `xiryu-forge/domain*.py`):
   `xiryu-forge-rs/target/release/xiryu domain check sql_migration` and `xiryu-forge-rs/target/release/xiryu domain check approval_flow`.

Tests that need CaDiCaL find it on `PATH` or through `XIRYU_CADICAL` (path to a `cadical` executable); set it when
`cadical` is not on `PATH`. CI requires `skipped=0` in every Python run, so a skip is a failure there.

## Red `main`

When CI on `main` fails (a push run or the QA run), restore green first (fix forward or revert) before merging
anything else. Releases (`v*` tags) are cut only from a `main` commit whose QA run is green. Procedure: [docs/ci.en.md](docs/ci.en.md#red-main).

For release checks, tagging, publication and download verification, follow
[the xiryu-release skill](skills/xiryu-release/SKILL.md). Both manual QA and the four-platform
Release dry run must pass on the same `main` commit before tagging.

## Invariants not to break

* Kernel verdicts, exit codes and output contracts (`[xiryu] Result:` lines, `--json` schemas, the skill's
  "Agent quick contract" in `skills/xiryu/SKILL.md`). The exit codes are listed in README "Exit codes".
* The README tables between `<!-- cli-coverage:begin -->` (native / delegated coverage) and
  `<!-- exit-codes:begin -->`, and the 60-second demo block, in both `README.md` and `README.ja.md`, must match the
  CLIs; `tests/test_cli_coverage.py` checks this.
* No scheduled (cron) CI: do not add a `schedule:` trigger to any workflow.
