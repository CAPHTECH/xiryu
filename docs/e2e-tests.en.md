# End-to-end tests (Issue #43)

Three end-to-end checks sit on top of the unit and contract tests. They cover the release archive, macOS,
and the loop an agent runs with the `--json` output.

## 1. Release archive on its own (`tests/archive_e2e.py`)

```bash
# Build the archive from local binaries (any CaDiCaL binary works for a local run)
python3 packaging/package_release.py package --platform linux-x86_64 \
  --kernel-dir xiryu-kernel/target/release --forge-dir xiryu-forge-rs/target/release \
  --cadical "$(command -v cadical)" --out-dir dist
python3 tests/archive_e2e.py dist/xiryu-linux-x86_64.tar.gz --home .          # all phases
python3 tests/archive_e2e.py dist/xiryu-linux-x86_64.tar.gz --phases A        # archive only
```

The script checks the archive's member set, unpacks it into an empty temporary directory that is not
inside any checkout, and runs only the unpacked binaries.

| Phase | Environment | What must hold |
| :--- | :--- | :--- |
| A | no checkout, no Python on `PATH`, no `XIRYU_*`, no `cadical` on `PATH` | The README 60-second demo (`<!-- readme-demo -->`) prints the README's stdout (after elapsed times such as `in 0.10s` are normalized) and exit codes, and `domain extract -o` must write its file: the committed output is deleted from the demo copy first. This covers the built-in declarative templates `cluster` / `config_policy` and `domain extract terraform`. Every **native** row of the README `cli-coverage` table runs with a pinned exit code and output (`forge` / `domain new --declarative` use `cat` / `cmd /c type` as the LLM, run from a work directory whose path contains a space). The **delegated** rows fail closed with exit 2, empty stdout and a message that names the missing checkout, with two exceptions: `domain list` (checkout has Python DSFLs) falls back to the native listing and exits 0, as the table says, and `domain new` (Python DSFL) is not run (see below). |
| B | `--home`: a stub `xiryu.py` that records its argv, plus Python | The probes of `tests/test_cli_coverage.py`, run against the archive binary. Every row is native or delegated as the table says. A delegated run's argv, stdout, stderr and exit code pass through unchanged. |
| C | `--home`: a clean copy of `xiryu.py`, `xiryu-forge/` and `domains/` with no built binaries (the state right after `git clone`), plus Python | The delegated rows run for real on the archive's kernels and solver. Exit codes 0 / 1 / 3 / 5 pass through. Runs with deterministic output print the same stdout as `python3 xiryu.py` (after elapsed times are normalized) with the same exit code. |

Rows without an explicit entry (`native_cases()`, `FAIL_CLOSED`, `REAL_DELEGATED`; an entry is a case or
the reason it is not run), for example rows that later changes add, get a generic check derived from the
row's command words, and the run lists them in `note:` lines:

- native, phase A: `xiryu <words> --help` exits 0 natively and prints `usage: xiryu <words> ...`;
- delegated, phase A: the bare `xiryu <words>` exits 2 with empty stdout and the "runs through xiryu.py,
  which needs a xiryu repository checkout" message;
- delegated, phase C: `xiryu <words> --help` is delegated and prints exactly what
  `python3 xiryu.py <words> --help` prints, both with exit 0 and a `usage:` line.

A row naming a command that neither binary nor `xiryu.py` has fails these checks; it does not pass
vacuously. An explicit case is still the stronger check, so add one when you add a row. `--phases` takes a non-empty subset of `ABC`; anything else is a usage error
(exit 2).

`domain new` (Python DSFL) does not run in phases A and C. It needs two different LLM answers, which a
canned non-Python LLM cannot give, and in phase C it would also write into the checkout. Phase B checks
its delegation.

Since Issue #53, phase A runs `refine` and `structure` on `.xry` files without
Python. Phase C retains the comparison with the Python CLI for both examples.
The `structure --domain sql_migration` case uses a Python DSFL and still
requires a checkout and the acceptance gate.

Phase C originally found a bug in delegation. When a delegated command ran from an unpacked archive with
`XIRYU_HOME` set to a plain checkout, the Python fallback could not find `xiryu-kernel` / `xiryu-tt`, and
`check --json-out`, `refine` and `structure` exited 2 with `kernel binary not built`. The native binary now
passes the kernels next to it to the fallback as `XIRYU_KERNEL` / `XIRYU_TT`, as it already did with
`cadical`. It does this only when the variable is unset, the binary is not a checkout build, and the
checkout in `XIRYU_HOME` has no build of that kernel of its own (an executable
`xiryu-kernel/target/release/<bin>` or `target/debug/<bin>`, where `runner._resolve_default_kernel`
looks). A checkout with a build keeps using its own kernels, since the variables would take precedence.

**Where it runs.** In `release.yml`, the smoke step runs it after `package_release.py smoke` on
`linux-x86_64`, `linux-aarch64`, `darwin-aarch64` and `windows-x86_64`. The `--fast` suite runs it through
`tests/test_archive_e2e.py` against an archive packed from the local build. That run uses `--quick`, which
leaves out the three phase C runs that start a Python DSFL gate. With a cold gate cache, one such run takes
from about 10 s to over a minute, depending on the gate and the host: `check --domain sql_migration` took 11 s
on a 32-core Linux machine (one run, #76) and 21-35 s with 3 cores (#72); the 60/30 `approval_flow` gate took 63 s
with 3 cores (#72); under Rosetta 2 a `sql_migration` gate run took 116-118 s (release run 48907040655).

**darwin-x86_64.** `macos-latest` is an arm64 runner. A separate step checks that the built binaries are
x86_64 only (`lipo -archs`). It then runs the smoke test and this E2E under Rosetta 2, which it installs
with `softwareupdate --install-rosetta` if it is missing. If Rosetta is not available, the step fails; it is
not skipped. The step does not run on real x86_64 hardware: Rosetta translation is what it checks.

**Reduced coverage under Rosetta 2 (`--emulated`).** This step runs the E2E with `--emulated`, which leaves
out one phase C run: the full `domain check --count 60 --fresh-count 30 approval_flow` gate. That gate starts
about 27,000 `xiryu-kernel` / `cadical` processes (counted on Linux). Under Rosetta 2 it alone ran past the
600 s limit of a single E2E run in three release runs (December 2026); the run that passed before
them needed 1015 s for all of phase C. On the native platforms all of phase C takes 60-360 s. In its place,
`--emulated` runs `domain check --case 2026:0 approval_flow` (VERIFIED) and `domain check --case 2026:1
approval_flow` (VIOLATION): the same delegated command, each running one generated program through the
translator, the archive's `xiryu-kernel` and `cadical`, with stdout and exit code compared with
`python3 xiryu.py`. The live gate still runs on the x86_64 archive through `check --domain sql_migration`
and `domain verify sql_migration`. Not checked on the x86_64 archive: the full approval_flow gate (90
generated programs and its fault injection); the other four platforms still run it. The run prints the
swap as a `[archive-e2e] note: phase C: reduced coverage (--emulated): ...` line, and phase C prints the
exit code and time of each of its runs. The other platforms do not pass `--emulated`. With `--emulated`,
phase C took 298 s under Rosetta 2 (release run 48907040655).

In that run `domain verify sql_migration` took 115.9 s, later in the same phase C than `check --domain
sql_migration` (118.4 s), so it apparently did not reuse the gate cache that the first run could have written. On Linux the second run
reuses it (`Live gate PASSED: sql_migration (cached; ...)`, 0.66 s after an 11 s first run, measured once on
32 cores). [U] Why it was not reused under Rosetta 2: phase C does not print the stderr of a passing run, so it
is not known whether the first run skipped caching (`[domain] Gate cache skipped: ...`) or the second missed
the cache.

## 2. macOS full suite (`ci.yml` `full-suite-macos`)

This job is manual only (Actions → CI → Run workflow, `workflow_dispatch`), with no schedule. On `macos-latest`
(arm64), it builds the same pinned universal CaDiCaL as the release archives with
`packaging/build_cadical.sh darwin`. It runs the kernel tests and `cargo test --workspace` for Forge.
With `XIRYU_REQUIRE_RUST_FORGE=1` it runs the full Python suite, the Python DSFL gates and the
differential suite. It then runs `tests/run_tests.py --fast` with `XIRYU_NO_RUST_FORGE=1`.

Both modes cover all fast tests and require `skipped=0` (#56). In
[`tests/run_tests.py`](../tests/run_tests.py), `--fast` only excludes `HEAVY_MODULES`
(`test_domain_dsl` and `test_domain_tv`) from the same discovery list. The unfiltered Rust-required
run therefore includes every fast test. At `8b55f7f`, local discovery found 925 fast tests among
1,022 total. Running Rust-required `--fast` separately would repeat those tests.

The step summary records
the wall time, the 25 slowest tests and any failed or skipped test, so timing and flaky tests can be
compared across runs.

### macOS resource checks

The Linux tests pin two concurrent gates to one CPU with `taskset`. macOS runs both CLI processes
with a one-CPU worker budget. The scheduler may place them on different CPUs.

The reference test probes a 64 MiB address-space limit in a child. If macOS rejects that limit,
the test injects `MemoryError` in the reference child and checks the diagnostic, missing verdict
and exit 2. It also checks the wall timeout with no memory limit. For oversized integer ranges,
if macOS rejects the 512 MiB limit, both parsers must reject the input before constructing the
oversized range and stay within 512 MiB of peak Python allocations measured by `tracemalloc`.
Neither fallback establishes an OS address-space bound. Linux retains the real limits.

## 3. Agent self-correction loop (`tests/test_agent_loop_e2e.py`, in `--fast`)

A deterministic stand-in for an agent (no LLM) follows the self-correction loop of `skills/xiryu/SKILL.md`
and decides each step from JSON fields only:

1. `check --json`, then read `status`, `violated[].id` / `expr` and `trace` (`initial` + `changes`).
2. Replay the counterexample on a small implementation model to get the action of each step. Then
   `trace check --json` must report `PROPERTY_VIOLATED` (exit 1) for the same property id.
3. Fix: `forbid X and not Y` was violated after the action that set `X`, so that action's guard now
   requires `Y`, in both the spec and the implementation. Each property gets at most 3 fixes.
4. Repeat until `VERIFIED`, then report `scope` / `unmodeled` verbatim.
5. Regression: each old counterexample is `INVALID_TRACE` / `GUARD_FALSE` (exit 5) against the fixed
   spec, the fixed implementation refuses it, and its happy path `CONFORMS` (exit 0).

The loop runs through both `python3 xiryu.py` and the native binary (which hands `--json` and `trace` to
`xiryu.py`).

## Fault injection

| Test | Fault | Caught as |
| :--- | :--- | :--- |
| `test_archive_e2e` | archive without `xiryu-tt` | `archive: ... missing: ['xiryu-tt']` |
| `test_archive_e2e` | `xiryu-tt` replaced by a script that passes the protocol handshake and refuses every proof | only the native `prove` row fails (exit 1, want 0) |
| `test_archive_e2e` | README: a native row `domain gc` (no such command) / `domain init` flipped to delegated / a wrong demo exit code | `phase A native ... (generic)` (`domain gc --help` exits 2) / `phase A fail-closed ... (generic)` (`domain init` is not delegated) / `phase A demo: ...` |
| `test_archive_e2e` | native binary without the kernel hand-off | `DelegationHandsArchiveKernelsTest` fails; phase C reports `check --json-out` exiting 2 (before #53, this also affected `refine` and `structure` on `.xry` files) |
| `test_archive_e2e` | hand-off that ignores the checkout's own kernel build | `DelegationHandsArchiveKernelsTest` fails (the archive's `xiryu-tt` ran although the checkout has a debug build) |
| `test_archive_e2e` | README rows a later change might add: `frobnicate` (no such command) / `trace frob` (delegated, but not a `xiryu.py` command) / `trace refine` (again) (real) | `frobnicate` fails the generic checks of phases A and C; `trace frob` fails phase C; the real row passes and is listed in the notes. With the phase C comparison disabled, or the phase A message requirement dropped, this test fails |
| `test_archive_e2e` | `--emulated` that drops the approval_flow gate without running its `--case` stand-ins | `test_emulated_runs_the_stand_ins_and_says_so` fails (the stand-ins did not run) |
| `test_archive_e2e` | `domain extract -o` that prints success and exits 0 but writes nothing | a `phase A demo:` problem saying `domain extract` did not write the file, and the next demo step fails |
| `test_agent_loop_e2e` | `check --json` result without `violated` | `LoopError: VIOLATION without a 'violated' property` |
| `test_agent_loop_e2e` | counterexample trace missing its last step | `LoopError: counterexample not reproduced` (`trace check` says `CONFORMS`) |
| `test_agent_loop_e2e` | fix applied to the spec only | `LoopError: the fixed implementation still takes the counterexample run` |
